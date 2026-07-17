from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from copilot_service.clock import Clock, SystemClock
from copilot_service.domain.models import AudioChannel, TranscriptEvent
from copilot_service.ipc.audio_frame import AudioFrameHeader


_DEFAULT_SESSION = UUID("11111111-1111-1111-1111-111111111111")


class FakeSpeechToTextProvider:
    def __init__(
        self,
        revisions: Sequence[str],
        *,
        session_id: UUID = _DEFAULT_SESSION,
        clock: Clock | None = None,
        language: str = "en",
        confidence: float = 1.0,
    ) -> None:
        if not revisions or any(not isinstance(text, str) for text in revisions):
            raise ValueError("at least one transcript revision is required")
        self._script = tuple(revisions)
        self._session_id = session_id
        self._clock = clock or SystemClock()
        self._language = language
        self._confidence = confidence
        self._frames: dict[AudioChannel, list[AudioFrameHeader]] = {
            AudioChannel.REMOTE: [],
            AudioChannel.ME: [],
        }
        self._finalized: set[tuple[UUID, AudioChannel, int, int]] = set()
        self._closed = False

    async def warmup(self) -> None:
        self._require_open()

    async def push_audio(
        self, header: AudioFrameHeader, pcm_s16le: bytes
    ) -> Sequence[TranscriptEvent]:
        self._require_open()
        if len(pcm_s16le) != header.payload_bytes:
            raise ValueError("PCM payload length does not match its audio header")
        frames = self._frames[header.channel]
        if frames and header.sequence <= frames[-1].sequence:
            raise ValueError("per-channel audio sequence must increase")
        frames.append(header)
        return ()

    async def flush(self, channel: AudioChannel) -> Sequence[TranscriptEvent]:
        self._require_open()
        frames = self._frames[channel]
        if not frames:
            return ()
        first, last = frames[0], frames[-1]
        scoped = (self._session_id, channel, first.sequence, last.sequence)
        if scoped in self._finalized:
            return ()
        self._finalized.add(scoped)
        utterance_id = f"{channel.value}:{first.sequence}:{last.sequence}"
        events = tuple(
            TranscriptEvent(
                protocol_version=1,
                type=(
                    "transcript_final" if revision == len(self._script) else "transcript_partial"
                ),
                session_id=self._session_id,
                utterance_id=utterance_id,
                revision=revision,
                request_id=None,
                service_emitted_monotonic_ns=self._clock.monotonic_ns(),
                channel=channel,
                start_sequence=first.sequence,
                end_sequence=last.sequence,
                capture_start_monotonic_ns=first.capture_monotonic_ns,
                capture_end_monotonic_ns=last.capture_monotonic_ns,
                text=text,
                language=self._language,
                confidence=self._confidence,
            )
            for revision, text in enumerate(self._script, start=1)
        )
        return events

    async def reset(self, session_id: str, reason: str) -> None:
        self._require_open()
        if not reason:
            raise ValueError("reset reason is required")
        self._session_id = UUID(session_id)
        for frames in self._frames.values():
            frames.clear()
        self._finalized.clear()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        for frames in self._frames.values():
            frames.clear()

    async def feed_test_utterance(
        self,
        *,
        start_sequence: int,
        end_sequence: int,
        channel: AudioChannel = AudioChannel.REMOTE,
        capture_start_monotonic_ns: int = 1_000_000_000,
        capture_end_monotonic_ns: int = 2_000_000_000,
    ) -> Sequence[TranscriptEvent]:
        if start_sequence > end_sequence:
            raise ValueError("start sequence must not exceed end sequence")
        flags = 0 if channel is AudioChannel.REMOTE else 2
        await self.push_audio(
            AudioFrameHeader(channel, flags, start_sequence, capture_start_monotonic_ns, 320, 640),
            bytes(640),
        )
        if end_sequence != start_sequence:
            await self.push_audio(
                AudioFrameHeader(
                    channel,
                    flags,
                    end_sequence,
                    capture_end_monotonic_ns,
                    320,
                    640,
                ),
                bytes(640),
            )
        return await self.flush(channel)

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("ASR provider is closed")


__all__ = ["FakeSpeechToTextProvider"]
