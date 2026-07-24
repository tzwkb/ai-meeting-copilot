from __future__ import annotations

import asyncio
import os
import wave
from pathlib import Path

import pytest

from copilot_service.domain.models import AudioChannel, TranscriptEvent
from copilot_service.ipc.audio_frame import AudioFrameHeader
from copilot_service.orchestration.question_assembly import (
    RemoteQuestionAssembler,
    normalize_question_segment,
)
from copilot_service.providers.whisper_cpp import WhisperCppProvider
from copilot_service.speech.pipeline import ProcessedTranscript, SpeechPipeline
from tests.fakes.clock import FakeClock
from tests.unit.orchestration.coordinator_fakes import (
    ImmediateGenerator,
    RecordingMeetingStore,
    RecordingRetriever,
    coordinator_with,
)


pytestmark = [pytest.mark.integration, pytest.mark.requires_models]

_DEFAULT_FIXTURE_ROOT = (
    Path(__file__).resolve().parents[4]
    / "benchmarks/fixtures/private/question-assembly-human-20260724"
)


def _whisper_artifacts() -> tuple[Path, Path] | None:
    root = Path(
        os.environ.get(
            "AMC_LOCAL_WHISPER_ROOT",
            (
                "/Users/spellbook/Library/Application Support/AI Meeting Copilot/"
                "DebugRuntime/artifacts/asr/whisper-cpp"
            ),
        )
    )
    library = (
        root
        / "runtime/libwhisper/extracted/whisper-runtime/libamc_whisper_bridge.dylib"
    )
    model = root / "models/f16/extracted/whisper-model/ggml-large-v3-turbo.bin"
    if not library.is_file() or not model.is_file():
        return None
    return library, model


def _fixture_root() -> Path:
    return Path(os.environ.get("AMC_PUBLIC_HUMAN_AUDIO_ROOT", _DEFAULT_FIXTURE_ROOT))


def _read_pcm(name: str) -> bytes:
    path = _fixture_root() / "derived" / name
    if not path.is_file():
        pytest.skip(f"public human audio fixture is unavailable: {name}")
    with wave.open(str(path), "rb") as source:
        assert source.getframerate() == 16_000
        assert source.getnchannels() == 1
        assert source.getsampwidth() == 2
        return source.readframes(source.getnframes())


def _silence(milliseconds: int) -> bytes:
    assert milliseconds >= 0 and milliseconds % 20 == 0
    return bytes(16_000 * 2 * milliseconds // 1_000)


async def _run_human_audio(
    fragment_names: tuple[str, ...],
    *,
    pauses_ms: tuple[int, ...],
) -> tuple[
    list[ProcessedTranscript],
    ImmediateGenerator,
    RecordingMeetingStore,
    RecordingRetriever,
]:
    assert len(pauses_ms) == len(fragment_names) - 1
    artifacts = _whisper_artifacts()
    if artifacts is None:
        pytest.skip("installed Whisper.cpp artifacts are unavailable")
    library, model = artifacts

    chunks: list[bytes] = []
    for index, name in enumerate(fragment_names):
        chunks.append(_read_pcm(name))
        if index < len(pauses_ms):
            chunks.append(_silence(pauses_ms[index]))
    chunks.append(_silence(700))
    interview_pcm = b"".join(chunks)

    provider = WhisperCppProvider(
        library_path=library,
        model_path=model,
        revision="1.7.6-public-human-fixture",
        runtime_variant="metal",
        endpoint_silence_ms=500,
        initial_prompt="真人访谈，主持人提问，受访者回答",
    )
    clock = FakeClock(start_monotonic_ns=70_000_000_000)
    generator = ImmediateGenerator("完整回答")
    store = RecordingMeetingStore()
    coordinator, _sink, retriever = coordinator_with(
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
        provider,
        event_sink=consume,
        activity_sink=lambda _activity: coordinator.observe_remote_audio_activity(),
    )
    try:
        await pipeline.warmup()
        for sequence, offset in enumerate(range(0, len(interview_pcm), 640)):
            pcm = interview_pcm[offset : offset + 640]
            if len(pcm) < 640:
                pcm += bytes(640 - len(pcm))
            await pipeline.push_audio(
                AudioFrameHeader(
                    AudioChannel.REMOTE,
                    0,
                    sequence,
                    sequence * 20_000_000,
                    320,
                    640,
                ),
                pcm,
            )
            await clock.advance_and_run(0.02)
        await pipeline.flush(AudioChannel.REMOTE)
        await clock.advance_and_run(2.2)
        for _ in range(40):
            await asyncio.sleep(0)
    finally:
        await pipeline.aclose()
        await coordinator.aclose()

    return emitted, generator, store, retriever


def _remote_finals(emitted: list[ProcessedTranscript]) -> list[TranscriptEvent]:
    return [
        item.event
        for item in emitted
        if item.event.type == "transcript_final"
        and item.event.channel is AudioChannel.REMOTE
    ]


def _assert_one_complete_question(
    emitted: list[ProcessedTranscript],
    generator: ImmediateGenerator,
    store: RecordingMeetingStore,
    retriever: RecordingRetriever,
    *,
    minimum_finals: int,
) -> None:
    finals = _remote_finals(emitted)
    assert len(finals) >= minimum_finals
    expected = "\n".join(normalize_question_segment(event.text) for event in finals)
    assert len(store.suggestions) == 1
    assert store.suggestions[0].assembled_question == expected
    assert generator.requests[-1].question_text == expected
    assert retriever.queries[-1] == expected


@pytest.mark.asyncio
async def test_english_human_natural_pause_remains_complete_before_retrieval() -> None:
    emitted, generator, store, retriever = await _run_human_audio(
        ("en-natural-pause.wav",),
        pauses_ms=(),
    )

    assert len(_remote_finals(emitted)) == 1
    _assert_one_complete_question(
        emitted,
        generator,
        store,
        retriever,
        minimum_finals=1,
    )


@pytest.mark.asyncio
async def test_chinese_human_three_fragments_are_reassembled_before_retrieval() -> None:
    emitted, generator, store, retriever = await _run_human_audio(
        ("zh-short-1.wav", "zh-short-2.wav", "zh-short-3.wav"),
        pauses_ms=(600, 900),
    )

    _assert_one_complete_question(
        emitted,
        generator,
        store,
        retriever,
        minimum_finals=3,
    )


@pytest.mark.asyncio
async def test_chinese_human_2200_ms_gap_starts_a_new_question() -> None:
    emitted, _generator, store, _retriever = await _run_human_audio(
        ("zh-short-1.wav", "zh-short-3.wav"),
        pauses_ms=(2_200,),
    )

    assert len(_remote_finals(emitted)) >= 2
    assert len(store.suggestions) == 2
    assert store.suggestions[0].assembly_id != store.suggestions[1].assembly_id


@pytest.mark.asyncio
async def test_long_chinese_human_question_remains_one_complete_question() -> None:
    emitted, generator, store, retriever = await _run_human_audio(
        ("zh-long-1.wav", "zh-long-2.wav", "zh-long-3.wav"),
        pauses_ms=(600, 900),
    )

    _assert_one_complete_question(
        emitted,
        generator,
        store,
        retriever,
        minimum_finals=3,
    )
