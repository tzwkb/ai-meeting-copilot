from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import wave
from array import array
from pathlib import Path

import pytest

from copilot_service.domain.models import AudioChannel
from copilot_service.ipc.audio_frame import AudioFrameHeader
from copilot_service.orchestration.question_assembly import RemoteQuestionAssembler
from copilot_service.providers.whisper_cpp import WhisperCppProvider
from copilot_service.speech.pipeline import ProcessedTranscript, SpeechPipeline
from tests.fakes.clock import FakeClock
from tests.unit.orchestration.coordinator_fakes import (
    ImmediateGenerator,
    RecordingMeetingStore,
    coordinator_with,
)


pytestmark = [pytest.mark.integration, pytest.mark.requires_models]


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
    model = (
        root
        / "models/f16/extracted/whisper-model/ggml-large-v3-turbo.bin"
    )
    if not library.is_file() or not model.is_file():
        return None
    return library, model


def _synthesize(text: str, output: Path) -> bytes:
    aiff = output.with_suffix(".aiff")
    subprocess.run(
        ["say", "-v", "Tingting", "-r", "205", "-o", str(aiff), text],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(aiff),
            "-ar",
            "16000",
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(output),
        ],
        check=True,
        capture_output=True,
    )
    with wave.open(str(output), "rb") as source:
        assert source.getframerate() == 16_000
        assert source.getnchannels() == 1
        assert source.getsampwidth() == 2
        pcm = source.readframes(source.getnframes())
    samples = array("h")
    samples.frombytes(pcm)
    voiced = [index for index, sample in enumerate(samples) if abs(sample) >= 120]
    if not voiced:
        raise AssertionError("local TTS produced no voiced samples")
    padding = 1_600
    start = max(0, voiced[0] - padding)
    end = min(len(samples), voiced[-1] + padding + 1)
    return samples[start:end].tobytes()


@pytest.mark.asyncio
async def test_local_tts_whisper_fragment_is_reassembled_before_retrieval(
    tmp_path: Path,
) -> None:
    artifacts = _whisper_artifacts()
    if (
        artifacts is None
        or shutil.which("say") is None
        or shutil.which("ffmpeg") is None
    ):
        pytest.skip("local TTS or installed Whisper artifacts are unavailable")
    library, model = artifacts
    first_pcm = await asyncio.to_thread(
        _synthesize,
        "你平时是怎么自己挖掘阿尔法的",
        tmp_path / "first.wav",
    )
    second_pcm = await asyncio.to_thread(
        _synthesize,
        "从数据选择到最终判断能不能提交，具体流程是什么",
        tmp_path / "second.wav",
    )
    pause_pcm = bytes(16_000 * 2 * 600 // 1_000)
    trailing_pcm = bytes(16_000 * 2 * 700 // 1_000)
    interview_pcm = first_pcm + pause_pcm + second_pcm + trailing_pcm

    provider = WhisperCppProvider(
        library_path=library,
        model_path=model,
        revision="1.7.6-local-tts-fixture",
        runtime_variant="metal",
        endpoint_silence_ms=500,
        initial_prompt="WorldQuant BRAIN, Alpha, 回测, 提交",
    )
    clock = FakeClock(start_monotonic_ns=60_000_000_000)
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

    finals = [
        item.event
        for item in emitted
        if item.event.type == "transcript_final"
        and item.event.channel is AudioChannel.REMOTE
    ]
    assert len(finals) >= 2
    expected_query = "\n".join(event.text.strip() for event in finals)
    assert retriever.queries[-1] == expected_query
    assert generator.requests[-1].question_text == expected_query
    assert generator.requests[-1].assembly_revision == len(finals)
    assert len(store.suggestions) == 1
    assert store.suggestions[0].assembled_question == expected_query
