from __future__ import annotations

from collections.abc import Sequence

import pytest

from copilot_service.domain.models import AudioChannel, TranscriptEvent
from copilot_service.ipc.audio_frame import AudioFrameFlag, AudioFrameHeader
from copilot_service.speech.pipeline import SpeechPipeline, SpeechStatus
from tests.factories import me_final, remote_final, remote_partial


PCM = bytes(640)


def frame(
    channel: AudioChannel,
    sequence: int,
    *,
    flags: int | None = None,
    capture_ns: int | None = None,
) -> AudioFrameHeader:
    selected_flags = (
        int(AudioFrameFlag.NO_TRIGGER)
        if flags is None and channel is AudioChannel.ME
        else int(flags or 0)
    )
    return AudioFrameHeader(
        channel,
        selected_flags,
        sequence,
        capture_ns if capture_ns is not None else sequence * 20_000_000,
        320,
        640,
    )


class ScriptedProvider:
    def __init__(self, scripts: Sequence[Sequence[TranscriptEvent] | BaseException]) -> None:
        self.scripts = list(scripts)
        self.reset_calls: list[tuple[str, str]] = []
        self.closed = False

    async def warmup(self) -> None:
        pass

    async def push_audio(
        self, _header: AudioFrameHeader, _pcm_s16le: bytes
    ) -> Sequence[TranscriptEvent]:
        value = self.scripts.pop(0) if self.scripts else ()
        if isinstance(value, BaseException):
            raise value
        return value

    async def flush(self, _channel: AudioChannel) -> Sequence[TranscriptEvent]:
        value = self.scripts.pop(0) if self.scripts else ()
        if isinstance(value, BaseException):
            raise value
        return value

    async def reset(self, session_id: str, reason: str) -> None:
        self.reset_calls.append((session_id, reason))

    async def aclose(self) -> None:
        self.closed = True


def test_pipeline_exposes_real_provider_queue_depth_or_unknown() -> None:
    provider = ScriptedProvider(())
    pipeline = SpeechPipeline(provider)
    assert pipeline.current_queue_depth is None

    provider.current_queue_depth = 3
    assert pipeline.current_queue_depth == 3


@pytest.mark.asyncio
async def test_remote_final_triggers_once_and_microphone_only_supplies_context() -> None:
    provider = ScriptedProvider(
        (
            (remote_partial(revision=1, text="What is"),),
            (remote_final(revision=2, text="What is the deadline?"),),
            (me_final(text="I think Thursday"),),
        )
    )
    pipeline = SpeechPipeline(provider)
    partial_result = await pipeline.push_audio(frame(AudioChannel.REMOTE, 1), PCM)
    final_result = await pipeline.push_audio(frame(AudioChannel.REMOTE, 2), PCM)
    microphone_result = await pipeline.push_audio(frame(AudioChannel.ME, 3), PCM)
    assert not partial_result[0].should_generate
    assert final_result[0].should_generate
    assert not microphone_result[0].should_generate
    assert microphone_result[0].context_eligible


@pytest.mark.asyncio
async def test_duplicate_replay_and_no_trigger_frame_do_not_generate() -> None:
    final = remote_final(revision=1, text="The deadline moved to Thursday")
    provider = ScriptedProvider(((final,), (final,)))
    pipeline = SpeechPipeline(provider)
    replay_flags = int(AudioFrameFlag.REPLAY | AudioFrameFlag.NO_TRIGGER)
    first = await pipeline.push_audio(frame(AudioChannel.REMOTE, 1, flags=replay_flags), PCM)
    second = await pipeline.push_audio(frame(AudioChannel.REMOTE, 2), PCM)
    assert len(first) == 1 and not first[0].should_generate
    assert second == ()


@pytest.mark.asyncio
async def test_oversized_provider_final_is_rejected_and_resets_decoder() -> None:
    statuses: list[SpeechStatus] = []
    provider = ScriptedProvider(((remote_final(text="x" * 4097),),))
    pipeline = SpeechPipeline(provider, status_sink=statuses.append)
    assert await pipeline.push_audio(frame(AudioChannel.REMOTE, 1), PCM) == ()
    assert statuses[0].code == "transcript_too_long"
    assert provider.reset_calls[0][1] == "transcript_too_long"


@pytest.mark.asyncio
async def test_asr_exception_emits_content_free_status() -> None:
    statuses: list[SpeechStatus] = []
    provider = ScriptedProvider((RuntimeError("provider body must not escape"),))
    pipeline = SpeechPipeline(provider, status_sink=statuses.append)
    assert await pipeline.push_audio(frame(AudioChannel.REMOTE, 1), PCM) == ()
    assert statuses == [SpeechStatus("asr_unavailable", AudioChannel.REMOTE, 1)]


@pytest.mark.asyncio
async def test_thirty_second_boundary_forces_provider_flush() -> None:
    provider = ScriptedProvider(((), (), (remote_final(text="Boundary final"),)))
    pipeline = SpeechPipeline(provider)
    await pipeline.push_audio(frame(AudioChannel.REMOTE, 1, capture_ns=1), PCM)
    result = await pipeline.push_audio(
        frame(AudioChannel.REMOTE, 1501, capture_ns=30_000_000_001), PCM
    )
    assert len(result) == 1
    assert result[0].event.type == "transcript_final"


@pytest.mark.asyncio
async def test_reset_clears_pre_reset_revision_state() -> None:
    old = remote_final(revision=1, text="Old final")
    provider = ScriptedProvider(((old,), (old,)))
    pipeline = SpeechPipeline(provider)
    assert await pipeline.push_audio(frame(AudioChannel.REMOTE, 1), PCM)
    await pipeline.reset_audio_stream(old.session_id, "clock_discontinuity")
    assert await pipeline.push_audio(frame(AudioChannel.REMOTE, 2), PCM)
