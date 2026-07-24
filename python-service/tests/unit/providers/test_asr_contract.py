from array import array
from dataclasses import FrozenInstanceError
from pathlib import Path
import sys
from types import ModuleType
from uuid import UUID

import pytest

from copilot_service.domain.models import AudioChannel
from copilot_service.ipc.audio_frame import AudioFrameFlag, AudioFrameHeader
from copilot_service.providers.fakes import FakeSpeechToTextProvider
from copilot_service.providers.protocols import EmbeddedQuery, SpeechToTextProvider
from copilot_service.providers.sherpa_zipformer import (
    SherpaHypothesis,
    SherpaModelFiles,
    SherpaZipformerProvider,
    _load_sherpa_runtime,
)
from copilot_service.providers.whisper_cpp import (
    WhisperCppProvider,
    WhisperHypothesis,
)
from tests.fakes.clock import FakeClock


SESSION = UUID("11111111-1111-1111-1111-111111111111")
PCM = bytes(640)


def test_sherpa_runtime_import_is_bound_to_verified_artifact_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = tmp_path / "sherpa_onnx"
    package.mkdir()
    (package / "__init__.py").write_text("ORIGIN = 'verified-artifact'\n", encoding="utf-8")
    for name in tuple(sys.modules):
        if name == "sherpa_onnx" or name.startswith("sherpa_onnx."):
            monkeypatch.delitem(sys.modules, name)

    module = _load_sherpa_runtime(tmp_path)

    assert module.ORIGIN == "verified-artifact"
    assert Path(module.__file__).resolve().is_relative_to(tmp_path.resolve())


def test_sherpa_runtime_rejects_preloaded_foreign_submodule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = tmp_path / "sherpa_onnx"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    for name in tuple(sys.modules):
        if name == "sherpa_onnx" or name.startswith("sherpa_onnx."):
            monkeypatch.delitem(sys.modules, name)
    foreign = ModuleType("sherpa_onnx.lib._sherpa_onnx")
    foreign.__file__ = "/tmp/foreign/_sherpa_onnx.so"
    monkeypatch.setitem(sys.modules, foreign.__name__, foreign)

    with pytest.raises(RuntimeError, match="module state is unverified"):
        _load_sherpa_runtime(tmp_path)


def frame(channel: AudioChannel, sequence: int, capture_ns: int) -> AudioFrameHeader:
    flags = AudioFrameFlag.NO_TRIGGER if channel is AudioChannel.ME else 0
    return AudioFrameHeader(channel, flags, sequence, capture_ns, 320, 640)


@pytest.mark.asyncio
async def test_provider_emits_monotonic_revisions_and_one_final() -> None:
    provider = FakeSpeechToTextProvider(
        ["Can we", "Can we deliver", "Can we deliver?"], session_id=SESSION
    )
    events = await provider.feed_test_utterance(start_sequence=100, end_sequence=420)
    assert isinstance(provider, SpeechToTextProvider)
    assert [event.revision for event in events] == [1, 2, 3]
    assert [event.type for event in events] == [
        "transcript_partial",
        "transcript_partial",
        "transcript_final",
    ]
    assert events[-1].utterance_id == "remote:100:420"
    assert len([event for event in events if event.type == "transcript_final"]) == 1


@pytest.mark.asyncio
async def test_interleaved_channels_use_their_own_capture_frames_and_service_clock() -> None:
    clock = FakeClock(start_monotonic_ns=900_000_000_000)
    provider = FakeSpeechToTextProvider(["stable"], session_id=SESSION, clock=clock)
    await provider.push_audio(frame(AudioChannel.REMOTE, 10, 1_000), PCM)
    await provider.push_audio(frame(AudioChannel.ME, 11, 9_000_000), PCM)
    await provider.push_audio(frame(AudioChannel.REMOTE, 80, 1_070), PCM)
    await provider.push_audio(frame(AudioChannel.ME, 900, 9_000_900), PCM)
    clock.advance_ms(7)

    remote = (await provider.flush(AudioChannel.REMOTE))[0]
    mine = (await provider.flush(AudioChannel.ME))[0]

    assert (remote.capture_start_monotonic_ns, remote.capture_end_monotonic_ns) == (
        1_000,
        1_070,
    )
    assert (mine.capture_start_monotonic_ns, mine.capture_end_monotonic_ns) == (
        9_000_000,
        9_000_900,
    )
    assert remote.service_emitted_monotonic_ns >= 900_007_000_000
    assert remote.service_emitted_monotonic_ns != remote.capture_end_monotonic_ns
    assert mine.service_emitted_monotonic_ns >= remote.service_emitted_monotonic_ns


@pytest.mark.asyncio
async def test_flush_never_emits_a_second_final_for_the_same_scoped_utterance() -> None:
    provider = FakeSpeechToTextProvider(["one", "done"], session_id=SESSION)
    await provider.push_audio(frame(AudioChannel.REMOTE, 2, 20), PCM)
    await provider.push_audio(frame(AudioChannel.REMOTE, 4, 40), PCM)
    first = await provider.flush(AudioChannel.REMOTE)
    second = await provider.flush(AudioChannel.REMOTE)
    assert len([event for event in first if event.type == "transcript_final"]) == 1
    assert second == ()


def test_embedded_query_is_immutable_and_validates_dimension() -> None:
    query = EmbeddedQuery(
        text="query",
        vector=(0.25, 0.75),
        provider_id="provider",
        dimension=2,
    )
    assert query.vector == (0.25, 0.75)
    with pytest.raises(FrozenInstanceError):
        query.text = "changed"  # type: ignore[misc]
    with pytest.raises(ValueError, match="dimension"):
        EmbeddedQuery(text="query", vector=(1.0,), provider_id="provider", dimension=2)


class WhisperBindingFake:
    def __init__(self, hypothesis: WhisperHypothesis | None = None) -> None:
        self.calls = 0
        self.closed = 0
        self.hypothesis = hypothesis or WhisperHypothesis("stable text", "en", 0.9)

    def warmup(self) -> None:
        pass

    def transcribe(self, pcm_s16le: bytearray, sample_count: int) -> WhisperHypothesis:
        self.calls += 1
        return self.hypothesis

    def reset(self) -> None:
        pass

    def close(self) -> None:
        self.closed += 1


@pytest.mark.asyncio
async def test_whisper_adapter_ignores_silence_and_releases_shared_binding_once() -> None:
    binding = WhisperBindingFake()
    provider = WhisperCppProvider(
        library_path="unused",
        model_path="unused",
        revision="full-revision",
        runtime_variant="metal",
        endpoint_silence_ms=200,
        binding=binding,
        session_id=SESSION,
    )
    await provider.warmup()
    assert await provider.push_audio(frame(AudioChannel.REMOTE, 1, 1_000), bytes(640)) == ()
    assert binding.calls == 0
    await provider.aclose()
    await provider.aclose()
    assert binding.closed == 1


@pytest.mark.asyncio
async def test_whisper_adapter_transcribes_once_at_endpoint() -> None:
    binding = WhisperBindingFake()
    provider = WhisperCppProvider(
        library_path="unused",
        model_path="unused",
        revision="full-revision",
        runtime_variant="metal",
        endpoint_silence_ms=200,
        binding=binding,
        session_id=SESSION,
    )
    speech = array("h", [1_000] * 320).tobytes()

    try:
        for sequence in range(10):
            assert await provider.push_audio(
                frame(AudioChannel.REMOTE, sequence, sequence * 20_000_000), speech
            ) == ()
        assert binding.calls == 0

        events = ()
        for sequence in range(10, 20):
            events = await provider.push_audio(
                frame(AudioChannel.REMOTE, sequence, sequence * 20_000_000), PCM
            )

        assert binding.calls == 1
        assert [event.type for event in events] == ["transcript_final"]
    finally:
        await provider.aclose()


@pytest.mark.asyncio
async def test_whisper_adapter_rejects_microphone_noise_below_near_end_threshold() -> None:
    binding = WhisperBindingFake()
    provider = WhisperCppProvider(
        library_path="unused",
        model_path="unused",
        revision="full-revision",
        runtime_variant="metal",
        endpoint_silence_ms=200,
        binding=binding,
        session_id=SESSION,
    )
    low_level_noise = array("h", [128] * 320).tobytes()

    try:
        for sequence in range(20):
            assert await provider.push_audio(
                frame(AudioChannel.ME, sequence, sequence * 20_000_000),
                low_level_noise,
            ) == ()
        assert await provider.flush(AudioChannel.ME) == ()
        assert binding.calls == 0
    finally:
        await provider.aclose()


@pytest.mark.asyncio
async def test_whisper_500ms_endpoint_keeps_460ms_pause_and_finalizes_at_500ms() -> None:
    binding = WhisperBindingFake()
    provider = WhisperCppProvider(
        library_path="unused",
        model_path="unused",
        revision="full-revision",
        runtime_variant="metal",
        endpoint_silence_ms=500,
        binding=binding,
        session_id=SESSION,
    )
    speech = array("h", [1_000] * 320).tobytes()

    try:
        for sequence in range(10):
            assert await provider.push_audio(
                frame(AudioChannel.REMOTE, sequence, sequence * 20_000_000), speech
            ) == ()
        for sequence in range(10, 33):
            assert await provider.push_audio(
                frame(AudioChannel.REMOTE, sequence, sequence * 20_000_000), PCM
            ) == ()
        assert binding.calls == 0

        for sequence in range(33, 43):
            assert await provider.push_audio(
                frame(AudioChannel.REMOTE, sequence, sequence * 20_000_000), speech
            ) == ()

        for sequence in range(43, 67):
            assert await provider.push_audio(
                frame(AudioChannel.REMOTE, sequence, sequence * 20_000_000), PCM
            ) == ()
        assert binding.calls == 0

        events = await provider.push_audio(
            frame(AudioChannel.REMOTE, 67, 67 * 20_000_000), PCM
        )

        assert binding.calls == 1
        assert len(events) == 1
        assert events[0].utterance_id == "remote:0:42"
    finally:
        await provider.aclose()


class SherpaBindingFake:
    def __init__(self) -> None:
        self.closed = 0

    def warmup(self) -> None:
        pass

    def accept(self, channel: AudioChannel, pcm_s16le: bytes) -> SherpaHypothesis:
        return SherpaHypothesis("", False, "mixed", 0.0)

    def flush(self, channel: AudioChannel) -> SherpaHypothesis:
        return SherpaHypothesis("", True, "mixed", 0.0)

    def reset(self) -> None:
        pass

    def close(self) -> None:
        self.closed += 1


@pytest.mark.asyncio
async def test_sherpa_adapter_accepts_only_supported_endpoint_settings() -> None:
    with pytest.raises(ValueError, match="endpoint"):
        SherpaZipformerProvider(
            model_files=SherpaModelFiles("e", "d", "j", "t"),
            revision="full-revision",
            runtime_variant="fp32",
            endpoint_silence_ms=225,
            binding=SherpaBindingFake(),
            session_id=SESSION,
        )
    binding = SherpaBindingFake()
    provider = SherpaZipformerProvider(
        model_files=SherpaModelFiles("e", "d", "j", "t"),
        revision="full-revision",
        runtime_variant="fp32",
        endpoint_silence_ms=275,
        binding=binding,
        session_id=SESSION,
    )
    await provider.warmup()
    await provider.aclose()
    assert binding.closed == 1
