from __future__ import annotations

import inspect
import math
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from copilot_service.domain.models import AudioChannel, TranscriptEvent
from copilot_service.ipc.audio_frame import AudioFrameFlag, AudioFrameHeader
from copilot_service.providers.protocols import SpeechToTextProvider
from copilot_service.speech.echo import EchoClassification, EchoClassifier
from copilot_service.speech.revision_policy import RevisionPolicy
from copilot_service.speech.trigger_filter import TriggerFilter


class MetricSink(Protocol):
    def record_nowait(self, record: object) -> object: ...


@dataclass(frozen=True, slots=True)
class ProcessedTranscript:
    event: TranscriptEvent
    should_generate: bool
    context_eligible: bool
    echo: EchoClassification


@dataclass(frozen=True, slots=True)
class SpeechStatus:
    code: str
    channel: AudioChannel | None
    sequence: int | None


EventSink = Callable[[ProcessedTranscript], object | Awaitable[object]]
StatusSink = Callable[[SpeechStatus], object | Awaitable[object]]


class SpeechPipeline:
    def __init__(
        self,
        provider: SpeechToTextProvider,
        *,
        event_sink: EventSink | None = None,
        status_sink: StatusSink | None = None,
        revision_policy: RevisionPolicy | None = None,
        trigger_filter: TriggerFilter | None = None,
        echo_classifier: EchoClassifier | None = None,
        maximum_transcript_bytes: int = 4096,
        maximum_segment_ns: int = 30_000_000_000,
    ) -> None:
        if maximum_transcript_bytes <= 0 or maximum_segment_ns <= 0:
            raise ValueError("speech pipeline bounds must be positive")
        self._provider = provider
        self._event_sink = event_sink
        self._status_sink = status_sink
        self._revision_policy = revision_policy or RevisionPolicy()
        self._trigger_filter = trigger_filter or TriggerFilter()
        self._echo_classifier = echo_classifier or EchoClassifier()
        self._maximum_transcript_bytes = maximum_transcript_bytes
        self._maximum_segment_ns = maximum_segment_ns
        self._segment_start: dict[AudioChannel, int] = {}
        self._no_trigger_until: dict[tuple[AudioChannel, UUID | None], int] = {}
        self._envelopes: dict[AudioChannel, deque[tuple[int, int, float]]] = defaultdict(
            lambda: deque(maxlen=1800)
        )
        self._remote_finals: deque[tuple[TranscriptEvent, tuple[float, ...]]] = deque(maxlen=8)
        self._closed = False

    async def warmup(self) -> None:
        self._require_open()
        await self._provider.warmup()

    @property
    def current_queue_depth(self) -> int | None:
        value = getattr(self._provider, "current_queue_depth", None)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        return value

    def attach_status_sink(self, sink: StatusSink) -> None:
        self._require_open()
        if self._status_sink is not None:
            raise RuntimeError("speech status sink is already attached")
        self._status_sink = sink

    async def push_audio(
        self, header: AudioFrameHeader, pcm_s16le: bytes
    ) -> tuple[ProcessedTranscript, ...]:
        self._require_open()
        self._record_frame(header, pcm_s16le)
        try:
            events = await self._provider.push_audio(header, pcm_s16le)
            processed = list(
                await self._process(
                    events,
                    force_no_trigger=bool(header.flags & AudioFrameFlag.NO_TRIGGER),
                )
            )
            started = self._segment_start.setdefault(header.channel, header.capture_monotonic_ns)
            if header.capture_monotonic_ns - started >= self._maximum_segment_ns:
                processed.extend(await self.flush(header.channel))
                self._segment_start.pop(header.channel, None)
            return tuple(processed)
        except Exception:
            await self._emit_status("asr_unavailable", header.channel, header.sequence)
            return ()

    async def flush(self, channel: AudioChannel) -> tuple[ProcessedTranscript, ...]:
        self._require_open()
        try:
            events = await self._provider.flush(channel)
        except Exception:
            await self._emit_status("asr_unavailable", channel, None)
            return ()
        self._segment_start.pop(channel, None)
        return await self._process(events)

    async def reset_audio_stream(self, session_id: UUID | str, reason: str) -> None:
        self._require_open()
        parsed = UUID(str(session_id))
        await self._provider.reset(str(parsed), reason)
        self._revision_policy.clear_session(parsed)
        self._segment_start.clear()
        self._no_trigger_until.clear()
        self._envelopes.clear()
        self._remote_finals.clear()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._provider.aclose()

    async def _process(
        self,
        events: Sequence[TranscriptEvent],
        *,
        force_no_trigger: bool = False,
    ) -> tuple[ProcessedTranscript, ...]:
        result: list[ProcessedTranscript] = []
        for event in events:
            if len(event.text.encode("utf-8")) > self._maximum_transcript_bytes:
                await self._emit_status("transcript_too_long", event.channel, event.end_sequence)
                await self._provider.reset(str(event.session_id), "transcript_too_long")
                self._revision_policy.clear_session(event.session_id)
                self._segment_start.pop(event.channel, None)
                continue
            if not self._revision_policy.accept(event):
                continue
            envelope = self._event_envelope(event)
            echo = EchoClassification.INDEPENDENT
            context_eligible = True
            if event.type == "transcript_final" and event.channel is AudioChannel.ME:
                echo = self._classify_microphone(event, envelope)
                context_eligible = echo is not EchoClassification.DUPLICATE
            if event.type == "transcript_final" and event.channel is AudioChannel.REMOTE:
                self._remote_finals.append((event, envelope))
            no_trigger = bool(
                force_no_trigger
                or event.end_sequence
                <= self._no_trigger_until.get((event.channel, event.session_id), -1)
                or event.end_sequence <= self._no_trigger_until.get((event.channel, None), -1)
            )
            processed = ProcessedTranscript(
                event=event,
                should_generate=self._trigger_filter.should_generate(event, no_trigger=no_trigger),
                context_eligible=context_eligible,
                echo=echo,
            )
            result.append(processed)
            await self._emit_event(processed)
        return tuple(result)

    def _record_frame(self, header: AudioFrameHeader, pcm_s16le: bytes) -> None:
        if len(pcm_s16le) != header.payload_bytes:
            raise ValueError("PCM payload length does not match its audio header")
        if header.flags & AudioFrameFlag.NO_TRIGGER:
            self._no_trigger_until[(header.channel, None)] = max(
                header.sequence,
                self._no_trigger_until.get((header.channel, None), -1),
            )
        samples = memoryview(pcm_s16le).cast("h")
        if samples:
            energy = sum(float(sample) * float(sample) for sample in samples) / len(samples)
            rms = math.sqrt(energy) / 32768.0
        else:
            rms = 0.0
        self._envelopes[header.channel].append((header.sequence, header.capture_monotonic_ns, rms))

    def _event_envelope(self, event: TranscriptEvent) -> tuple[float, ...]:
        return tuple(
            rms
            for sequence, _capture_ns, rms in self._envelopes[event.channel]
            if event.start_sequence <= sequence <= event.end_sequence
        )

    def _classify_microphone(
        self, event: TranscriptEvent, envelope: Sequence[float]
    ) -> EchoClassification:
        best = EchoClassification.INDEPENDENT
        for remote, remote_envelope in reversed(self._remote_finals):
            if remote.capture_end_monotonic_ns < event.capture_start_monotonic_ns:
                break
            classification = self._echo_classifier.classify(
                remote,
                event,
                remote_envelope=remote_envelope,
                microphone_envelope=envelope,
            )
            if classification is EchoClassification.DUPLICATE:
                return classification
            if classification is EchoClassification.UNCERTAIN:
                best = classification
        return best

    async def _emit_event(self, value: ProcessedTranscript) -> None:
        if self._event_sink is None:
            return
        result = self._event_sink(value)
        if inspect.isawaitable(result):
            await result

    async def _emit_status(
        self, code: str, channel: AudioChannel | None, sequence: int | None
    ) -> None:
        if self._status_sink is None:
            return
        result = self._status_sink(SpeechStatus(code, channel, sequence))
        if inspect.isawaitable(result):
            await result

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("speech pipeline is closed")


__all__ = ["ProcessedTranscript", "SpeechPipeline", "SpeechStatus"]
