from __future__ import annotations

import ctypes
import re
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol
from uuid import UUID

from copilot_service.clock import Clock, SystemClock
from copilot_service.domain.models import AudioChannel, TranscriptEvent
from copilot_service.ipc.audio_frame import AudioFrameHeader
from copilot_service.providers.asr_worker import AsrWorker, AsrWorkerStatus


_SUPPORTED_ENDPOINTS = {200, 275, 350, 500}
_SAMPLES_PER_FRAME = 320
_BYTES_PER_FRAME = 640
_DEFAULT_MAX_WINDOW_SAMPLES = 30 * 16_000


@dataclass(frozen=True, slots=True)
class WhisperHypothesis:
    text: str
    language: str
    confidence: float


class WhisperCppBinding(Protocol):
    def warmup(self) -> None: ...

    def transcribe(self, pcm_s16le: bytearray, sample_count: int) -> WhisperHypothesis: ...

    def reset(self) -> None: ...

    def close(self) -> None: ...


class _CtypesWhisperBinding:
    """Thin binding for the pinned Meeting Copilot whisper.cpp C bridge."""

    def __init__(
        self,
        library_path: Path,
        model_path: Path,
        *,
        initial_prompt: str,
        use_coreml: bool,
        coreml_model_path: Path | None,
    ) -> None:
        self._library_path = library_path
        self._model_path = model_path
        self._use_coreml = use_coreml
        self._coreml_model_path = coreml_model_path
        self._initial_prompt = initial_prompt.encode("utf-8") if initial_prompt else None
        self._model_view: tempfile.TemporaryDirectory[str] | None = None
        self._library: ctypes.CDLL | None = None
        self._context: int | None = None
        self._text_buffer = ctypes.create_string_buffer(16_384)

    def warmup(self) -> None:
        if self._context is not None:
            return
        model_path = self._model_path
        if self._use_coreml:
            if self._coreml_model_path is None:
                raise ValueError("Core ML runtime requires its verified encoder model")
            self._model_view = tempfile.TemporaryDirectory(
                prefix="meeting-copilot-whisper-model-view-"
            )
            view = Path(self._model_view.name)
            model_path = view / self._model_path.name
            model_path.symlink_to(self._model_path)
            coreml_name = re.sub(r"-q[0-9]_[0-9]$", "", self._model_path.stem)
            (view / f"{coreml_name}-encoder.mlmodelc").symlink_to(
                self._coreml_model_path,
                target_is_directory=True,
            )
        library = ctypes.CDLL(str(self._library_path))
        create = library.amc_whisper_create
        create.argtypes = [ctypes.c_char_p, ctypes.c_int]
        create.restype = ctypes.c_void_p
        context = create(str(model_path).encode("utf-8"), int(self._use_coreml))
        if not context:
            raise RuntimeError("whisper.cpp model initialization failed")
        library.amc_whisper_transcribe_pcm_s16le.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int16),
            ctypes.c_size_t,
            ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_char),
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_float),
        ]
        library.amc_whisper_transcribe_pcm_s16le.restype = ctypes.c_int
        library.amc_whisper_reset.argtypes = [ctypes.c_void_p]
        library.amc_whisper_destroy.argtypes = [ctypes.c_void_p]
        self._library = library
        self._context = int(context)
        self.transcribe(bytearray(16_000 * 2), 16_000)
        self.reset()

    def transcribe(self, pcm_s16le: bytearray, sample_count: int) -> WhisperHypothesis:
        if self._library is None or self._context is None:
            raise RuntimeError("whisper.cpp binding is not warmed up")
        if sample_count <= 0 or len(pcm_s16le) < sample_count * 2:
            raise ValueError("invalid whisper.cpp PCM buffer")
        samples = (ctypes.c_int16 * sample_count).from_buffer(pcm_s16le)
        confidence = ctypes.c_float()
        status = self._library.amc_whisper_transcribe_pcm_s16le(
            self._context,
            samples,
            sample_count,
            self._initial_prompt,
            self._text_buffer,
            len(self._text_buffer),
            ctypes.byref(confidence),
        )
        if status != 0:
            raise RuntimeError("whisper.cpp inference failed")
        text = self._text_buffer.value.decode("utf-8", errors="strict")
        return WhisperHypothesis(text=text, language="mixed", confidence=confidence.value)

    def reset(self) -> None:
        if self._library is not None and self._context is not None:
            self._library.amc_whisper_reset(self._context)

    def close(self) -> None:
        if self._library is not None and self._context is not None:
            self._library.amc_whisper_destroy(self._context)
        self._context = None
        self._library = None
        if self._model_view is not None:
            self._model_view.cleanup()
            self._model_view = None


@dataclass(slots=True)
class _WhisperChannelState:
    buffer: bytearray = field(default_factory=lambda: bytearray(_DEFAULT_MAX_WINDOW_SAMPLES * 2))
    used_bytes: int = 0
    first_header: AudioFrameHeader | None = None
    last_speech_header: AudioFrameHeader | None = None
    speech_frames: int = 0
    silence_frames: int = 0
    latest_hypothesis: WhisperHypothesis | None = None
    revision: int = 0

    def clear(self) -> None:
        self.used_bytes = 0
        self.first_header = None
        self.last_speech_header = None
        self.speech_frames = 0
        self.silence_frames = 0
        self.latest_hypothesis = None
        self.revision = 0


class _WhisperBackend:
    def __init__(
        self,
        binding: WhisperCppBinding,
        *,
        session_id: UUID,
        clock: Clock,
        endpoint_silence_ms: int,
        minimum_speech_ms: int,
        microphone_minimum_speech_ms: int,
        confidence_threshold: float,
        silence_peak_threshold: int,
        microphone_silence_peak_threshold: int,
    ) -> None:
        self._binding = binding
        self._session_id = session_id
        self._clock = clock
        self._endpoint_frames = (endpoint_silence_ms + 19) // 20
        self._minimum_speech_frames = {
            AudioChannel.REMOTE: (minimum_speech_ms + 19) // 20,
            AudioChannel.ME: (microphone_minimum_speech_ms + 19) // 20,
        }
        self._confidence_threshold = confidence_threshold
        self._silence_peak_threshold = {
            AudioChannel.REMOTE: silence_peak_threshold,
            AudioChannel.ME: microphone_silence_peak_threshold,
        }
        self._states = {channel: _WhisperChannelState() for channel in AudioChannel}

    def warmup(self) -> None:
        self._binding.warmup()

    def push_audio(self, header: AudioFrameHeader, pcm_s16le: bytes) -> Sequence[TranscriptEvent]:
        _validate_frame(header, pcm_s16le)
        state = self._states[header.channel]
        speech = _peak_s16le(pcm_s16le) > self._silence_peak_threshold[header.channel]
        if not speech and state.first_header is None:
            return ()
        self._append(state, pcm_s16le)
        if speech:
            state.first_header = state.first_header or header
            state.last_speech_header = header
            state.speech_frames += 1
            state.silence_frames = 0
            return ()
        state.silence_frames += 1
        if state.silence_frames >= self._endpoint_frames:
            return self._finalize(header.channel, state)
        return ()

    def flush(self, channel: AudioChannel) -> Sequence[TranscriptEvent]:
        return self._finalize(channel, self._states[channel])

    def reset(self, session_id: str, reason: str) -> None:
        if not reason:
            raise ValueError("reset reason is required")
        self._session_id = UUID(session_id)
        for state in self._states.values():
            state.clear()
        self._binding.reset()

    def close(self) -> None:
        for state in self._states.values():
            state.clear()
        self._binding.close()

    @staticmethod
    def _append(state: _WhisperChannelState, pcm_s16le: bytes) -> None:
        if state.used_bytes + len(pcm_s16le) > len(state.buffer):
            retain = min(state.used_bytes, 5 * 16_000 * 2)
            start = state.used_bytes - retain
            state.buffer[:retain] = state.buffer[start : state.used_bytes]
            state.used_bytes = retain
        state.buffer[state.used_bytes : state.used_bytes + len(pcm_s16le)] = pcm_s16le
        state.used_bytes += len(pcm_s16le)

    def _finalize(
        self, channel: AudioChannel, state: _WhisperChannelState
    ) -> Sequence[TranscriptEvent]:
        if state.first_header is None or state.last_speech_header is None:
            state.clear()
            return ()
        hypothesis = state.latest_hypothesis
        minimum_speech_frames = self._minimum_speech_frames[channel]
        if state.used_bytes and state.speech_frames >= minimum_speech_frames:
            hypothesis = self._binding.transcribe(state.buffer, state.used_bytes // 2)
        if (
            hypothesis is None
            or not hypothesis.text.strip()
            or hypothesis.confidence < self._confidence_threshold
            or state.speech_frames < minimum_speech_frames
        ):
            state.clear()
            self._binding.reset()
            return ()
        state.latest_hypothesis = hypothesis
        event = self._event(channel, state, hypothesis.text.strip(), final=True)
        state.clear()
        self._binding.reset()
        return (event,)

    def _event(
        self, channel: AudioChannel, state: _WhisperChannelState, text: str, *, final: bool
    ) -> TranscriptEvent:
        assert state.first_header is not None and state.last_speech_header is not None
        state.revision += 1
        hypothesis = state.latest_hypothesis or WhisperHypothesis(text, "mixed", 0.0)
        return TranscriptEvent(
            protocol_version=1,
            type="transcript_final" if final else "transcript_partial",
            session_id=self._session_id,
            utterance_id=(
                f"{channel.value}:{state.first_header.sequence}:{state.last_speech_header.sequence}"
            ),
            revision=state.revision,
            request_id=None,
            service_emitted_monotonic_ns=self._clock.monotonic_ns(),
            channel=channel,
            start_sequence=state.first_header.sequence,
            end_sequence=state.last_speech_header.sequence,
            capture_start_monotonic_ns=state.first_header.capture_monotonic_ns,
            capture_end_monotonic_ns=state.last_speech_header.capture_monotonic_ns,
            text=text,
            language=hypothesis.language,
            confidence=hypothesis.confidence,
        )


class WhisperCppProvider:
    def __init__(
        self,
        *,
        library_path: str | Path,
        model_path: str | Path,
        coreml_model_path: str | Path | None = None,
        revision: str,
        runtime_variant: str,
        endpoint_silence_ms: int,
        minimum_speech_ms: int = 200,
        microphone_minimum_speech_ms: int = 300,
        confidence_threshold: float = 0.0,
        silence_peak_threshold: int = 64,
        microphone_silence_peak_threshold: int = 256,
        initial_prompt: str = "",
        binding: WhisperCppBinding | None = None,
        session_id: UUID | None = None,
        clock: Clock | None = None,
        queue_capacity: int = 100,
        status_sink: Callable[[AsrWorkerStatus], None] | None = None,
    ) -> None:
        if not revision or revision.casefold() in {"main", "master", "latest"}:
            raise ValueError("immutable whisper.cpp revision is required")
        if runtime_variant not in {"metal", "coreml-metal"}:
            raise ValueError("unsupported whisper.cpp runtime variant")
        if endpoint_silence_ms not in _SUPPORTED_ENDPOINTS:
            raise ValueError("endpoint silence must be 200, 275, 350, or 500 ms")
        if minimum_speech_ms < 180 or minimum_speech_ms > 250:
            raise ValueError("minimum speech must be between 180 and 250 ms")
        if microphone_minimum_speech_ms < minimum_speech_ms:
            raise ValueError("microphone minimum speech cannot be shorter than remote speech")
        if (
            silence_peak_threshold < 0
            or microphone_silence_peak_threshold < silence_peak_threshold
        ):
            raise ValueError("microphone silence threshold cannot be weaker than remote")
        if not 0 <= confidence_threshold <= 1:
            raise ValueError("confidence threshold must be between zero and one")
        native = binding or _CtypesWhisperBinding(
            Path(library_path),
            Path(model_path),
            initial_prompt=initial_prompt,
            use_coreml=runtime_variant == "coreml-metal",
            coreml_model_path=(Path(coreml_model_path) if coreml_model_path is not None else None),
        )
        backend = _WhisperBackend(
            native,
            session_id=session_id or UUID(int=0),
            clock=clock or SystemClock(),
            endpoint_silence_ms=endpoint_silence_ms,
            minimum_speech_ms=minimum_speech_ms,
            microphone_minimum_speech_ms=microphone_minimum_speech_ms,
            confidence_threshold=confidence_threshold,
            silence_peak_threshold=silence_peak_threshold,
            microphone_silence_peak_threshold=microphone_silence_peak_threshold,
        )
        self.revision = revision
        self.runtime_variant = runtime_variant
        self._worker = AsrWorker(
            backend,
            capacity=queue_capacity,
            status_sink=status_sink,
            thread_name=f"whisper-cpp-{runtime_variant}",
        )

    @property
    def max_queue_depth(self) -> int:
        return self._worker.max_queue_depth

    @property
    def current_queue_depth(self) -> int:
        return self._worker.current_queue_depth

    async def warmup(self) -> None:
        await self._worker.warmup()

    async def push_audio(
        self, header: AudioFrameHeader, pcm_s16le: bytes
    ) -> Sequence[TranscriptEvent]:
        return await self._worker.push_audio(header, pcm_s16le)

    async def flush(self, channel: AudioChannel) -> Sequence[TranscriptEvent]:
        return await self._worker.flush(channel)

    async def reset(self, session_id: str, reason: str) -> None:
        await self._worker.reset(session_id, reason)

    async def aclose(self) -> None:
        await self._worker.aclose()


def _validate_frame(header: AudioFrameHeader, pcm_s16le: bytes) -> None:
    if (
        header.sample_count != _SAMPLES_PER_FRAME
        or header.payload_bytes != _BYTES_PER_FRAME
        or len(pcm_s16le) != _BYTES_PER_FRAME
    ):
        raise ValueError("ASR requires one 20 ms, 320-sample PCM S16LE frame")


def _peak_s16le(value: bytes) -> int:
    samples = memoryview(value).cast("h")
    return max((abs(sample) for sample in samples), default=0)


def _stable_prefix(previous: str, current: str) -> str:
    if not previous or not current:
        return ""
    length = 0
    for left, right in zip(previous, current, strict=False):
        if left != right:
            break
        length += 1
    return current[:length].rstrip()


__all__ = [
    "WhisperCppBinding",
    "WhisperCppProvider",
    "WhisperHypothesis",
]
