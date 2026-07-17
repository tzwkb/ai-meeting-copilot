from __future__ import annotations

from array import array
from collections.abc import Sequence
from dataclasses import dataclass
import importlib.util
from pathlib import Path
import sys
from threading import Lock
from typing import Any, Protocol
from uuid import UUID

from copilot_service.clock import Clock, SystemClock
from copilot_service.domain.models import AudioChannel, TranscriptEvent
from copilot_service.ipc.audio_frame import AudioFrameHeader
from copilot_service.providers.asr_worker import AsrWorker
from copilot_service.providers.whisper_cpp import _peak_s16le, _validate_frame


_SUPPORTED_ENDPOINTS = {200, 275, 350}
_SHERPA_IMPORT_LOCK = Lock()


@dataclass(frozen=True, slots=True)
class SherpaModelFiles:
    encoder: str | Path
    decoder: str | Path
    joiner: str | Path
    tokens: str | Path


@dataclass(frozen=True, slots=True)
class SherpaHypothesis:
    text: str
    is_endpoint: bool
    language: str
    confidence: float


class SherpaBinding(Protocol):
    def warmup(self) -> None: ...

    def accept(self, channel: AudioChannel, pcm_s16le: bytes) -> SherpaHypothesis: ...

    def flush(self, channel: AudioChannel) -> SherpaHypothesis: ...

    def reset(self) -> None: ...

    def close(self) -> None: ...


def _load_sherpa_runtime(runtime_root: str | Path) -> Any:
    root = Path(runtime_root).resolve(strict=True)
    package = root / "sherpa_onnx"
    initializer = package / "__init__.py"
    if package.is_symlink() or initializer.is_symlink() or not initializer.is_file():
        raise RuntimeError("verified sherpa runtime package is unavailable")

    with _SHERPA_IMPORT_LOCK:
        prefixed = {
            name: module
            for name, module in sys.modules.items()
            if name == "sherpa_onnx" or name.startswith("sherpa_onnx.")
        }
        existing = sys.modules.get("sherpa_onnx")
        if prefixed and existing is None:
            raise RuntimeError("sherpa runtime module state is unverified")
        if existing is not None:
            _require_runtime_modules(root)
            return existing
        spec = importlib.util.spec_from_file_location(
            "sherpa_onnx",
            initializer,
            submodule_search_locations=[str(package)],
        )
        if spec is None or spec.loader is None:
            raise RuntimeError("verified sherpa runtime cannot be imported")
        module = importlib.util.module_from_spec(spec)
        sys.modules["sherpa_onnx"] = module
        previous = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            spec.loader.exec_module(module)
            _require_runtime_modules(root)
        except BaseException:
            for name in tuple(sys.modules):
                if name == "sherpa_onnx" or name.startswith("sherpa_onnx."):
                    sys.modules.pop(name, None)
            raise
        finally:
            sys.dont_write_bytecode = previous
        return module


def _require_module_origin(module: Any, runtime_root: Path) -> None:
    origin = getattr(module, "__file__", None)
    if not isinstance(origin, str):
        raise RuntimeError("sherpa runtime module origin is unavailable")
    try:
        Path(origin).resolve(strict=True).relative_to(runtime_root)
    except (OSError, ValueError) as error:
        raise RuntimeError("sherpa runtime module origin is unverified") from error


def _require_runtime_modules(runtime_root: Path) -> None:
    modules = {
        name: module
        for name, module in sys.modules.items()
        if name == "sherpa_onnx" or name.startswith("sherpa_onnx.")
    }
    if "sherpa_onnx" not in modules:
        raise RuntimeError("sherpa runtime module state is unverified")
    for module in modules.values():
        if module is None:
            raise RuntimeError("sherpa runtime module state is unverified")
        origin = getattr(module, "__file__", None)
        if isinstance(origin, str):
            _require_module_origin(module, runtime_root)
            continue
        search_path = getattr(module, "__path__", None)
        if search_path is None:
            raise RuntimeError("sherpa runtime module origin is unavailable")
        paths = tuple(search_path)
        if not paths:
            raise RuntimeError("sherpa runtime module origin is unavailable")
        for path in paths:
            try:
                Path(path).resolve(strict=True).relative_to(runtime_root)
            except (OSError, TypeError, ValueError) as error:
                raise RuntimeError("sherpa runtime module origin is unverified") from error


class _SherpaOnnxBinding:
    def __init__(
        self,
        files: SherpaModelFiles,
        *,
        runtime_root: str | Path,
        endpoint_silence_ms: int,
    ) -> None:
        self._files = files
        self._runtime_root = runtime_root
        self._endpoint_silence_ms = endpoint_silence_ms
        self._recognizer: Any = None
        self._streams: dict[AudioChannel, Any] = {}
        self._input = {
            channel: array("f", [0.0]) * 320 for channel in AudioChannel
        }

    def warmup(self) -> None:
        if self._recognizer is not None:
            return
        sherpa_onnx = _load_sherpa_runtime(self._runtime_root)

        self._recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(
            tokens=str(self._files.tokens),
            encoder=str(self._files.encoder),
            decoder=str(self._files.decoder),
            joiner=str(self._files.joiner),
            num_threads=2,
            sample_rate=16_000,
            feature_dim=80,
            decoding_method="greedy_search",
            enable_endpoint_detection=True,
            rule1_min_trailing_silence=self._endpoint_silence_ms / 1_000,
            rule2_min_trailing_silence=self._endpoint_silence_ms / 1_000,
            rule3_min_utterance_length=20.0,
        )
        self._streams = {
            channel: self._recognizer.create_stream() for channel in AudioChannel
        }

    def accept(self, channel: AudioChannel, pcm_s16le: bytes) -> SherpaHypothesis:
        if self._recognizer is None:
            raise RuntimeError("sherpa-onnx binding is not warmed up")
        stream = self._streams[channel]
        samples = self._input[channel]
        for index, sample in enumerate(memoryview(pcm_s16le).cast("h")):
            samples[index] = sample / 32768.0
        stream.accept_waveform(16_000, samples)
        while self._recognizer.is_ready(stream):
            self._recognizer.decode_stream(stream)
        result = self._recognizer.get_result(stream)
        endpoint = self._recognizer.is_endpoint(stream)
        confidence = float(getattr(result, "confidence", 1.0 if result else 0.0))
        if endpoint:
            self._recognizer.reset(stream)
        return SherpaHypothesis(str(result).strip(), endpoint, "mixed", confidence)

    def flush(self, channel: AudioChannel) -> SherpaHypothesis:
        if self._recognizer is None:
            raise RuntimeError("sherpa-onnx binding is not warmed up")
        stream = self._streams[channel]
        stream.input_finished()
        while self._recognizer.is_ready(stream):
            self._recognizer.decode_stream(stream)
        result = self._recognizer.get_result(stream)
        confidence = float(getattr(result, "confidence", 1.0 if result else 0.0))
        self._recognizer.reset(stream)
        return SherpaHypothesis(str(result).strip(), True, "mixed", confidence)

    def reset(self) -> None:
        if self._recognizer is not None:
            self._streams = {
                channel: self._recognizer.create_stream() for channel in AudioChannel
            }

    def close(self) -> None:
        self._streams.clear()
        self._recognizer = None


@dataclass(slots=True)
class _SherpaChannelState:
    first_header: AudioFrameHeader | None = None
    last_speech_header: AudioFrameHeader | None = None
    speech_frames: int = 0
    revision: int = 0
    last_text: str = ""

    def clear(self) -> None:
        self.first_header = None
        self.last_speech_header = None
        self.speech_frames = 0
        self.revision = 0
        self.last_text = ""


class _SherpaBackend:
    def __init__(
        self,
        binding: SherpaBinding,
        *,
        session_id: UUID,
        clock: Clock,
        minimum_speech_ms: int,
        confidence_threshold: float,
        silence_peak_threshold: int,
    ) -> None:
        self._binding = binding
        self._session_id = session_id
        self._clock = clock
        self._minimum_speech_frames = (minimum_speech_ms + 19) // 20
        self._confidence_threshold = confidence_threshold
        self._silence_peak_threshold = silence_peak_threshold
        self._states = {channel: _SherpaChannelState() for channel in AudioChannel}

    def warmup(self) -> None:
        self._binding.warmup()

    def push_audio(
        self, header: AudioFrameHeader, pcm_s16le: bytes
    ) -> Sequence[TranscriptEvent]:
        _validate_frame(header, pcm_s16le)
        state = self._states[header.channel]
        speech = _peak_s16le(pcm_s16le) > self._silence_peak_threshold
        if speech:
            state.first_header = state.first_header or header
            state.last_speech_header = header
            state.speech_frames += 1
        hypothesis = self._binding.accept(header.channel, pcm_s16le)
        if not hypothesis.text or state.first_header is None or state.last_speech_header is None:
            if hypothesis.is_endpoint:
                state.clear()
            return ()
        if hypothesis.is_endpoint:
            return self._finalize(header.channel, state, hypothesis)
        if (
            hypothesis.text == state.last_text
            or state.speech_frames < self._minimum_speech_frames
            or hypothesis.confidence < self._confidence_threshold
        ):
            return ()
        state.last_text = hypothesis.text
        return (self._event(header.channel, state, hypothesis, final=False),)

    def flush(self, channel: AudioChannel) -> Sequence[TranscriptEvent]:
        state = self._states[channel]
        return self._finalize(channel, state, self._binding.flush(channel))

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

    def _finalize(
        self,
        channel: AudioChannel,
        state: _SherpaChannelState,
        hypothesis: SherpaHypothesis,
    ) -> Sequence[TranscriptEvent]:
        if (
            state.first_header is None
            or state.last_speech_header is None
            or state.speech_frames < self._minimum_speech_frames
            or not hypothesis.text
            or hypothesis.confidence < self._confidence_threshold
        ):
            state.clear()
            return ()
        event = self._event(channel, state, hypothesis, final=True)
        state.clear()
        return (event,)

    def _event(
        self,
        channel: AudioChannel,
        state: _SherpaChannelState,
        hypothesis: SherpaHypothesis,
        *,
        final: bool,
    ) -> TranscriptEvent:
        assert state.first_header is not None and state.last_speech_header is not None
        state.revision += 1
        return TranscriptEvent(
            protocol_version=1,
            type="transcript_final" if final else "transcript_partial",
            session_id=self._session_id,
            utterance_id=(
                f"{channel.value}:{state.first_header.sequence}:"
                f"{state.last_speech_header.sequence}"
            ),
            revision=state.revision,
            request_id=None,
            service_emitted_monotonic_ns=self._clock.monotonic_ns(),
            channel=channel,
            start_sequence=state.first_header.sequence,
            end_sequence=state.last_speech_header.sequence,
            capture_start_monotonic_ns=state.first_header.capture_monotonic_ns,
            capture_end_monotonic_ns=state.last_speech_header.capture_monotonic_ns,
            text=hypothesis.text,
            language=hypothesis.language,
            confidence=hypothesis.confidence,
        )


class SherpaZipformerProvider:
    def __init__(
        self,
        *,
        model_files: SherpaModelFiles,
        revision: str,
        runtime_variant: str,
        endpoint_silence_ms: int,
        minimum_speech_ms: int = 200,
        confidence_threshold: float = 0.0,
        silence_peak_threshold: int = 64,
        runtime_root: str | Path | None = None,
        binding: SherpaBinding | None = None,
        session_id: UUID | None = None,
        clock: Clock | None = None,
        queue_capacity: int = 100,
    ) -> None:
        if not revision or revision.casefold() in {"main", "master", "latest"}:
            raise ValueError("immutable sherpa model revision is required")
        if runtime_variant not in {"fp32", "int8"}:
            raise ValueError("unsupported sherpa runtime variant")
        if endpoint_silence_ms not in _SUPPORTED_ENDPOINTS:
            raise ValueError("endpoint silence must be 200, 275, or 350 ms")
        if minimum_speech_ms < 180 or minimum_speech_ms > 250:
            raise ValueError("minimum speech must be between 180 and 250 ms")
        if not 0 <= confidence_threshold <= 1:
            raise ValueError("confidence threshold must be between zero and one")
        if binding is None and runtime_root is None:
            raise ValueError("verified sherpa runtime root is required")
        native = binding or _SherpaOnnxBinding(
            model_files,
            runtime_root=runtime_root or "",
            endpoint_silence_ms=endpoint_silence_ms,
        )
        backend = _SherpaBackend(
            native,
            session_id=session_id or UUID(int=0),
            clock=clock or SystemClock(),
            minimum_speech_ms=minimum_speech_ms,
            confidence_threshold=confidence_threshold,
            silence_peak_threshold=silence_peak_threshold,
        )
        self.revision = revision
        self.runtime_variant = runtime_variant
        self._worker = AsrWorker(
            backend,
            capacity=queue_capacity,
            thread_name=f"sherpa-zipformer-{runtime_variant}",
        )

    @property
    def max_queue_depth(self) -> int:
        return self._worker.max_queue_depth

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


__all__ = [
    "SherpaBinding",
    "SherpaHypothesis",
    "SherpaModelFiles",
    "SherpaZipformerProvider",
]
