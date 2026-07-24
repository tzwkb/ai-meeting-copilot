from __future__ import annotations

import asyncio
import math
from array import array
from dataclasses import dataclass
from uuid import UUID

import pytest

from copilot_service.domain.models import AudioChannel, TranscriptEvent
from copilot_service.ipc.audio_frame import AudioFrameFlag, AudioFrameHeader
from copilot_service.orchestration.question_assembly import RemoteQuestionAssembler
from copilot_service.speech.pipeline import ProcessedTranscript, SpeechPipeline
from tests.fakes.clock import FakeClock
from tests.unit.orchestration.coordinator_fakes import (
    ImmediateGenerator,
    RecordingMeetingStore,
    coordinator_with,
)


SESSION_ID = UUID("33333333-3333-3333-3333-333333333333")
FRAME_MS = 20
FRAME_SAMPLES = 320
FRAME_BYTES = 640


@dataclass(slots=True)
class _ChannelState:
    active: bool = False
    partial_emitted: bool = False
    silence_frames: int = 0
    segment_index: int = 0
    start_sequence: int = 0
    start_capture_ns: int = 0
    last_speech_sequence: int = 0
    last_speech_capture_ns: int = 0
    utterance_id: str = ""


class EndpointScriptedASR:
    def __init__(
        self,
        *,
        remote_transcripts: tuple[str, ...],
        me_transcripts: tuple[str, ...] = (),
        endpoint_silence_ms: int = 500,
        peak_threshold: int = 256,
        emit_partials: bool = True,
    ) -> None:
        self._scripts = {
            AudioChannel.REMOTE: remote_transcripts,
            AudioChannel.ME: me_transcripts,
        }
        self._states = {
            AudioChannel.REMOTE: _ChannelState(),
            AudioChannel.ME: _ChannelState(),
        }
        self._endpoint_frames = math.ceil(endpoint_silence_ms / FRAME_MS)
        self._peak_threshold = peak_threshold
        self._emit_partials = emit_partials

    async def warmup(self) -> None:
        return None

    async def push_audio(
        self,
        header: AudioFrameHeader,
        pcm_s16le: bytes,
    ) -> tuple[TranscriptEvent, ...]:
        state = self._states[header.channel]
        samples = memoryview(pcm_s16le).cast("h")
        peak = max((abs(sample) for sample in samples), default=0)
        if peak > self._peak_threshold:
            state.silence_frames = 0
            state.last_speech_sequence = header.sequence
            state.last_speech_capture_ns = header.capture_monotonic_ns
            if state.active:
                if (
                    self._emit_partials
                    and
                    not state.partial_emitted
                    and header.capture_monotonic_ns - state.start_capture_ns
                    >= 120_000_000
                ):
                    state.partial_emitted = True
                    return (
                        self._event(
                            header.channel,
                            state,
                            event_type="transcript_partial",
                            revision=1,
                            text=self._script(header.channel, state.segment_index),
                        ),
                    )
                return ()
            state.active = True
            state.start_sequence = header.sequence
            state.start_capture_ns = header.capture_monotonic_ns
            state.utterance_id = f"{header.channel.value}-audio-{state.segment_index + 1}"
            state.partial_emitted = False
            return ()
        if not state.active:
            return ()
        state.silence_frames += 1
        if state.silence_frames < self._endpoint_frames:
            return ()
        return (self._finish(header.channel),)

    async def flush(self, channel: AudioChannel) -> tuple[TranscriptEvent, ...]:
        return (self._finish(channel),) if self._states[channel].active else ()

    async def reset(self, _session_id: str, _reason: str) -> None:
        self._states = {
            AudioChannel.REMOTE: _ChannelState(),
            AudioChannel.ME: _ChannelState(),
        }

    async def aclose(self) -> None:
        return None

    def _finish(self, channel: AudioChannel) -> TranscriptEvent:
        state = self._states[channel]
        script = self._script(channel, state.segment_index)
        event = self._event(
            channel,
            state,
            event_type="transcript_final",
            revision=2,
            text=script,
        )
        state.active = False
        state.partial_emitted = False
        state.silence_frames = 0
        state.segment_index += 1
        return event

    def _script(self, channel: AudioChannel, index: int) -> str:
        scripts = self._scripts[channel]
        if index >= len(scripts):
            raise AssertionError(f"unexpected {channel.value} audio segment {index + 1}")
        return scripts[index]

    @staticmethod
    def _event(
        channel: AudioChannel,
        state: _ChannelState,
        *,
        event_type: str,
        revision: int,
        text: str,
    ) -> TranscriptEvent:
        language = "zh" if any("\u3400" <= character <= "\u9fff" for character in text) else "en"
        return TranscriptEvent.model_validate(
            {
                "protocol_version": 1,
                "type": event_type,
                "session_id": SESSION_ID,
                "utterance_id": state.utterance_id,
                "revision": revision,
                "request_id": None,
                "service_emitted_monotonic_ns": state.last_speech_capture_ns,
                "channel": channel,
                "start_sequence": state.start_sequence,
                "end_sequence": state.last_speech_sequence,
                "capture_start_monotonic_ns": state.start_capture_ns,
                "capture_end_monotonic_ns": state.last_speech_capture_ns,
                "text": text,
                "language": language,
                "confidence": 0.95,
            }
        )


def _speech_pcm(frame_index: int, *, gain: float = 1.0, phase: int = 0) -> bytes:
    amplitude = int((4_000 + (frame_index * 977 + phase * 313) % 5_000) * gain)
    values = array(
        "h",
        (
            int(
                amplitude
                * (
                    0.62 * math.sin((sample + frame_index * 17 + phase) * 0.071)
                    + 0.28 * math.sin((sample + frame_index * 11 + phase) * 0.137)
                )
            )
            for sample in range(FRAME_SAMPLES)
        ),
    )
    return values.tobytes()


def _background_pcm(frame_index: int, *, level: int = 40) -> bytes:
    return array(
        "h",
        (
            int(level * math.sin((sample + frame_index * 5) * 0.193))
            for sample in range(FRAME_SAMPLES)
        ),
    ).tobytes()


def _active(intervals: tuple[tuple[int, int], ...], time_ms: int) -> bool:
    return any(start <= time_ms < end for start, end in intervals)


async def _run_audio_interview(
    *,
    remote_intervals: tuple[tuple[int, int], ...],
    remote_transcripts: tuple[str, ...],
    me_intervals: tuple[tuple[int, int], ...] = (),
    me_transcripts: tuple[str, ...] = (),
    microphone_echo: bool = False,
    emit_partials: bool = True,
) -> tuple[
    list[ProcessedTranscript],
    ImmediateGenerator,
    RecordingMeetingStore,
    object,
    object,
]:
    clock = FakeClock(start_monotonic_ns=50_000_000_000)
    generator = ImmediateGenerator("面试回答")
    store = RecordingMeetingStore()
    coordinator, sink, retriever = coordinator_with(
        generator,
        clock=clock,
        meeting_store=store,
        question_assembler=RemoteQuestionAssembler(),
        auto_generation_handoff_seconds=0.4,
    )
    emitted: list[ProcessedTranscript] = []

    async def consume(item: ProcessedTranscript) -> None:
        emitted.append(item)
        await coordinator.on_transcript(item)

    pipeline = SpeechPipeline(
        EndpointScriptedASR(
            remote_transcripts=remote_transcripts,
            me_transcripts=me_transcripts,
            emit_partials=emit_partials,
        ),
        event_sink=consume,
        activity_sink=lambda _activity: coordinator.observe_remote_audio_activity(),
    )
    end_ms = max(
        *(end for _start, end in remote_intervals),
        *(end for _start, end in me_intervals),
        0,
    ) + 700
    sequence = 0
    for time_ms in range(0, end_ms + FRAME_MS, FRAME_MS):
        remote_pcm = (
            _speech_pcm(time_ms // FRAME_MS, phase=7)
            if _active(remote_intervals, time_ms)
            else _background_pcm(time_ms // FRAME_MS)
        )
        if microphone_echo:
            me_pcm = (
                _speech_pcm(time_ms // FRAME_MS, gain=0.42, phase=7)
                if _active(remote_intervals, time_ms)
                else _background_pcm(time_ms // FRAME_MS, level=18)
            )
        else:
            me_pcm = (
                _speech_pcm(time_ms // FRAME_MS, phase=103)
                if _active(me_intervals, time_ms)
                else _background_pcm(time_ms // FRAME_MS, level=25)
            )
        for channel, pcm, flags in (
            (AudioChannel.REMOTE, remote_pcm, 0),
            (AudioChannel.ME, me_pcm, int(AudioFrameFlag.NO_TRIGGER)),
        ):
            header = AudioFrameHeader(
                channel,
                flags,
                sequence,
                time_ms * 1_000_000,
                FRAME_SAMPLES,
                FRAME_BYTES,
            )
            await pipeline.push_audio(header, pcm)
            sequence += 1
        await clock.advance_and_run(FRAME_MS / 1_000)

    await pipeline.flush(AudioChannel.REMOTE)
    await pipeline.flush(AudioChannel.ME)
    await clock.advance_and_run(2.2)
    for _ in range(30):
        await asyncio.sleep(0)
    await pipeline.aclose()
    await coordinator.aclose()
    return emitted, generator, store, sink, retriever


@pytest.mark.parametrize(
    ("pause_ms", "expected_final_count", "expected_assemblies"),
    (
        (300, 1, 1),
        (600, 2, 1),
        (900, 2, 1),
        (1_500, 2, 1),
        (1_800, 2, 1),
        (2_200, 2, 2),
    ),
)
@pytest.mark.asyncio
async def test_audio_pause_boundaries_match_interviewer_turns(
    pause_ms: int,
    expected_final_count: int,
    expected_assemblies: int,
) -> None:
    first = "你平时怎么自己挖掘 Alpha"
    second = "从数据选择到最终提交的流程是什么"
    remote_transcripts = (
        (f"{first} {second}",)
        if expected_final_count == 1
        else (first, second)
    )
    second_start_ms = 800 - FRAME_MS + pause_ms
    emitted, generator, store, _sink, retriever = await _run_audio_interview(
        remote_intervals=((0, 800), (second_start_ms, second_start_ms + 800)),
        remote_transcripts=remote_transcripts,
    )

    remote_finals = [
        item
        for item in emitted
        if item.event.channel is AudioChannel.REMOTE
        and item.event.type == "transcript_final"
    ]
    assert len(remote_finals) == expected_final_count
    assert len({item.assembly_id for item in store.suggestions}) == expected_assemblies
    if pause_ms <= 1_800:
        expected_question = "\n".join(remote_transcripts)
        assert retriever.queries[-1] == expected_question
        assert generator.requests[-1].question_text == expected_question
        assert store.suggestions[-1].assembled_question == expected_question


@pytest.mark.asyncio
async def test_three_audio_fragments_remain_one_question_during_long_spoken_continuation() -> None:
    transcripts = (
        "先说你怎么选数据",
        "然后怎样构造和回测表达式",
        "最后怎样判断是否值得提交",
    )
    emitted, generator, store, _sink, retriever = await _run_audio_interview(
        remote_intervals=((0, 700), (1_600, 2_400), (3_900, 4_800)),
        remote_transcripts=transcripts,
    )

    assert sum(
        item.event.type == "transcript_final"
        and item.event.channel is AudioChannel.REMOTE
        for item in emitted
    ) == 3
    expected = "\n".join(transcripts)
    assert generator.requests[-1].assembly_revision == 3
    assert generator.requests[-1].question_text == expected
    assert retriever.queries[-1] == expected
    assert len(store.suggestions) == 1


@pytest.mark.asyncio
async def test_long_second_fragment_without_partial_holds_the_open_question() -> None:
    transcripts = (
        "你平时怎么自己挖掘 Alpha",
        "从数据选择到最终判断能不能提交,具体流程是什么",
    )
    _emitted, generator, store, _sink, retriever = await _run_audio_interview(
        remote_intervals=((0, 800), (1_400, 4_400)),
        remote_transcripts=transcripts,
        emit_partials=False,
    )

    expected = "\n".join(transcripts)
    assert generator.requests[-1].assembly_revision == 2
    assert generator.requests[-1].question_text == expected
    assert retriever.queries[-1] == expected
    assert len(store.suggestions) == 1


@pytest.mark.asyncio
async def test_real_candidate_audio_is_a_hard_boundary_for_the_follow_up() -> None:
    first = "请介绍你的 Alpha 挖掘流程"
    follow_up = "那你如何避免过拟合"
    emitted, _generator, store, _sink, _retriever = await _run_audio_interview(
        remote_intervals=((0, 900), (3_400, 4_300)),
        remote_transcripts=(first, follow_up),
        me_intervals=((1_500, 2_700),),
        me_transcripts=("我会先理解数据再做稳健性检验",),
    )

    me_finals = [
        item
        for item in emitted
        if item.event.channel is AudioChannel.ME
        and item.event.type == "transcript_final"
    ]
    assert len(me_finals) == 1
    assert len(store.suggestions) == 2
    assert store.suggestions[0].assembly_id != store.suggestions[1].assembly_id
    assert store.suggestions[0].assembled_question == first
    assert store.suggestions[1].assembled_question == follow_up


@pytest.mark.asyncio
async def test_speaker_echo_on_microphone_does_not_create_a_candidate_boundary() -> None:
    transcript = "How do you validate an Alpha before submission"
    emitted, _generator, store, _sink, _retriever = await _run_audio_interview(
        remote_intervals=((0, 1_200),),
        remote_transcripts=(transcript,),
        me_intervals=((0, 1_200),),
        me_transcripts=(transcript,),
        microphone_echo=True,
    )

    assert not any(
        item.event.channel is AudioChannel.ME
        and item.event.type == "transcript_final"
        for item in emitted
    )
    assert len(store.suggestions) == 1
    assert store.suggestions[0].assembled_question == transcript
