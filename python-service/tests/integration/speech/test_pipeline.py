from __future__ import annotations

from array import array
from collections.abc import Sequence

import pytest

from copilot_service.domain.models import AudioChannel, TranscriptEvent
from copilot_service.ipc.audio_frame import AudioFrameFlag, AudioFrameHeader
from copilot_service.speech.echo import EchoClassification
from copilot_service.speech.pipeline import SpeechActivity, SpeechPipeline, SpeechStatus
from tests.factories import me_final, remote_final, remote_partial


PCM = bytes(640)


def pcm(level: int) -> bytes:
    return array("h", [level] * 320).tobytes()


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
async def test_remote_speech_activity_is_emitted_before_asr_final() -> None:
    activities: list[SpeechActivity] = []
    provider = ScriptedProvider(((),))
    pipeline = SpeechPipeline(provider, activity_sink=activities.append)

    await pipeline.push_audio(
        frame(AudioChannel.REMOTE, 7, capture_ns=140_000_000),
        pcm(1_000),
    )

    assert activities == [
        SpeechActivity(AudioChannel.REMOTE, 7, 140_000_000)
    ]


@pytest.mark.asyncio
async def test_silence_microphone_and_no_trigger_audio_do_not_emit_remote_activity() -> None:
    activities: list[SpeechActivity] = []
    provider = ScriptedProvider(((), (), ()))
    pipeline = SpeechPipeline(provider, activity_sink=activities.append)

    await pipeline.push_audio(frame(AudioChannel.REMOTE, 1), pcm(32))
    await pipeline.push_audio(frame(AudioChannel.ME, 2), pcm(1_000))
    await pipeline.push_audio(
        frame(
            AudioChannel.REMOTE,
            3,
            flags=int(AudioFrameFlag.NO_TRIGGER),
        ),
        pcm(1_000),
    )

    assert activities == []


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
    assert partial_result[0].event.interrupts_current_request
    assert final_result[0].should_generate
    assert final_result[0].event.interrupts_current_request
    assert not microphone_result[0].should_generate
    assert not microphone_result[0].event.interrupts_current_request
    assert microphone_result[0].context_eligible


@pytest.mark.asyncio
async def test_microphone_acknowledgment_hallucination_is_not_emitted() -> None:
    emitted = []
    provider = ScriptedProvider(((me_final(text="Thank you."),),))
    pipeline = SpeechPipeline(provider, event_sink=emitted.append)

    result = await pipeline.push_audio(frame(AudioChannel.ME, 3), PCM)

    assert result == ()
    assert emitted == []


class DuplicateEchoClassifier:
    def classify(self, *_args, **_kwargs) -> EchoClassification:
        return EchoClassification.DUPLICATE

    def classify_live(self, **_kwargs) -> EchoClassification:
        return EchoClassification.INDEPENDENT


@pytest.mark.asyncio
async def test_confirmed_microphone_echo_is_not_emitted() -> None:
    emitted = []
    provider = ScriptedProvider(
        (
            (remote_final(text="Can we ship Thursday?"),),
            (me_final(text="Can we ship Thursday?"),),
        )
    )
    pipeline = SpeechPipeline(
        provider,
        event_sink=emitted.append,
        echo_classifier=DuplicateEchoClassifier(),
    )

    remote = await pipeline.push_audio(frame(AudioChannel.REMOTE, 1), PCM)
    microphone = await pipeline.push_audio(frame(AudioChannel.ME, 2), PCM)

    assert len(remote) == 1
    assert microphone == ()
    assert [item.event.channel for item in emitted] == [AudioChannel.REMOTE]


@pytest.mark.asyncio
async def test_live_remote_envelope_suppresses_echo_before_remote_final() -> None:
    levels = (1_000, 2_000, 5_000, 3_000, 7_000, 2_000) * 4
    event = me_final(
        utterance_id="me:100:123",
        end_sequence=123,
        text="Can we ship Thursday?",
        capture_start_monotonic_ns=100_000_000,
        capture_end_monotonic_ns=560_000_000,
    )
    provider = ScriptedProvider((*([()] * 47), (event,)))
    pipeline = SpeechPipeline(provider)

    for index, level in enumerate(levels):
        assert await pipeline.push_audio(
            frame(
                AudioChannel.REMOTE,
                index,
                capture_ns=index * 20_000_000,
            ),
            pcm(level),
        ) == ()

    result = ()
    for index, level in enumerate(levels):
        result = await pipeline.push_audio(
            frame(
                AudioChannel.ME,
                100 + index,
                capture_ns=100_000_000 + index * 20_000_000,
            ),
            pcm(int(level * 0.4)),
        )

    assert result == ()


@pytest.mark.asyncio
async def test_filler_only_remote_events_do_not_generate_or_interrupt() -> None:
    provider = ScriptedProvider(
        (
            (remote_partial(revision=1, text="Shh."),),
            (remote_final(revision=2, text="嗯，啊，就是，那个，呢"),),
        )
    )
    pipeline = SpeechPipeline(provider)

    partial = await pipeline.push_audio(frame(AudioChannel.REMOTE, 1), PCM)
    final = await pipeline.push_audio(frame(AudioChannel.REMOTE, 2), PCM)

    assert not partial[0].event.interrupts_current_request
    assert not partial[0].should_generate
    assert final == ()


@pytest.mark.asyncio
async def test_duplicate_replay_and_no_trigger_frame_do_not_generate() -> None:
    final = remote_final(revision=1, text="The deadline moved to Thursday")
    provider = ScriptedProvider(((final,), (final,)))
    pipeline = SpeechPipeline(provider)
    replay_flags = int(AudioFrameFlag.REPLAY | AudioFrameFlag.NO_TRIGGER)
    first = await pipeline.push_audio(frame(AudioChannel.REMOTE, 1, flags=replay_flags), PCM)
    second = await pipeline.push_audio(frame(AudioChannel.REMOTE, 2), PCM)
    assert len(first) == 1 and not first[0].should_generate
    assert not first[0].event.interrupts_current_request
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
