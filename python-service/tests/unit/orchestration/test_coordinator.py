from __future__ import annotations

import asyncio
import json

import pytest

from copilot_service.domain.models import AudioChannel
from copilot_service.orchestration.coordinator import EmbeddingAnswerSemanticComparator
from copilot_service.speech.pipeline import ProcessedTranscript
from copilot_service.speech.echo import EchoClassification
from tests.factories import me_final, remote_final, remote_partial
from tests.fakes.clock import FakeClock
from tests.unit.orchestration.coordinator_fakes import (
    ControlledGenerator,
    FixedSemanticComparator,
    GatedGenerator,
    GatedLoadProbe,
    ImmediateGenerator,
    RecordingMetricSink,
    RecordingMeetingStore,
    RecordingRetriever,
    StaticLoadProbe,
    coordinator_with,
)
from tests.unit.orchestration.fakes import FakeEmbeddingProvider


class CountingEmbedding(FakeEmbeddingProvider):
    def __init__(self) -> None:
        self.queries: list[str] = []

    async def embed_query(self, text: str):
        self.queries.append(text)
        return await super().embed_query(text)


class SemanticEmbedding(FakeEmbeddingProvider):
    provider_id = "local-semantic@test-revision"

    def __init__(self) -> None:
        self.documents: tuple[str, ...] = ()

    async def embed_documents(self, texts):
        self.documents = tuple(texts)
        return ((1.0, 0.0), (0.8, 0.6))


@pytest.mark.asyncio
async def test_embedding_semantic_comparator_normalizes_answers_and_returns_cosine() -> None:
    embedding = SemanticEmbedding()
    comparator = EmbeddingAnswerSemanticComparator(embedding)

    similarity = await comparator.compare("  SHIP  Friday ", "Ship Friday!  ")

    assert embedding.documents == ("ship friday", "ship friday!")
    assert similarity == pytest.approx(0.8)
    assert comparator.version == "normalized_answer_cosine_v1:local-semantic@test-revision"


@pytest.mark.asyncio
async def test_new_remote_speech_invalidates_old_stream() -> None:
    generator = ControlledGenerator()
    coordinator, sink, _retriever = coordinator_with(generator)
    await coordinator.on_transcript(remote_final(utterance_id="remote:1:10", text="First question"))
    await generator.wait_until_streaming("remote:1:10")
    await coordinator.on_transcript(remote_partial(utterance_id="remote:20:25", text="Second"))
    await generator.emit_late_delta("remote:1:10", "stale")
    assert "stale" not in sink.visible_text
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_stable_partial_prefetches_without_generating() -> None:
    clock = FakeClock()
    retriever = RecordingRetriever()
    coordinator, sink, _ = coordinator_with(ImmediateGenerator(), clock=clock, retriever=retriever)
    await coordinator.on_transcript(
        remote_partial(utterance_id="remote:1:5", text="German deadline")
    )
    clock.advance_ms(300)
    await coordinator.tick()
    assert retriever.queries == ["German deadline"]
    assert sink.suggestions == []
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_final_reuses_close_partial_and_encodes_query_exactly_once() -> None:
    clock = FakeClock()
    embedding = CountingEmbedding()
    coordinator, _sink, _retriever = coordinator_with(
        ImmediateGenerator(), clock=clock, embedding=embedding
    )
    await coordinator.on_transcript(
        remote_partial(utterance_id="remote:1:5", text="German deadline Thursday")
    )
    clock.advance_ms(300)
    await coordinator.tick()
    await coordinator.on_transcript(
        remote_final(
            utterance_id="remote:1:10",
            revision=2,
            text="German deadline is Thursday",
            end_sequence=10,
        )
    )
    await asyncio.sleep(0)
    assert embedding.queries == ["German deadline Thursday"]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_number_change_repairs_prefetch_with_second_encoding() -> None:
    clock = FakeClock()
    embedding = CountingEmbedding()
    coordinator, _sink, _retriever = coordinator_with(
        ImmediateGenerator(), clock=clock, embedding=embedding
    )
    await coordinator.on_transcript(
        remote_partial(utterance_id="remote:1:5", text="Ship on 17 July")
    )
    clock.advance_ms(300)
    await coordinator.tick()
    await coordinator.on_transcript(
        remote_final(
            utterance_id="remote:1:10",
            revision=2,
            text="Ship on 18 July",
            end_sequence=10,
        )
    )
    await asyncio.sleep(0)
    assert embedding.queries == ["Ship on 17 July", "Ship on 18 July"]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_microphone_final_updates_context_but_never_generates() -> None:
    generator = ImmediateGenerator()
    coordinator, sink, _retriever = coordinator_with(generator)
    processed = ProcessedTranscript(
        event=me_final(text="My context"),
        should_generate=False,
        context_eligible=True,
        echo=EchoClassification.INDEPENDENT,
    )
    await coordinator.on_transcript(processed)
    await asyncio.sleep(0)
    assert processed.event.channel is AudioChannel.ME
    assert sink.suggestions == []
    assert generator.requests == []
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_force_generate_uses_current_stable_partial() -> None:
    generator = ImmediateGenerator()
    coordinator, sink, _retriever = coordinator_with(generator)
    partial = remote_partial(utterance_id="remote:1:5", text="Current partial")
    await coordinator.on_transcript(partial)
    request_id = coordinator.force_generate()
    assert request_id == "request-1"
    for _ in range(10):
        if sink.suggestions:
            break
        await asyncio.sleep(0)
    assert sink.suggestions[-1].utterance_id == partial.utterance_id
    await coordinator.aclose()


@pytest.mark.parametrize(
    "new_speech",
    [
        remote_partial(utterance_id="remote:500:520", text="new remote speech", end_sequence=520),
        me_final(utterance_id="me:500:520", text="new microphone speech", end_sequence=520),
    ],
    ids=["remote", "microphone"],
)
@pytest.mark.asyncio
async def test_quality_skips_when_new_speech_arrives_before_admission(
    new_speech,
) -> None:
    load = GatedLoadProbe()
    metrics = RecordingMetricSink()
    quality = ImmediateGenerator("secret quality answer")
    coordinator, sink, _retriever = coordinator_with(
        ImmediateGenerator("fast answer"),
        quality_generator=quality,
        adaptive_quality_enabled=True,
        load_probe=load,
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=metrics,
    )

    await coordinator.on_transcript(remote_final(text="SECRET-fast-trigger"))
    await load.started.wait()
    await coordinator.on_transcript(new_speech)
    await _wait_until(lambda: bool(metrics.records))

    assert quality.requests == []
    assert [record.status for record in metrics.records] == ["skipped_new_speech"]
    assert "secret quality answer" not in sink.visible_text
    await coordinator.aclose()


@pytest.mark.parametrize(
    "new_speech",
    [
        remote_partial(utterance_id="remote:600:620", text="remote interruption", end_sequence=620),
        me_final(utterance_id="me:600:620", text="microphone interruption", end_sequence=620),
    ],
    ids=["remote", "microphone"],
)
@pytest.mark.asyncio
async def test_quality_stops_and_never_emits_after_new_speech_mid_stream(
    new_speech,
) -> None:
    quality = GatedGenerator("quality final must stay hidden")
    metrics = RecordingMetricSink()
    coordinator, sink, _retriever = coordinator_with(
        ImmediateGenerator("fast stays visible"),
        quality_generator=quality,
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(),
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=metrics,
    )

    await coordinator.on_transcript(remote_final(text="Original question"))
    await quality.started.wait()
    await coordinator.on_transcript(new_speech)
    await _wait_until(lambda: quality.cancelled and bool(metrics.records))

    assert "quality" not in sink.visible_text
    assert [record.status for record in metrics.records] == ["skipped_new_speech"]
    await coordinator.aclose()


@pytest.mark.parametrize(
    ("ingress_pending", "asr_pending"),
    [(1, 0), (0, 1), (None, 0), (0, None)],
    ids=["ingress", "asr", "ingress-unknown", "asr-unknown"],
)
@pytest.mark.asyncio
async def test_quality_skips_when_load_is_backlogged_or_unknown(
    ingress_pending: int | None,
    asr_pending: int | None,
) -> None:
    embedding = CountingEmbedding()
    retriever = RecordingRetriever()
    quality = ImmediateGenerator("quality should not run")
    metrics = RecordingMetricSink()
    coordinator, _sink, _ = coordinator_with(
        ImmediateGenerator(),
        embedding=embedding,
        retriever=retriever,
        quality_generator=quality,
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(
            ingress_pending=ingress_pending,
            asr_pending=asr_pending,
        ),
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=metrics,
    )

    await coordinator.on_transcript(remote_final(text="single prepared context"))
    await _wait_until(lambda: bool(metrics.records))

    assert quality.requests == []
    assert embedding.queries == ["single prepared context"]
    assert retriever.queries == ["single prepared context"]
    assert [record.status for record in metrics.records] == ["skipped_load"]
    await coordinator.aclose()


@pytest.mark.parametrize(
    ("clock_ns", "capture_end_ns"),
    [(3_000_000_001, 1_000_000_000), (900_000_000, 1_000_000_000)],
    ids=["over-budget", "timestamp-unknown"],
)
@pytest.mark.asyncio
async def test_quality_skips_when_fast_first_sentence_latency_is_unhealthy_or_unknown(
    clock_ns: int,
    capture_end_ns: int,
) -> None:
    quality = ImmediateGenerator("quality should not run")
    metrics = RecordingMetricSink()
    coordinator, _sink, _retriever = coordinator_with(
        ImmediateGenerator(),
        clock=FakeClock(start_monotonic_ns=clock_ns),
        quality_generator=quality,
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(),
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=metrics,
    )

    await coordinator.on_transcript(
        remote_final(
            text="latency probe",
            capture_end_monotonic_ns=capture_end_ns,
        )
    )
    await _wait_until(lambda: bool(metrics.records))

    assert quality.requests == []
    assert [record.status for record in metrics.records] == ["skipped_load"]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_quality_never_delays_first_complete_fast_sentence() -> None:
    fast = GatedGenerator("complete fast final")
    quality = GatedGenerator("quality final")
    coordinator, sink, _retriever = coordinator_with(
        fast,
        quality_generator=quality,
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(),
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=RecordingMetricSink(),
    )

    await coordinator.on_transcript(remote_final(text="Show the first sentence now"))
    await fast.started.wait()
    await _wait_until(lambda: "complete fast final draft" in sink.visible_text)

    assert not quality.started.is_set()
    fast.release.set()
    await quality.started.wait()
    assert "complete fast final draft" in sink.visible_text
    await coordinator.aclose()


@pytest.mark.parametrize(
    ("fast_ids", "quality_ids", "similarity", "expected"),
    [
        (("S1",), ("S2",), 1.0, "applied"),
        (("S1", "S2"), ("S2", "S1"), 1.0, "no_material_change"),
        (("S1",), ("S1",), 0.90, "no_material_change"),
        (("S1",), ("S1",), 0.89, "applied"),
    ],
    ids=["source-set", "source-order", "semantic-equal", "semantic-low"],
)
@pytest.mark.asyncio
async def test_quality_applies_only_for_source_set_or_low_semantic_similarity(
    fast_ids: tuple[str, ...],
    quality_ids: tuple[str, ...],
    similarity: float,
    expected: str,
) -> None:
    fast = ImmediateGenerator("The launch is Friday.", source_ids=fast_ids)
    quality = ImmediateGenerator("Friday is the launch day.", source_ids=quality_ids)
    comparator = FixedSemanticComparator(similarity)
    metrics = RecordingMetricSink()
    coordinator, sink, _retriever = coordinator_with(
        fast,
        quality_generator=quality,
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(),
        semantic_comparator=comparator,
        metrics=metrics,
        material_change_threshold=0.90,
    )

    await coordinator.on_transcript(remote_final(text="When is launch?"))
    await _wait_until(lambda: bool(metrics.records))

    assert [record.status for record in metrics.records] == [expected]
    if expected == "applied":
        assert sink.suggestions[-1].text == "Friday is the launch day."
    else:
        assert sink.suggestions[-1].text == "The launch is Friday."
    assert len(comparator.calls) == (0 if set(fast_ids) != set(quality_ids) else 1)
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_quality_reuses_fast_typed_request_without_second_retrieval() -> None:
    embedding = CountingEmbedding()
    retriever = RecordingRetriever()
    fast = ImmediateGenerator("Fast answer")
    quality = ImmediateGenerator("Quality answer")
    metrics = RecordingMetricSink()
    coordinator, _sink, _ = coordinator_with(
        fast,
        embedding=embedding,
        retriever=retriever,
        quality_generator=quality,
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(),
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=metrics,
    )

    await coordinator.on_transcript(remote_final(text="Reuse this request"))
    await _wait_until(lambda: bool(metrics.records))

    assert quality.requests[0] is fast.requests[0]
    assert embedding.queries == ["Reuse this request"]
    assert retriever.queries == ["Reuse this request"]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_applied_quality_uses_the_normal_single_persistence_path() -> None:
    store = RecordingMeetingStore()
    metrics = RecordingMetricSink()
    coordinator, _sink, _retriever = coordinator_with(
        ImmediateGenerator("fast persisted fallback"),
        quality_generator=ImmediateGenerator("quality persisted result"),
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(),
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=metrics,
        meeting_store=store,
    )

    await coordinator.on_transcript(remote_final(text="Persist the selected answer"))
    await _wait_until(lambda: bool(metrics.records))

    assert [suggestion.text for suggestion in store.suggestions] == ["quality persisted result"]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_quality_metric_is_once_only_approved_and_content_free() -> None:
    secret = "SECRET-McCain-quality-body"
    outcomes: list[str] = []
    serialized: list[str] = []
    cases = (
        (StaticLoadProbe(ingress_pending=1), FixedSemanticComparator(0.1), "skipped_load"),
        (StaticLoadProbe(), FixedSemanticComparator(1.0), "no_material_change"),
        (StaticLoadProbe(), FixedSemanticComparator(0.1), "applied"),
    )
    for load, comparator, expected in cases:
        metrics = RecordingMetricSink()
        coordinator, _sink, _retriever = coordinator_with(
            ImmediateGenerator(f"{secret} fast", source_ids=("S1",)),
            quality_generator=ImmediateGenerator(
                f"{secret} quality https://secret.invalid",
                source_ids=("S1",),
            ),
            adaptive_quality_enabled=True,
            load_probe=load,
            semantic_comparator=comparator,
            metrics=metrics,
        )
        await coordinator.on_transcript(remote_final(text=f"{secret} transcript"))
        await _wait_until(lambda: bool(metrics.records))
        assert len(metrics.records) == 1
        outcomes.append(metrics.records[0].status)
        serialized.append(json.dumps(metrics.records[0].model_dump(mode="json")))
        assert metrics.records[0].status == expected
        await coordinator.aclose()

    gated_load = GatedLoadProbe()
    speech_metrics = RecordingMetricSink()
    coordinator, _sink, _retriever = coordinator_with(
        ImmediateGenerator(f"{secret} fast"),
        quality_generator=ImmediateGenerator(f"{secret} hidden quality"),
        adaptive_quality_enabled=True,
        load_probe=gated_load,
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=speech_metrics,
    )
    await coordinator.on_transcript(remote_final(text=f"{secret} transcript"))
    await gated_load.started.wait()
    await coordinator.on_transcript(
        me_final(
            utterance_id="me:900:920",
            end_sequence=920,
            text="microphone interrupts quality",
        )
    )
    await _wait_until(lambda: bool(speech_metrics.records))
    assert len(speech_metrics.records) == 1
    outcomes.append(speech_metrics.records[0].status)
    serialized.append(json.dumps(speech_metrics.records[0].model_dump(mode="json")))
    await coordinator.aclose()

    assert set(outcomes) == {
        "applied",
        "skipped_new_speech",
        "skipped_load",
        "no_material_change",
    }
    assert all(secret not in payload for payload in serialized)
    assert all("S1" not in payload for payload in serialized)
    assert all("https://" not in payload and "similarity" not in payload for payload in serialized)


async def _wait_until(predicate, attempts: int = 200) -> None:
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition did not become true")
