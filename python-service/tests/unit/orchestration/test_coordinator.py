from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from uuid import UUID

import pytest

from copilot_service.config import QualityCalibration
from copilot_service.domain.models import (
    AudioChannel,
    EvidenceStatus,
    SuggestionEvent,
    TranscriptEvent,
)
from copilot_service.generation.models import GenerationDelta, ProviderContextLimits
from copilot_service.generation.generator import AnswerGenerator
from copilot_service.knowledge.indexer import PrioritizedEmbeddingQueue
from copilot_service.orchestration.coordinator import (
    CoordinatorStatus,
    EmbeddingAnswerSemanticComparator,
    RealtimeCoordinator,
)
from copilot_service.retrieval.diagnostics import (
    DiagnosticRetrievalResult,
    RetrievalDiagnostic,
)
from copilot_service.speech.pipeline import ProcessedTranscript
from copilot_service.speech.echo import EchoClassification
from tests.factories import me_final, remote_final, remote_partial, source_ref
from tests.fakes.clock import FakeClock
from tests.unit.orchestration.coordinator_fakes import (
    ControlledGenerator,
    FixedSemanticComparator,
    GatedGenerator,
    GatedLoadProbe,
    GatedSuggestionMeetingStore,
    ImmediateGenerator,
    InMemoryMeetingMemory,
    LoadSnapshot,
    RecordingMetricSink,
    RecordingMeetingStore,
    RecordingRetriever,
    RecordingSink,
    RejectingFinalSink,
    RejectingSuggestionMeetingStore,
    FailingSuggestionMeetingStore,
    StaticLoadProbe,
    SequenceLoadProbe,
    coordinator_with,
)
from tests.unit.orchestration.fakes import FakeEmbeddingProvider


class CountingEmbedding(FakeEmbeddingProvider):
    def __init__(self) -> None:
        self.queries: list[str] = []

    async def embed_query(self, text: str):
        self.queries.append(text)
        return await super().embed_query(text)


class GatedCountingEmbedding(CountingEmbedding):
    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def embed_query(self, text: str):
        self.queries.append(text)
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        return await FakeEmbeddingProvider.embed_query(self, text)


class FailOnceEmbedding(CountingEmbedding):
    async def embed_query(self, text: str):
        self.queries.append(text)
        if len(self.queries) == 1:
            raise RuntimeError("transient embedding failure")
        return await FakeEmbeddingProvider.embed_query(self, text)


class BlockingGenerator:
    async def stream(self, _request, _cancellation):
        await asyncio.Event().wait()
        if False:
            yield


class SelfCancellingGenerator:
    async def stream(self, _request, _cancellation):
        raise asyncio.CancelledError
        yield


class CancellationResistantGenerator:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.finished = asyncio.Event()

    async def stream(self, _request, _cancellation):
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await self.release.wait()
        finally:
            self.finished.set()
        if False:
            yield


class GatedDeltaGenerator:
    def __init__(
        self,
        delta_text: str,
        *,
        delta_degraded: bool = False,
        delta_status: str = "ok",
    ) -> None:
        self.delta_text = delta_text
        self.delta_degraded = delta_degraded
        self.delta_status = delta_status
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def stream(self, request, _cancellation):
        self.started.set()
        streaming = self.delta_status == "streaming_prefix"
        yield GenerationDelta(
            type="delta",
            request_id=request.request_id,
            text=self.delta_text,
            knowledge_source_ids=() if streaming else ("S1",),
            meeting_ref_ids=(),
            degraded=self.delta_degraded,
            status=self.delta_status,
            generation_origin="cloud_streaming" if streaming else "cloud_grounded",
            llm_attempted=True,
            llm_succeeded=not streaming,
        )
        await self.release.wait()
        yield GenerationDelta(
            type="final",
            request_id=request.request_id,
            text="Ship Friday [S1].",
            knowledge_source_ids=("S1",),
            meeting_ref_ids=(),
            degraded=False,
            status="ok",
            generation_origin="cloud_grounded",
            llm_attempted=True,
            llm_succeeded=True,
        )


class PrefixThenCompleteGenerator:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release_complete = asyncio.Event()
        self.complete_emitted = asyncio.Event()
        self.release_final = asyncio.Event()

    async def stream(self, request, _cancellation):
        self.started.set()
        yield GenerationDelta(
            type="delta",
            request_id=request.request_id,
            text="Ship Friday after review…",
            knowledge_source_ids=(),
            meeting_ref_ids=(),
            degraded=False,
            status="streaming_prefix",
            generation_origin="cloud_streaming",
            llm_attempted=True,
            llm_succeeded=False,
        )
        await self.release_complete.wait()
        yield GenerationDelta(
            type="delta",
            request_id=request.request_id,
            text="Ship Friday after review [S1].",
            knowledge_source_ids=("S1",),
            meeting_ref_ids=(),
            degraded=False,
            status="ok",
            generation_origin="cloud_grounded",
            llm_attempted=True,
            llm_succeeded=True,
        )
        self.complete_emitted.set()
        await self.release_final.wait()
        yield GenerationDelta(
            type="final",
            request_id=request.request_id,
            text="Ship Friday after review [S1].",
            knowledge_source_ids=("S1",),
            meeting_ref_ids=(),
            degraded=False,
            status="ok",
            generation_origin="cloud_grounded",
            llm_attempted=True,
            llm_succeeded=True,
        )


class PrefixThenInterruptedGenerator:
    def __init__(self, *, final_text: str = "The release date should be Friday…") -> None:
        self.final_text = final_text

    async def stream(self, request, _cancellation):
        text = "The release date should be Friday…"
        yield GenerationDelta(
            type="delta",
            request_id=request.request_id,
            text=text,
            knowledge_source_ids=(),
            meeting_ref_ids=(),
            degraded=False,
            status="streaming_prefix",
            generation_origin="cloud_streaming",
            llm_attempted=True,
            llm_succeeded=False,
        )
        yield GenerationDelta(
            type="final",
            request_id=request.request_id,
            text=self.final_text,
            knowledge_source_ids=(),
            meeting_ref_ids=(),
            degraded=True,
            status="generation_interrupted",
            generation_origin="local_grounding_fallback",
            llm_attempted=True,
            llm_succeeded=False,
        )


class OneChunkLLM:
    def __init__(self, text: str) -> None:
        self.text = text

    async def stream_answer(self, _messages, _cancellation):
        yield self.text


class SourceRetriever(RecordingRetriever):
    async def query(self, prepared):
        self.queries.append(prepared.text)
        return (source_ref(),)


class DiagnosticSourceRetriever(SourceRetriever):
    def __init__(self) -> None:
        super().__init__()
        self.diagnostic = RetrievalDiagnostic(
            sequence=1,
            query_sha256="a" * 64,
            snapshot_sha256="b" * 64,
            dense_top_score=0.81,
            sparse_top_score=1.2,
            gate_passed=True,
        )

    async def query_with_diagnostic(self, prepared):
        return DiagnosticRetrievalResult(tuple(await self.query(prepared)), self.diagnostic)


class ExactTextSourceRetriever(RecordingRetriever):
    def __init__(self, expected: str) -> None:
        super().__init__()
        self.expected = expected

    async def query(self, prepared):
        self.queries.append(prepared.text)
        return (source_ref(),) if prepared.text == self.expected else ()


class EmptyThenSourceRetriever(RecordingRetriever):
    async def query(self, prepared):
        self.queries.append(prepared.text)
        return () if len(self.queries) == 1 else (source_ref(),)


class MultiSourceRetriever(RecordingRetriever):
    async def query(self, prepared):
        self.queries.append(prepared.text)
        content = "The launch is Friday. Friday is the launch day."
        return (
            replace(source_ref("S1"), content=content),
            replace(source_ref("S2"), content=content),
        )


class FixedSourceRetriever(RecordingRetriever):
    def __init__(self, *, content: str, title: str) -> None:
        super().__init__()
        self.source = replace(source_ref(), content=content, title=title)

    async def query(self, prepared):
        self.queries.append(prepared.text)
        return (self.source,)


class UnavailableRetriever(RecordingRetriever):
    async def query(self, prepared):
        self.queries.append(prepared.text)
        raise RuntimeError("retrieval unavailable")


class SemanticEmbedding(FakeEmbeddingProvider):
    provider_id = "local-semantic@test-revision"

    def __init__(self) -> None:
        self.documents: tuple[str, ...] = ()

    async def embed_documents(self, texts):
        self.documents = tuple(texts)
        return ((1.0, 0.0), (0.8, 0.6))


class GatedSemanticEmbedding(FakeEmbeddingProvider):
    provider_id = "reserved-quality-embedding@immutable-revision"

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def embed_documents(self, texts):
        self.started.set()
        await asyncio.shield(self.release.wait())
        return tuple((1.0, 0.0, 0.0) for _ in texts)


class CancellableQualitySink:
    def __init__(self, blocked_text: str) -> None:
        self.blocked_text = blocked_text
        self.events: list[SuggestionEvent | CoordinatorStatus] = []
        self.started = asyncio.Event()
        self.cancelled = False

    async def __call__(self, event: SuggestionEvent | CoordinatorStatus) -> None:
        if isinstance(event, SuggestionEvent) and event.text == self.blocked_text:
            self.started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        self.events.append(event)

    @property
    def suggestions(self) -> list[SuggestionEvent]:
        return [event for event in self.events if isinstance(event, SuggestionEvent)]


@pytest.mark.asyncio
async def test_embedding_semantic_comparator_normalizes_answers_and_returns_cosine() -> None:
    embedding = SemanticEmbedding()
    comparator = EmbeddingAnswerSemanticComparator(embedding)

    similarity = await comparator.compare("  SHIP  Friday ", "Ship Friday!  ")

    assert embedding.documents == ("ship friday", "ship friday!")
    assert similarity == pytest.approx(0.8)
    assert comparator.version == "normalized_answer_cosine_v1:local-semantic@test-revision"


def test_adaptive_quality_rejects_mismatched_comparator_calibration() -> None:
    comparator = FixedSemanticComparator(0.1)

    with pytest.raises(ValueError, match="quality comparator calibration mismatch"):
        RealtimeCoordinator(
            embedding_provider=FakeEmbeddingProvider(),
            retriever=RecordingRetriever(),
            meeting_memory=InMemoryMeetingMemory(),
            generator=ImmediateGenerator(),
            quality_generator=ImmediateGenerator(),
            meeting_store=None,
            event_sink=lambda _event: None,
            context_limits=ProviderContextLimits(8192),
            adaptive_quality_enabled=True,
            load_probe=StaticLoadProbe(),
            semantic_comparator=comparator,
            quality_calibration=QualityCalibration(
                schema_version=1,
                validation_status="final_validated",
                comparator_version="normalized_answer_cosine_v1:different@revision",
                material_change_threshold=0.9,
            ),
            metrics=RecordingMetricSink(),
        )


@pytest.mark.asyncio
async def test_cancelled_semantic_comparison_never_occupies_realtime_embedding_lane() -> None:
    realtime_provider = CountingEmbedding()
    realtime_queue = PrioritizedEmbeddingQueue(realtime_provider)
    quality_provider = GatedSemanticEmbedding()
    metrics = RecordingMetricSink()
    coordinator, _sink, _retriever = coordinator_with(
        ImmediateGenerator("fast answer."),
        embedding=realtime_queue,  # type: ignore[arg-type]
        quality_generator=ImmediateGenerator("quality answer."),
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(),
        semantic_comparator=EmbeddingAnswerSemanticComparator(quality_provider),
        metrics=metrics,
    )

    try:
        await coordinator.on_transcript(
            remote_final(utterance_id="remote:1:10", text="First question")
        )
        await quality_provider.started.wait()

        await coordinator.on_transcript(
            remote_final(utterance_id="remote:20:30", text="Second question")
        )
        await _wait_until(
            lambda: realtime_provider.queries == ["First question", "Second question"]
        )

        assert not quality_provider.release.is_set()
    finally:
        quality_provider.release.set()
        await coordinator.aclose()
        await realtime_queue.aclose()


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
async def test_filtered_remote_noise_does_not_cancel_old_stream() -> None:
    generator = GatedGenerator("Group rank neutralizes within each group.")
    coordinator, sink, _retriever = coordinator_with(generator)
    original = remote_final(
        utterance_id="remote:1:10",
        text="When would you use group rank?",
    )
    await coordinator.on_transcript(original)
    await generator.started.wait()
    noise = remote_final(
        utterance_id="remote:20:25",
        text="Shh.",
    ).model_copy(update={"interrupts_current_request": False})

    await coordinator.on_transcript(
        ProcessedTranscript(
            event=noise,
            should_generate=False,
            context_eligible=True,
            echo=EchoClassification.INDEPENDENT,
        )
    )

    assert coordinator.latest_request_id == "request-1"
    assert generator.cancelled is False
    generator.release.set()
    await _wait_until(
        lambda: any(
            suggestion.type == "suggestion_final"
            and suggestion.request_id == "request-1"
            for suggestion in sink.suggestions
        )
    )
    assert generator.requests[0].current_utterance == original
    assert generator.cancelled is False
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_new_remote_speech_cancels_old_inflight_final_context() -> None:
    embedding = GatedCountingEmbedding()
    coordinator, sink, _ = coordinator_with(
        ImmediateGenerator(),
        embedding=embedding,
        retriever=SourceRetriever(),
    )
    await coordinator.on_transcript(remote_final(utterance_id="remote:1:10", text="First question"))
    await embedding.started.wait()

    await coordinator.on_transcript(
        remote_partial(utterance_id="remote:20:25", text="Second question")
    )
    await _wait_until(embedding.cancelled.is_set)

    assert sink.suggestions == []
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
async def test_final_reuses_identical_partial_and_encodes_query_exactly_once() -> None:
    clock = FakeClock()
    embedding = CountingEmbedding()
    coordinator, _sink, _retriever = coordinator_with(
        ImmediateGenerator(),
        clock=clock,
        embedding=embedding,
        retriever=SourceRetriever(),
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
            text="German deadline Thursday",
            end_sequence=10,
        )
    )
    await asyncio.sleep(0)
    assert embedding.queries == ["German deadline Thursday"]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_final_revalidates_empty_prefetch_even_when_text_is_identical() -> None:
    clock = FakeClock()
    embedding = CountingEmbedding()
    retriever = EmptyThenSourceRetriever()
    generator = ImmediateGenerator()
    coordinator, sink, _ = coordinator_with(
        generator,
        clock=clock,
        embedding=embedding,
        retriever=retriever,
    )
    event = remote_partial(
        utterance_id="remote:1:5",
        text="German deadline Thursday",
    )
    await coordinator.on_transcript(event)
    clock.advance_ms(300)
    await coordinator.tick()
    await coordinator.on_transcript(
        remote_final(
            utterance_id="remote:1:10",
            revision=2,
            text=event.text,
            end_sequence=10,
        )
    )
    await _wait_until(lambda: bool(sink.suggestions))

    assert embedding.queries == [event.text, event.text]
    assert [source.source_id for source in generator.requests[0].sources] == ["S1"]
    assert sink.suggestions[0].generation_origin == "cloud_grounded"
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_final_confirms_empty_retrieval_without_reembedding_query() -> None:
    embedding = CountingEmbedding()
    retriever = EmptyThenSourceRetriever()
    generator = ImmediateGenerator()
    coordinator, sink, _ = coordinator_with(
        generator,
        embedding=embedding,
        retriever=retriever,
    )
    event = remote_final(
        utterance_id="remote:1:10",
        text="German deadline Thursday",
    )
    await coordinator.on_transcript(event)
    await _wait_until(lambda: bool(sink.suggestions))

    assert embedding.queries == [event.text]
    assert retriever.queries == [event.text, event.text]
    assert [source.source_id for source in generator.requests[0].sources] == ["S1"]
    assert sink.suggestions[0].generation_origin == "cloud_grounded"
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_final_revalidates_close_partial_when_retrieval_result_can_cross_threshold() -> None:
    clock = FakeClock()
    embedding = CountingEmbedding()
    retriever = ExactTextSourceRetriever("German deadline is Thursday")
    generator = ImmediateGenerator()
    coordinator, sink, _ = coordinator_with(
        generator,
        clock=clock,
        embedding=embedding,
        retriever=retriever,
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
    await _wait_until(lambda: bool(sink.suggestions))

    assert embedding.queries == [
        "German deadline Thursday",
        "German deadline is Thursday",
    ]
    assert [source.source_id for source in generator.requests[0].sources] == ["S1"]
    assert sink.suggestions[0].generation_origin == "cloud_grounded"
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_force_generate_shares_inflight_final_context_after_auto_generation() -> None:
    embedding = GatedCountingEmbedding()
    retriever = DiagnosticSourceRetriever()
    generator = ImmediateGenerator()
    coordinator, sink, _ = coordinator_with(
        generator,
        embedding=embedding,
        retriever=retriever,
    )
    event = remote_final(utterance_id="remote:1:10", text="German deadline is Thursday")
    await coordinator.on_transcript(event)
    await embedding.started.wait()

    assert coordinator.force_generate(request_id="manual-request") == "manual-request"
    embedding.release.set()
    await _wait_until(
        lambda: any(suggestion.request_id == "manual-request" for suggestion in sink.suggestions)
    )

    assert embedding.queries == [event.text]
    manual_retrieval = next(
        status
        for status in sink.events
        if isinstance(status, CoordinatorStatus)
        and status.request_id == "manual-request"
        and status.status == "complete"
    )
    assert manual_retrieval.retrieval_diagnostic == retriever.diagnostic
    manual = next(
        suggestion for suggestion in sink.suggestions if suggestion.request_id == "manual-request"
    )
    manual_request = next(
        request for request in generator.requests if request.request_id == "manual-request"
    )
    assert [source.source_id for source in manual_request.sources] == ["S1"]
    assert manual.generation_origin == "cloud_grounded"
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_force_generate_takes_over_before_auto_generation_enters_llm() -> None:
    generator = ImmediateGenerator()
    coordinator, sink, _ = coordinator_with(
        generator,
        retriever=SourceRetriever(),
        auto_generation_handoff_seconds=0.05,
    )
    await coordinator.on_transcript(
        remote_final(utterance_id="remote:1:10", text="German deadline is Thursday")
    )
    await _wait_until(
        lambda: any(
            isinstance(event, CoordinatorStatus) and event.status == "complete"
            for event in sink.events
        )
    )
    assert sink.suggestions == []
    assert generator.requests == []

    assert coordinator.force_generate(request_id="manual-request") == "manual-request"
    await _wait_until(
        lambda: any(
            suggestion.type == "suggestion_final" and suggestion.request_id == "manual-request"
            for suggestion in sink.suggestions
        )
    )

    assert [request.request_id for request in generator.requests] == ["manual-request"]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_duplicate_final_does_not_cancel_force_generation_takeover() -> None:
    generator = GatedGenerator("Friday", source_ids=("S1",))
    memory = InMemoryMeetingMemory()
    meeting_store = RecordingMeetingStore()
    sink = RecordingSink()
    coordinator = RealtimeCoordinator(
        embedding_provider=FakeEmbeddingProvider(),
        retriever=SourceRetriever(),
        meeting_memory=memory,
        generator=generator,
        quality_generator=None,
        meeting_store=meeting_store,
        event_sink=sink,
        context_limits=ProviderContextLimits(8192),
        clock=FakeClock(start_monotonic_ns=1_100_000_000),
        auto_generation_handoff_seconds=0.05,
    )
    event = remote_final(
        utterance_id="remote:1:10",
        text="German deadline is Thursday",
    )
    await coordinator.on_transcript(event)
    await _wait_until(
        lambda: any(
            isinstance(item, CoordinatorStatus) and item.status == "complete"
            for item in sink.events
        )
    )
    assert sink.suggestions == []

    assert coordinator.force_generate(request_id="manual-request") == "manual-request"
    await generator.started.wait()
    await coordinator.on_transcript(event)
    assert meeting_store.ledger_generation == 1
    generator.release.set()
    await _wait_until(
        lambda: any(
            suggestion.type == "suggestion_final" and suggestion.request_id == "manual-request"
            for suggestion in sink.suggestions
        )
    )
    await asyncio.sleep(0.06)

    manual_finals = [
        suggestion
        for suggestion in sink.suggestions
        if suggestion.type == "suggestion_final" and suggestion.request_id == "manual-request"
    ]
    assert len(manual_finals) == 1
    assert [request.request_id for request in generator.requests] == ["manual-request"]
    assert memory.events == [event]
    assert meeting_store.ledger_generation == 2
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_nonconsecutive_exact_remote_final_replay_is_not_appended_twice() -> None:
    memory = InMemoryMeetingMemory()
    coordinator = RealtimeCoordinator(
        embedding_provider=FakeEmbeddingProvider(),
        retriever=RecordingRetriever(),
        meeting_memory=memory,
        generator=ImmediateGenerator(),
        quality_generator=None,
        meeting_store=None,
        event_sink=lambda _event: None,
        context_limits=ProviderContextLimits(8192),
    )
    first = remote_final(utterance_id="remote:1:10", revision=1, text="First")
    second = remote_final(utterance_id="remote:20:30", revision=1, text="Second")

    for event in (first, second, first):
        await coordinator.on_transcript(
            ProcessedTranscript(
                event=event,
                should_generate=False,
                context_eligible=True,
                echo=EchoClassification.INDEPENDENT,
            )
        )

    assert memory.events == [first, second]
    await coordinator.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("text", "Tampered content"),
        ("end_sequence", 421),
    ),
)
async def test_conflicting_remote_final_replay_is_rejected(
    field: str,
    value: object,
) -> None:
    memory = InMemoryMeetingMemory()
    coordinator = RealtimeCoordinator(
        embedding_provider=FakeEmbeddingProvider(),
        retriever=RecordingRetriever(),
        meeting_memory=memory,
        generator=ImmediateGenerator(),
        quality_generator=None,
        meeting_store=None,
        event_sink=lambda _event: None,
        context_limits=ProviderContextLimits(8192),
    )
    event = remote_final(text="Authoritative content")
    processed = ProcessedTranscript(
        event=event,
        should_generate=False,
        context_eligible=True,
        echo=EchoClassification.INDEPENDENT,
    )
    await coordinator.on_transcript(processed)

    with pytest.raises(ValueError, match="conflicting remote final replay"):
        await coordinator.on_transcript(
            replace(processed, event=event.model_copy(update={field: value}))
        )

    assert memory.events == [event]
    await coordinator.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("service_emitted_monotonic_ns", 51_000_000),
        ("request_id", "transport-replay"),
        ("text", " Cafe\u0301 "),
    ),
)
async def test_persistence_equivalent_remote_final_replay_is_idempotent(
    field: str,
    value: object,
) -> None:
    memory = InMemoryMeetingMemory()
    coordinator = RealtimeCoordinator(
        embedding_provider=FakeEmbeddingProvider(),
        retriever=RecordingRetriever(),
        meeting_memory=memory,
        generator=ImmediateGenerator(),
        quality_generator=None,
        meeting_store=None,
        event_sink=lambda _event: None,
        context_limits=ProviderContextLimits(8192),
    )
    event = remote_final(text="Café")
    processed = ProcessedTranscript(
        event=event,
        should_generate=False,
        context_eligible=True,
        echo=EchoClassification.INDEPENDENT,
    )
    await coordinator.on_transcript(processed)
    await coordinator.on_transcript(
        replace(processed, event=event.model_copy(update={field: value}))
    )

    assert memory.events == [event]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_partial_to_final_with_same_identity_is_legal() -> None:
    memory = InMemoryMeetingMemory()
    coordinator = RealtimeCoordinator(
        embedding_provider=FakeEmbeddingProvider(),
        retriever=RecordingRetriever(),
        meeting_memory=memory,
        generator=ImmediateGenerator(),
        quality_generator=None,
        meeting_store=None,
        event_sink=lambda _event: None,
        context_limits=ProviderContextLimits(8192),
    )
    await coordinator.on_transcript(remote_partial(text="Draft"))
    final = remote_final(text="Final")
    await coordinator.on_transcript(
        ProcessedTranscript(
            event=final,
            should_generate=False,
            context_eligible=True,
            echo=EchoClassification.INDEPENDENT,
        )
    )

    assert memory.events == [final]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_higher_remote_final_revision_is_legal() -> None:
    memory = InMemoryMeetingMemory()
    coordinator = RealtimeCoordinator(
        embedding_provider=FakeEmbeddingProvider(),
        retriever=RecordingRetriever(),
        meeting_memory=memory,
        generator=ImmediateGenerator(),
        quality_generator=None,
        meeting_store=None,
        event_sink=lambda _event: None,
        context_limits=ProviderContextLimits(8192),
    )
    first = remote_final(revision=1, text="First revision")
    second = remote_final(revision=2, text="Second revision")
    for event in (first, second):
        await coordinator.on_transcript(
            ProcessedTranscript(
                event=event,
                should_generate=False,
                context_eligible=True,
                echo=EchoClassification.INDEPENDENT,
            )
        )

    assert memory.events == [first, second]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_same_utterance_revision_in_different_session_is_legal() -> None:
    memory = InMemoryMeetingMemory()
    coordinator = RealtimeCoordinator(
        embedding_provider=FakeEmbeddingProvider(),
        retriever=RecordingRetriever(),
        meeting_memory=memory,
        generator=ImmediateGenerator(),
        quality_generator=None,
        meeting_store=None,
        event_sink=lambda _event: None,
        context_limits=ProviderContextLimits(8192),
    )
    first = remote_final(text="First session")
    second = first.model_copy(
        update={
            "session_id": UUID("22222222-2222-2222-2222-222222222222"),
            "text": "Second session",
        }
    )
    for event in (first, second):
        await coordinator.on_transcript(
            ProcessedTranscript(
                event=event,
                should_generate=False,
                context_eligible=True,
                echo=EchoClassification.INDEPENDENT,
            )
        )

    assert memory.events == [first, second]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_nonconsecutive_replay_keeps_force_generation_on_latest_remote_final() -> None:
    generator = ImmediateGenerator()
    coordinator, sink, _ = coordinator_with(generator)
    first = remote_final(utterance_id="remote:1:10", text="First")
    second = remote_final(utterance_id="remote:20:30", text="Second")
    for event in (first, second, first):
        await coordinator.on_transcript(
            ProcessedTranscript(
                event=event,
                should_generate=False,
                context_eligible=True,
                echo=EchoClassification.INDEPENDENT,
            )
        )

    assert coordinator.force_generate(request_id="manual-request") == "manual-request"
    await _wait_until(
        lambda: any(
            event.type == "suggestion_final" and event.request_id == "manual-request"
            for event in sink.suggestions
        )
    )

    assert len(generator.requests) == 1
    assert generator.requests[0].current_utterance == second
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_restored_exact_replay_does_not_cancel_explicit_force_generation() -> None:
    generator = GatedGenerator("Friday", source_ids=("S1",))
    coordinator, sink, _ = coordinator_with(generator, retriever=SourceRetriever())
    event = remote_final(text="When do we ship?")
    coordinator.restore_last_remote(event)
    assert coordinator.force_generate(request_id="manual-request") == "manual-request"
    await generator.started.wait()

    await coordinator.on_transcript(event)
    assert generator.cancelled is False
    generator.release.set()
    await _wait_until(
        lambda: any(
            suggestion.type == "suggestion_final" and suggestion.request_id == "manual-request"
            for suggestion in sink.suggestions
        )
    )

    assert generator.cancelled is False
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_remote_final_can_retry_after_transcript_persistence_rejection() -> None:
    class RejectOnceTranscriptMeetingStore(RecordingMeetingStore):
        def __init__(self) -> None:
            super().__init__()
            self.transcript_attempts = 0

        async def append_transcript(self, event: TranscriptEvent) -> bool:
            self.transcript_attempts += 1
            if self.transcript_attempts == 1:
                return False
            return await super().append_transcript(event)

    memory = InMemoryMeetingMemory()
    store = RejectOnceTranscriptMeetingStore()
    coordinator = RealtimeCoordinator(
        embedding_provider=FakeEmbeddingProvider(),
        retriever=RecordingRetriever(),
        meeting_memory=memory,
        generator=ImmediateGenerator(),
        quality_generator=None,
        meeting_store=store,
        event_sink=lambda _event: None,
        context_limits=ProviderContextLimits(8192),
    )
    event = remote_final(text="Retry durable persistence")
    processed = ProcessedTranscript(
        event=event,
        should_generate=False,
        context_eligible=True,
        echo=EchoClassification.INDEPENDENT,
    )

    await coordinator.on_transcript(processed)
    await coordinator.on_transcript(processed)
    await coordinator.on_transcript(processed)

    assert store.transcript_attempts == 2
    assert memory.events == [event]
    await coordinator.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("iteration", range(24))
async def test_auto_force_duplicate_terminalization_stress(iteration: int) -> None:
    generator = GatedGenerator("Friday", source_ids=("S1",))
    coordinator, sink, _ = coordinator_with(
        generator,
        retriever=SourceRetriever(),
        auto_generation_handoff_seconds=0.005,
    )
    event = remote_final(
        utterance_id="remote:1:10",
        text="German deadline is Thursday",
    )
    await coordinator.on_transcript(event)
    await _wait_until(
        lambda: any(
            isinstance(item, CoordinatorStatus) and item.status == "complete"
            for item in sink.events
        )
    )
    assert sink.suggestions == []

    assert coordinator.force_generate(request_id="manual-request") == "manual-request"
    for _ in range(iteration % 4):
        await asyncio.sleep(0)
    released_before_duplicate = iteration % 3 == 0
    if released_before_duplicate:
        generator.release.set()
    duplicate = asyncio.create_task(coordinator.on_transcript(event))
    for _ in range((iteration // 4) % 3):
        await asyncio.sleep(0)
    if not released_before_duplicate:
        generator.release.set()
    await duplicate
    await _wait_until(
        lambda: any(
            suggestion.type == "suggestion_final" and suggestion.request_id == "manual-request"
            for suggestion in sink.suggestions
        )
    )
    await asyncio.sleep(0.01)

    manual_finals = [
        suggestion
        for suggestion in sink.suggestions
        if suggestion.type == "suggestion_final" and suggestion.request_id == "manual-request"
    ]
    assert len(manual_finals) == 1
    assert [request.request_id for request in generator.requests] == ["manual-request"]
    assert not any(
        suggestion.type == "suggestion_final" and suggestion.request_id != "manual-request"
        for suggestion in sink.suggestions
    )
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_force_generate_retries_failed_final_context() -> None:
    embedding = FailOnceEmbedding()
    generator = ImmediateGenerator()
    coordinator, sink, _ = coordinator_with(
        generator,
        embedding=embedding,
        retriever=SourceRetriever(),
    )
    event = remote_final(utterance_id="remote:1:10", text="German deadline is Thursday")
    await coordinator.on_transcript(event)
    await _wait_until(lambda: bool(sink.suggestions))

    assert coordinator.force_generate(request_id="manual-request") == "manual-request"
    await _wait_until(
        lambda: any(suggestion.request_id == "manual-request" for suggestion in sink.suggestions)
    )

    assert embedding.queries == [event.text, event.text]
    manual = next(
        suggestion for suggestion in sink.suggestions if suggestion.request_id == "manual-request"
    )
    manual_request = next(
        request for request in generator.requests if request.request_id == "manual-request"
    )
    assert [source.source_id for source in manual_request.sources] == ["S1"]
    assert manual.generation_origin == "cloud_grounded"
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
    await _wait_until(lambda: len(embedding.queries) == 2)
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


@pytest.mark.asyncio
async def test_processing_state_does_not_publish_local_source_excerpt() -> None:
    generator = ControlledGenerator()
    coordinator, sink, _retriever = coordinator_with(
        generator,
        retriever=SourceRetriever(),
    )

    await coordinator.on_transcript(
        remote_final(utterance_id="remote:1:10", text="When do we ship?")
    )
    await generator.wait_until_streaming("remote:1:10")

    statuses = [event.status for event in sink.events if isinstance(event, CoordinatorStatus)]
    assert statuses[-2:] == ["started", "complete"]
    assert sink.suggestions == []
    assert "Quick knowledge draft" not in sink.visible_text
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_first_visible_suggestion_is_healthy_cloud_complete_sentence() -> None:
    coordinator, sink, _retriever = coordinator_with(
        ImmediateGenerator(
            "Ship Friday [S1].",
            source_ids=("S1",),
        ),
        retriever=SourceRetriever(),
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))

    assert [item.type for item in sink.suggestions] == [
        "suggestion_delta",
        "suggestion_final",
    ]
    first = sink.suggestions[0]
    assert first.type == "suggestion_delta"
    assert first.text == "Ship Friday [S1]."
    assert first.generation_origin == "cloud_grounded"
    assert first.llm_attempted is True
    assert first.llm_succeeded is True
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_healthy_cloud_delta_is_visible_before_gated_final() -> None:
    generator = GatedDeltaGenerator("Ship Friday [S1].")
    coordinator, sink, _retriever = coordinator_with(
        generator,
        retriever=SourceRetriever(),
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await generator.started.wait()
    await _wait_until(lambda: bool(sink.suggestions))

    assert [item.type for item in sink.suggestions] == ["suggestion_delta"]
    assert sink.suggestions[0].generation_origin == "cloud_grounded"
    assert sink.suggestions[0].llm_succeeded is True

    generator.release.set()
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))
    assert [item.type for item in sink.suggestions] == [
        "suggestion_delta",
        "suggestion_final",
    ]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_readable_streaming_prefix_is_visible_without_terminal_punctuation() -> None:
    generator = GatedDeltaGenerator(
        "Ship Friday after the final review…",
        delta_status="streaming_prefix",
    )
    coordinator, sink, _retriever = coordinator_with(
        generator,
        retriever=SourceRetriever(),
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await generator.started.wait()
    await _wait_until(lambda: bool(sink.suggestions))

    assert [item.type for item in sink.suggestions] == ["suggestion_delta"]
    assert sink.suggestions[0].text == "Ship Friday after the final review…"
    assert sink.suggestions[0].knowledge_source_ids == ()
    assert sink.suggestions[0].generation_origin == "cloud_streaming"
    assert sink.suggestions[0].llm_attempted is True
    assert sink.suggestions[0].llm_succeeded is False

    generator.release.set()
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))
    assert [item.type for item in sink.suggestions] == [
        "suggestion_delta",
        "suggestion_final",
    ]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_streaming_prefix_is_replaced_by_the_first_complete_cloud_delta() -> None:
    generator = PrefixThenCompleteGenerator()
    coordinator, sink, _retriever = coordinator_with(
        generator,
        retriever=SourceRetriever(),
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await generator.started.wait()
    await _wait_until(lambda: len(sink.suggestions) == 1)
    assert sink.suggestions[0].generation_origin == "cloud_streaming"

    generator.release_complete.set()
    await generator.complete_emitted.wait()
    await _wait_until(lambda: len(sink.suggestions) == 2)
    assert [item.generation_origin for item in sink.suggestions] == [
        "cloud_streaming",
        "cloud_grounded",
    ]
    assert sink.suggestions[-1].text == "Ship Friday after review [S1]."

    generator.release_final.set()
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))
    assert [item.type for item in sink.suggestions] == [
        "suggestion_delta",
        "suggestion_delta",
        "suggestion_final",
    ]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_interrupted_final_preserves_the_already_visible_streaming_prefix() -> None:
    coordinator, sink, _retriever = coordinator_with(
        PrefixThenInterruptedGenerator(),
        retriever=SourceRetriever(),
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))

    assert [item.type for item in sink.suggestions] == [
        "suggestion_delta",
        "suggestion_final",
    ]
    prefix, final = sink.suggestions
    assert final.text == prefix.text == "The release date should be Friday…"
    assert final.generation_origin == "local_grounding_fallback"
    assert final.degraded is True
    assert final.llm_attempted is True
    assert final.llm_succeeded is False
    assert final.knowledge_source_ids == ()
    assert final.meeting_refs == ()
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_interrupted_final_cannot_replace_a_visible_prefix_with_different_text() -> None:
    coordinator, sink, _retriever = coordinator_with(
        PrefixThenInterruptedGenerator(final_text="The release date should be Thursday…"),
        retriever=SourceRetriever(),
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))

    prefix, final = sink.suggestions
    assert prefix.text == "The release date should be Friday…"
    assert final.text != "The release date should be Thursday…"
    assert final.text != prefix.text
    assert final.generation_origin == "local_grounding_fallback"
    await coordinator.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unsafe_prefix",
    (
        "The official Sharpe threshold is 1",
        "# The approved release plan",
    ),
    ids=["numeric_tail", "markdown"],
)
async def test_unsafe_streaming_prefix_is_hidden_until_complete_final(
    unsafe_prefix: str,
) -> None:
    generator = GatedDeltaGenerator(
        unsafe_prefix,
        delta_status="streaming_prefix",
    )
    coordinator, sink, _retriever = coordinator_with(
        generator,
        retriever=SourceRetriever(),
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await generator.started.wait()
    await asyncio.sleep(0)
    assert sink.suggestions == []

    generator.release.set()
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))
    assert [item.type for item in sink.suggestions] == ["suggestion_final"]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_coordinator_truncates_bare_citation_from_streaming_prefix() -> None:
    generator = GatedDeltaGenerator(
        "Use the source backed threshold S1",
        delta_status="streaming_prefix",
    )
    coordinator, sink, _retriever = coordinator_with(
        generator,
        retriever=SourceRetriever(),
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await generator.started.wait()
    await _wait_until(lambda: bool(sink.suggestions))

    assert sink.suggestions[0].text == "Use the source backed threshold…"
    assert sink.suggestions[0].knowledge_source_ids == ()
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_long_cloud_sentence_is_not_replaced_with_local_excerpt() -> None:
    sentence = " ".join([*(f"detail{index}" for index in range(65)), "tail-marker", "[S1]."])
    coordinator, sink, _retriever = coordinator_with(
        AnswerGenerator(OneChunkLLM(sentence)),
        retriever=SourceRetriever(),
    )

    await coordinator.on_transcript(remote_final(text="Give me the full detail."))
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))

    assert [item.type for item in sink.suggestions] == [
        "suggestion_delta",
        "suggestion_final",
    ]
    assert all(item.text == sentence for item in sink.suggestions)
    assert all(item.generation_origin == "cloud_grounded" for item in sink.suggestions)
    assert sink.suggestions[-1].text.endswith("tail-marker [S1].")
    await coordinator.aclose()


@pytest.mark.parametrize(
    ("delta_text", "delta_degraded"),
    [("[Sfoo].", False), ("Ship Friday [S1].", True)],
    ids=["citation-only-after-sanitize", "degraded"],
)
@pytest.mark.asyncio
async def test_unhealthy_cloud_delta_stays_hidden_until_final(
    delta_text: str,
    delta_degraded: bool,
) -> None:
    generator = GatedDeltaGenerator(delta_text, delta_degraded=delta_degraded)
    coordinator, sink, _retriever = coordinator_with(
        generator,
        retriever=SourceRetriever(),
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await generator.started.wait()
    await asyncio.sleep(0)

    assert sink.suggestions == []

    generator.release.set()
    await _wait_until(lambda: bool(sink.suggestions))
    assert [item.type for item in sink.suggestions] == ["suggestion_final"]
    assert sink.suggestions[0].text == "Ship Friday [S1]."
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_generation_hard_deadline_promotes_current_local_draft_to_final() -> None:
    coordinator, sink, _ = coordinator_with(
        BlockingGenerator(),
        retriever=SourceRetriever(),
        generation_hard_deadline_seconds=0.01,
    )
    await coordinator.on_transcript(
        remote_final(utterance_id="remote:1:10", text="When do we ship?")
    )
    await asyncio.sleep(0.02)
    await _wait_until(
        lambda: any(suggestion.type == "suggestion_final" for suggestion in sink.suggestions)
    )

    final = next(
        suggestion for suggestion in sink.suggestions if suggestion.type == "suggestion_final"
    )
    assert final.generation_origin == "local_grounding_fallback"
    assert final.evidence_status is EvidenceStatus.GROUNDED
    assert final.llm_attempted is True
    assert final.llm_succeeded is False
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_generation_hard_deadline_keeps_the_latest_complete_cloud_answer() -> None:
    generator = GatedDeltaGenerator("Ship Friday after review [S1].")
    coordinator, sink, _ = coordinator_with(
        generator,
        retriever=SourceRetriever(),
        generation_hard_deadline_seconds=0.01,
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await generator.started.wait()
    await asyncio.sleep(0.02)
    await _wait_until(
        lambda: any(suggestion.type == "suggestion_final" for suggestion in sink.suggestions)
    )

    assert [suggestion.text for suggestion in sink.suggestions] == [
        "Ship Friday after review [S1].",
        "Ship Friday after review [S1].",
    ]
    final = sink.suggestions[-1]
    assert final.type == "suggestion_final"
    assert final.generation_origin == "cloud_grounded"
    assert final.llm_succeeded is True
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_generation_hard_deadline_keeps_the_latest_cloud_prefix() -> None:
    generator = GatedDeltaGenerator(
        "Ship Friday after final review…",
        delta_status="streaming_prefix",
    )
    coordinator, sink, _ = coordinator_with(
        generator,
        retriever=SourceRetriever(),
        generation_hard_deadline_seconds=0.01,
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await generator.started.wait()
    await asyncio.sleep(0.02)
    await _wait_until(
        lambda: any(suggestion.type == "suggestion_final" for suggestion in sink.suggestions)
    )

    assert [suggestion.text for suggestion in sink.suggestions] == [
        "Ship Friday after final review…",
        "Ship Friday after final review…",
    ]
    final = sink.suggestions[-1]
    assert final.type == "suggestion_final"
    assert final.generation_origin == "local_grounding_fallback"
    assert final.knowledge_source_ids == ()
    assert final.llm_attempted is True
    assert final.llm_succeeded is False
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_generation_watchdog_does_not_wait_for_cancellation_resistant_stream() -> None:
    generator = CancellationResistantGenerator()
    coordinator, sink, _ = coordinator_with(
        generator,
        retriever=SourceRetriever(),
        generation_hard_deadline_seconds=0.01,
    )
    await coordinator.on_transcript(
        remote_final(utterance_id="remote:1:10", text="When do we ship?")
    )
    await generator.started.wait()
    await asyncio.sleep(0.02)

    finals = [
        suggestion for suggestion in sink.suggestions if suggestion.type == "suggestion_final"
    ]
    assert len(finals) == 1
    assert finals[0].generation_origin == "local_grounding_fallback"

    generator.release.set()
    await asyncio.wait_for(generator.finished.wait(), timeout=0.1)
    await asyncio.sleep(0)
    assert (
        len(
            [suggestion for suggestion in sink.suggestions if suggestion.type == "suggestion_final"]
        )
        == 1
    )
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_provider_cancellation_promotes_current_local_draft_to_final() -> None:
    coordinator, sink, _ = coordinator_with(
        SelfCancellingGenerator(),
        retriever=SourceRetriever(),
    )
    await coordinator.on_transcript(
        remote_final(utterance_id="remote:1:10", text="When do we ship?")
    )
    await _wait_until(
        lambda: any(suggestion.type == "suggestion_final" for suggestion in sink.suggestions)
    )

    final = next(
        suggestion for suggestion in sink.suggestions if suggestion.type == "suggestion_final"
    )
    assert final.generation_origin == "local_grounding_fallback"
    assert final.llm_attempted is True
    assert final.llm_succeeded is False
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_processing_without_external_evidence_publishes_no_suggestion() -> None:
    generator = ControlledGenerator()
    coordinator, sink, _retriever = coordinator_with(generator)

    await coordinator.on_transcript(
        remote_final(utterance_id="remote:1:10", text="Unknown external fact?")
    )
    await generator.wait_until_streaming("remote:1:10")

    statuses = [event.status for event in sink.events if isinstance(event, CoordinatorStatus)]
    assert statuses[-2:] == ["started", "complete"]
    assert sink.suggestions == []
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_processing_with_unavailable_retrieval_publishes_no_suggestion() -> None:
    generator = ControlledGenerator()
    coordinator, sink, _retriever = coordinator_with(
        generator,
        retriever=UnavailableRetriever(),
    )

    await coordinator.on_transcript(
        remote_final(utterance_id="remote:1:10", text="Unknown external fact?")
    )
    await generator.wait_until_streaming("remote:1:10")

    statuses = [event.status for event in sink.events if isinstance(event, CoordinatorStatus)]
    assert "unavailable" in statuses
    assert sink.suggestions == []
    await coordinator.aclose()


@pytest.mark.parametrize(
    ("language", "question", "content", "title", "expected"),
    [
        (
            "en",
            "When do we ship?",
            "Ship Friday",
            "Release",
            "Quick knowledge draft: Ship Friday.",
        ),
        (
            "zh",
            "什么时候发布？",
            "周五发布",
            "发布",
            "知识库速答：周五发布。",
        ),
        (
            "en",
            "When do we ship?",
            "",
            "",
            "Quick knowledge draft: Relevant evidence found.",
        ),
        (
            "zh",
            "什么时候发布？",
            "",
            "",
            "知识库速答：已找到相关证据。",
        ),
    ],
)
@pytest.mark.asyncio
async def test_generation_failure_fallback_uses_language_appropriate_complete_sentence(
    language: str,
    question: str,
    content: str,
    title: str,
    expected: str,
) -> None:
    coordinator, sink, _retriever = coordinator_with(
        BlockingGenerator(),
        retriever=FixedSourceRetriever(content=content, title=title),
        generation_hard_deadline_seconds=0.01,
    )
    coordinator.set_language(language)

    await coordinator.on_transcript(remote_final(utterance_id="remote:1:10", text=question))
    await asyncio.sleep(0.02)
    await _wait_until(lambda: bool(sink.suggestions))

    assert len(sink.suggestions) == 1
    fallback = sink.suggestions[0]
    assert fallback.type == "suggestion_final"
    assert fallback.text == expected
    assert fallback.text[-1] in ".?!。！？"
    assert fallback.generation_origin == "local_grounding_fallback"
    assert fallback.llm_succeeded is False
    await coordinator.aclose()


@pytest.mark.parametrize(
    ("source_ids", "degraded"),
    [
        ((), False),
        (("S2",), False),
        (("S1",), True),
    ],
    ids=["missing-citation", "foreign-citation", "degraded"],
)
@pytest.mark.asyncio
async def test_unsafe_initial_final_is_replaced_with_local_grounded_final(
    source_ids: tuple[str, ...],
    degraded: bool,
) -> None:
    generator = ImmediateGenerator(
        "REMOTE_UNAUDITED_CONTENT",
        source_ids=source_ids,
        final_only=True,
        degraded=degraded,
    )
    coordinator, sink, _retriever = coordinator_with(
        generator,
        retriever=FixedSourceRetriever(content="Ship Friday", title="Release"),
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))

    final = next(item for item in sink.suggestions if item.type == "suggestion_final")
    assert final.text == "Quick knowledge draft: Ship Friday."
    assert final.knowledge_source_ids == ("S1",)
    assert final.evidence_status is EvidenceStatus.GROUNDED
    assert final.degraded is False
    assert final.generation_pass == "initial"
    assert final.generation_origin == "local_grounding_fallback"
    assert final.llm_attempted is True
    assert final.llm_succeeded is True
    assert "REMOTE_UNAUDITED_CONTENT" not in sink.visible_text
    await coordinator.aclose()


@pytest.mark.parametrize(
    ("retriever", "expected_text", "expected_degraded", "expected_origin"),
    [
        (
            RecordingRetriever(),
            "No matching knowledge evidence yet; verify the question scope.",
            False,
            "local_grounding_fallback",
        ),
        (
            UnavailableRetriever(),
            "Knowledge retrieval is temporarily unavailable; this is only a provisional prompt.",
            True,
            "local_retrieval_fallback",
        ),
    ],
    ids=["healthy-no-evidence", "retrieval-unavailable"],
)
@pytest.mark.asyncio
async def test_degraded_initial_final_uses_safe_no_evidence_fallback(
    retriever: RecordingRetriever,
    expected_text: str,
    expected_degraded: bool,
    expected_origin: str,
) -> None:
    coordinator, sink, _retriever = coordinator_with(
        ImmediateGenerator("REMOTE_UNAUDITED_CONTENT", final_only=True, degraded=True),
        retriever=retriever,
    )

    await coordinator.on_transcript(remote_final(text="Unknown external fact?"))
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))

    final = next(item for item in sink.suggestions if item.type == "suggestion_final")
    assert final.text == expected_text
    assert final.knowledge_source_ids == ()
    assert final.evidence_status is EvidenceStatus.NO_KNOWLEDGE_EVIDENCE
    assert final.degraded is expected_degraded
    assert final.generation_origin == expected_origin
    assert final.llm_attempted is True
    assert final.llm_succeeded is True
    assert "REMOTE_UNAUDITED_CONTENT" not in sink.visible_text
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_input_fallback_origin_survives_final_normalization_without_llm_claim() -> None:
    coordinator, sink, _retriever = coordinator_with(
        ImmediateGenerator(
            "INPUT_TOO_LONG_FALLBACK",
            final_only=True,
            degraded=True,
            generation_origin="local_input_fallback",
            llm_attempted=False,
            llm_succeeded=False,
        ),
        retriever=FixedSourceRetriever(content="Ship Friday", title="Release"),
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))

    final = next(item for item in sink.suggestions if item.type == "suggestion_final")
    assert final.generation_origin == "local_input_fallback"
    assert final.llm_attempted is False
    assert final.llm_succeeded is False
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_healthy_no_source_final_exposes_complete_cloud_general_knowledge() -> None:
    coordinator, sink, _retriever = coordinator_with(
        ImmediateGenerator("REMOTE_GENERAL_KNOWLEDGE.", final_only=True),
        retriever=RecordingRetriever(),
    )

    await coordinator.on_transcript(remote_final(text="Unknown external fact?"))
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))

    final = next(item for item in sink.suggestions if item.type == "suggestion_final")
    assert final.text == "REMOTE_GENERAL_KNOWLEDGE."
    assert final.knowledge_source_ids == ()
    assert final.evidence_status is EvidenceStatus.NO_KNOWLEDGE_EVIDENCE
    assert final.degraded is False
    assert final.llm_succeeded is True
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_cloud_general_knowledge_without_sources_is_published_without_citation() -> None:
    coordinator, sink, _retriever = coordinator_with(
        ImmediateGenerator(
            "Paris is the capital of France.",
            final_only=True,
        ),
        retriever=RecordingRetriever(),
    )

    await coordinator.on_transcript(remote_final(text="What is the capital of France?"))
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))

    final = next(item for item in sink.suggestions if item.type == "suggestion_final")
    assert final.text == "Paris is the capital of France."
    assert final.knowledge_source_ids == ()
    assert final.evidence_status is EvidenceStatus.NO_KNOWLEDGE_EVIDENCE
    assert final.degraded is False
    assert final.generation_origin == "cloud_grounded"
    assert final.llm_succeeded is True
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_cloud_paraphrase_with_valid_source_is_published() -> None:
    coordinator, sink, _retriever = coordinator_with(
        ImmediateGenerator(
            "The release should go out Friday [S1].",
            source_ids=("S1",),
            final_only=True,
        ),
        retriever=FixedSourceRetriever(
            content="Ship Friday because that is the approved launch window.",
            title="Release",
        ),
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))

    final = next(item for item in sink.suggestions if item.type == "suggestion_final")
    assert final.text == "The release should go out Friday [S1]."
    assert final.knowledge_source_ids == ("S1",)
    assert final.evidence_status is EvidenceStatus.GROUNDED
    assert final.degraded is False
    assert final.generation_origin == "cloud_grounded"
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_unknown_citation_is_removed_without_discarding_cloud_answer() -> None:
    coordinator, sink, _retriever = coordinator_with(
        ImmediateGenerator(
            "Paris is the capital of France [Sfoo] [S9].",
            source_ids=("S2",),
            final_only=True,
        ),
        retriever=RecordingRetriever(),
    )

    await coordinator.on_transcript(remote_final(text="What is the capital of France?"))
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))

    final = next(item for item in sink.suggestions if item.type == "suggestion_final")
    assert final.text == "Paris is the capital of France."
    assert final.knowledge_source_ids == ()
    assert final.evidence_status is EvidenceStatus.NO_KNOWLEDGE_EVIDENCE
    assert "[S9]" not in sink.visible_text
    assert "[Sfoo]" not in sink.visible_text
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_cross_language_paraphrase_with_allowed_citation_is_published() -> None:
    coordinator, sink, _retriever = coordinator_with(
        ImmediateGenerator(
            "Paris is the capital of France [S1].",
            source_ids=("S1",),
            final_only=True,
        ),
        retriever=FixedSourceRetriever(content="法国的首都是巴黎。", title="法国"),
    )

    await coordinator.on_transcript(remote_final(text="What is France's capital?"))
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))

    final = next(item for item in sink.suggestions if item.type == "suggestion_final")
    assert final.text == "Paris is the capital of France [S1]."
    assert final.knowledge_source_ids == ("S1",)
    assert final.generation_origin == "cloud_grounded"
    await coordinator.aclose()


@pytest.mark.parametrize(
    ("source_content", "cloud_answer"),
    [
        (
            "The approved plan is to ship Friday.",
            "Ship Friday [S1].",
        ),
        (
            "Friday is the current ship date.",
            "Ship Friday [S1].",
        ),
    ],
    ids=["summary", "rewording"],
)
@pytest.mark.asyncio
async def test_cloud_final_accepts_supported_nonverbatim_wording(
    source_content: str,
    cloud_answer: str,
) -> None:
    coordinator, sink, _retriever = coordinator_with(
        ImmediateGenerator(cloud_answer, source_ids=("S1",), final_only=True),
        retriever=FixedSourceRetriever(content=source_content, title="Release"),
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))

    final = next(item for item in sink.suggestions if item.type == "suggestion_final")
    assert final.text == cloud_answer
    assert final.knowledge_source_ids == ("S1",)
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_unknown_meeting_reference_is_removed_without_discarding_answer() -> None:
    coordinator, sink, _retriever = coordinator_with(
        ImmediateGenerator(
            "Ship Friday [S1]. [M1]",
            source_ids=("S1",),
            meeting_ref_ids=("M1",),
            final_only=True,
        ),
        retriever=FixedSourceRetriever(content="Ship Friday", title="Release"),
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))

    final = next(item for item in sink.suggestions if item.type == "suggestion_final")
    assert final.text == "Ship Friday [S1]."
    assert final.knowledge_source_ids == ("S1",)
    assert final.meeting_refs == ()
    assert "[M1]" not in sink.visible_text
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_strict_extractive_cloud_sentence_with_matching_citation_is_published() -> None:
    coordinator, sink, _retriever = coordinator_with(
        ImmediateGenerator(
            "Ship Friday [S1].",
            source_ids=("S1",),
            final_only=True,
        ),
        retriever=FixedSourceRetriever(
            content="Do not ship Thursday. Ship Friday.",
            title="Release",
        ),
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))

    final = next(item for item in sink.suggestions if item.type == "suggestion_final")
    assert final.text == "Ship Friday [S1]."
    assert final.knowledge_source_ids == ("S1",)
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_rejected_initial_final_is_not_selected_persisted_or_quality_refined() -> None:
    store = RecordingMeetingStore()
    metrics = RecordingMetricSink()
    sink = RejectingFinalSink()
    quality = ImmediateGenerator("Ship Friday [S1].", source_ids=("S1",), final_only=True)
    coordinator, _sink, _retriever = coordinator_with(
        ImmediateGenerator("Ship Friday [S1].", source_ids=("S1",), final_only=True),
        retriever=FixedSourceRetriever(content="Ship Friday.", title="Release"),
        quality_generator=quality,
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(),
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=metrics,
        meeting_store=store,
        event_sink=sink,
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await sink.final_rejected.wait()
    await coordinator.aclose()

    assert store.suggestions == []
    assert quality.requests == []
    assert metrics.records == []
    assert all(item.type != "suggestion_final" for item in sink.suggestions)


@pytest.mark.asyncio
async def test_adaptive_quality_can_apply_supported_paraphrase() -> None:
    metrics = RecordingMetricSink()
    coordinator, sink, _retriever = coordinator_with(
        ImmediateGenerator("Ship Friday [S1].", source_ids=("S1",), final_only=True),
        retriever=FixedSourceRetriever(content="Ship Friday", title="Release"),
        quality_generator=ImmediateGenerator(
            "Friday is the approved ship date [S1].",
            source_ids=("S1",),
            final_only=True,
        ),
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(),
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=metrics,
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await _wait_until(lambda: _has_quality_metric(metrics))

    assert "Friday is the approved ship date [S1]." in sink.visible_text
    assert [record.status for record in _quality_metrics(metrics)] == ["applied"]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_incomplete_cloud_delta_is_not_published_before_cloud_final() -> None:
    generator = GatedGenerator("Ship Friday [S1].", source_ids=("S1",))
    coordinator, sink, _retriever = coordinator_with(
        generator,
        retriever=SourceRetriever(),
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await generator.started.wait()
    assert sink.suggestions == []

    generator.release.set()
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))

    assert [item.type for item in sink.suggestions] == ["suggestion_final"]
    assert sink.suggestions[0].text == "Ship Friday [S1]."
    assert sink.suggestions[0].generation_origin == "cloud_grounded"
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_adaptive_quality_normalizes_matching_complete_answers_before_comparison() -> None:
    comparator = FixedSemanticComparator(0.1)
    metrics = RecordingMetricSink()
    coordinator, sink, _retriever = coordinator_with(
        ImmediateGenerator("Ship Friday [S1].", source_ids=("S1",), final_only=True),
        retriever=FixedSourceRetriever(content="Ship Friday", title="Release"),
        quality_generator=ImmediateGenerator(
            "SHIP FRIDAY [S1].",
            source_ids=("S1",),
            final_only=True,
        ),
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(),
        semantic_comparator=comparator,
        metrics=metrics,
    )

    await coordinator.on_transcript(remote_final(text="When do we ship?"))
    await _wait_until(lambda: _has_quality_metric(metrics))

    finals = [item for item in sink.suggestions if item.type == "suggestion_final"]
    assert [item.text for item in finals] == ["Ship Friday [S1]."]
    assert finals[0].knowledge_source_ids == ("S1",)
    assert comparator.calls == [
        ("ship friday [s1].", "ship friday [s1].")
    ]
    assert [record.status for record in _quality_metrics(metrics)] == ["no_material_change"]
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
    quality = ImmediateGenerator("secret quality answer.")
    coordinator, sink, _retriever = coordinator_with(
        ImmediateGenerator("fast answer."),
        quality_generator=quality,
        adaptive_quality_enabled=True,
        load_probe=load,
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=metrics,
    )

    await coordinator.on_transcript(remote_final(text="SECRET-fast-trigger"))
    await load.started.wait()
    await coordinator.on_transcript(new_speech)
    await _wait_until(lambda: _has_quality_metric(metrics))

    assert quality.requests == []
    assert [record.status for record in _quality_metrics(metrics)] == ["skipped_new_speech"]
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
    quality = GatedGenerator("quality final must stay hidden.")
    metrics = RecordingMetricSink()
    coordinator, sink, _retriever = coordinator_with(
        ImmediateGenerator("fast stays visible."),
        quality_generator=quality,
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(),
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=metrics,
    )

    await coordinator.on_transcript(remote_final(text="Original question"))
    await quality.started.wait()
    await coordinator.on_transcript(new_speech)
    await _wait_until(lambda: quality.cancelled and _has_quality_metric(metrics))

    assert "quality" not in sink.visible_text
    assert [record.status for record in _quality_metrics(metrics)] == ["skipped_new_speech"]
    await coordinator.aclose()


@pytest.mark.parametrize(
    "backlog",
    [
        LoadSnapshot(ingress_pending=1, asr_pending=0),
        LoadSnapshot(ingress_pending=0, asr_pending=1),
    ],
    ids=["remote-ingress", "microphone-asr"],
)
@pytest.mark.asyncio
async def test_quality_rechecks_fresh_load_before_each_delta(backlog: LoadSnapshot) -> None:
    load = SequenceLoadProbe(
        [
            LoadSnapshot(ingress_pending=0, asr_pending=0),
            backlog,
        ]
    )
    metrics = RecordingMetricSink()
    coordinator, sink, _retriever = coordinator_with(
        ImmediateGenerator("fast remains selected."),
        quality_generator=ImmediateGenerator("quality must stay hidden."),
        adaptive_quality_enabled=True,
        load_probe=load,
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=metrics,
    )

    await coordinator.on_transcript(remote_final(text="Backlog appears after admission"))
    await _wait_until(lambda: _has_quality_metric(metrics))

    assert load.calls == 2
    assert [record.status for record in _quality_metrics(metrics)] == ["skipped_load"]
    assert "quality must stay hidden" not in sink.visible_text
    await coordinator.aclose()


@pytest.mark.parametrize(
    "backlog",
    [
        LoadSnapshot(ingress_pending=1, asr_pending=0),
        LoadSnapshot(ingress_pending=0, asr_pending=1),
    ],
    ids=["remote-ingress", "microphone-asr"],
)
@pytest.mark.asyncio
async def test_quality_rechecks_fresh_load_immediately_before_publish(
    backlog: LoadSnapshot,
) -> None:
    load = SequenceLoadProbe(
        [
            LoadSnapshot(ingress_pending=0, asr_pending=0),
            LoadSnapshot(ingress_pending=0, asr_pending=0),
            backlog,
        ]
    )
    metrics = RecordingMetricSink()
    coordinator, sink, _retriever = coordinator_with(
        ImmediateGenerator("fast remains selected."),
        quality_generator=ImmediateGenerator("quality must stay hidden.", final_only=True),
        adaptive_quality_enabled=True,
        load_probe=load,
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=metrics,
    )

    await coordinator.on_transcript(remote_final(text="Backlog appears before publish"))
    await _wait_until(lambda: _has_quality_metric(metrics))

    assert load.calls == 3
    assert [record.status for record in _quality_metrics(metrics)] == ["skipped_load"]
    assert "quality must stay hidden" not in sink.visible_text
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
    retriever = SourceRetriever()
    quality = ImmediateGenerator("quality should not run.")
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
    await _wait_until(lambda: _has_quality_metric(metrics))

    assert quality.requests == []
    assert embedding.queries == ["single prepared context"]
    assert retriever.queries == ["single prepared context"]
    assert [record.status for record in _quality_metrics(metrics)] == ["skipped_load"]
    await coordinator.aclose()


@pytest.mark.parametrize(
    ("clock_ns", "service_emitted_ns", "capture_end_ns"),
    [
        (3_000_000_001, 1_000_000_000, 500_000_000),
        (900_000_000, 1_000_000_000, 9_000_000_000),
    ],
    ids=["over-budget", "timestamp-unknown"],
)
@pytest.mark.asyncio
async def test_quality_uses_service_clock_to_reject_unhealthy_or_unknown_latency(
    clock_ns: int,
    service_emitted_ns: int,
    capture_end_ns: int,
) -> None:
    quality = ImmediateGenerator("quality should not run.")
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
            service_emitted_monotonic_ns=service_emitted_ns,
            capture_end_monotonic_ns=capture_end_ns,
        )
    )
    await _wait_until(lambda: _has_quality_metric(metrics))

    assert quality.requests == []
    assert [record.status for record in _quality_metrics(metrics)] == ["skipped_load"]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_quality_never_precedes_first_complete_cloud_final() -> None:
    fast = GatedGenerator("Ship Friday [S1].", source_ids=("S1",))
    quality = GatedGenerator("Ship Friday [S1].", source_ids=("S1",))
    coordinator, sink, _retriever = coordinator_with(
        fast,
        retriever=SourceRetriever(),
        quality_generator=quality,
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(),
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=RecordingMetricSink(),
    )

    await coordinator.on_transcript(remote_final(text="Show the first sentence now"))
    await fast.started.wait()

    assert not quality.started.is_set()
    assert sink.suggestions == []
    fast.release.set()
    await quality.started.wait()
    assert [item.type for item in sink.suggestions] == ["suggestion_final"]
    assert sink.suggestions[0].generation_origin == "cloud_grounded"
    assert "Ship Friday [S1]." in sink.visible_text
    assert "Ship Friday [S1]. draft" not in sink.visible_text
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_quality_fallback_never_replaces_healthy_initial_answer() -> None:
    metrics = RecordingMetricSink()
    initial = ImmediateGenerator("Use TCP for reliable ordered delivery.")
    quality_fallback = ImmediateGenerator(
        "No matching knowledge evidence yet; verify the question scope.",
        final_only=True,
        degraded=False,
        generation_origin="local_grounding_fallback",
        llm_attempted=True,
        llm_succeeded=False,
    )
    coordinator, sink, _retriever = coordinator_with(
        initial,
        quality_generator=quality_fallback,
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(),
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=metrics,
    )

    await coordinator.on_transcript(remote_final(text="TCP or UDP?"))
    await _wait_until(lambda: _has_quality_metric(metrics))

    assert sink.suggestions[-1].text == "Use TCP for reliable ordered delivery."
    assert all("No matching knowledge evidence" not in item.text for item in sink.suggestions)
    assert quality_fallback.requests
    assert [record.status for record in _quality_metrics(metrics)] == [
        "no_material_change"
    ]
    await coordinator.aclose()


@pytest.mark.parametrize(
    "capture_end_ns",
    (100_000_000, 9_000_000_000),
    ids=["capture_before_service", "capture_after_service"],
)
@pytest.mark.asyncio
async def test_quality_admission_uses_only_matching_service_clock(
    capture_end_ns: int,
) -> None:
    clock = FakeClock(start_monotonic_ns=2_500_000_000)
    quality = ImmediateGenerator("A materially different quality answer.")
    metrics = RecordingMetricSink()
    coordinator, _sink, _retriever = coordinator_with(
        ImmediateGenerator("Fast complete answer."),
        clock=clock,
        quality_generator=quality,
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(),
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=metrics,
    )

    await coordinator.on_transcript(
        remote_final(
            text="Use service latency",
            service_emitted_monotonic_ns=2_000_000_000,
            capture_end_monotonic_ns=capture_end_ns,
        )
    )
    await _wait_until(lambda: _has_quality_metric(metrics))

    assert len(quality.requests) == 1
    await coordinator.aclose()


@pytest.mark.parametrize(
    "capture_end_ns",
    (3_000_000_000, 9_000_000_000),
    ids=["capture_before_complete", "capture_after_complete"],
)
@pytest.mark.asyncio
async def test_quality_admission_ignores_fast_prefix_when_service_complete_is_slow(
    capture_end_ns: int,
) -> None:
    clock = FakeClock(start_monotonic_ns=1_100_000_000)
    fast = PrefixThenCompleteGenerator()
    quality = ImmediateGenerator("A materially different quality answer.")
    metrics = RecordingMetricSink()
    coordinator, sink, _retriever = coordinator_with(
        fast,
        clock=clock,
        retriever=SourceRetriever(),
        quality_generator=quality,
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(),
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=metrics,
    )

    await coordinator.on_transcript(
        remote_final(
            text="When do we ship?",
            service_emitted_monotonic_ns=1_000_000_000,
            capture_end_monotonic_ns=capture_end_ns,
        )
    )
    await fast.started.wait()
    await _wait_until(lambda: bool(sink.suggestions))
    clock.advance_ms(2_500)
    fast.release_complete.set()
    await fast.complete_emitted.wait()
    fast.release_final.set()
    await _wait_until(
        lambda: any(record.stage == "quality_pass" for record in metrics.records)
    )

    assert quality.requests == []
    quality_records = [record for record in metrics.records if record.stage == "quality_pass"]
    assert [record.status for record in quality_records] == ["skipped_load"]
    await coordinator.aclose()


@pytest.mark.parametrize(
    "capture_end_ns",
    (500_000_000, 9_000_000_000),
    ids=["capture_before_service", "capture_after_service"],
)
@pytest.mark.asyncio
async def test_service_first_visible_streaming_metric_ignores_capture_clock(
    capture_end_ns: int,
) -> None:
    clock = FakeClock(start_monotonic_ns=1_200_000_000)
    generator = PrefixThenCompleteGenerator()
    metrics = RecordingMetricSink()
    coordinator, sink, _retriever = coordinator_with(
        generator,
        clock=clock,
        retriever=SourceRetriever(),
        metrics=metrics,
    )

    await coordinator.on_transcript(
        remote_final(
            text="When do we ship?",
            service_emitted_monotonic_ns=1_000_000_000,
            capture_end_monotonic_ns=capture_end_ns,
        )
    )
    await generator.started.wait()
    await _wait_until(lambda: bool(sink.suggestions))

    records = [
        record for record in metrics.records if record.stage == "service_first_visible_draft"
    ]
    assert len(records) == 1
    record = records[0]
    assert record.request_id == "request-1"
    assert record.started_monotonic_ns == 1_000_000_000
    assert record.ended_monotonic_ns == 1_200_000_000
    assert record.duration_ms == 200.0
    assert record.status == "cloud_streaming"
    assert "text" not in record.model_dump()

    generator.release_complete.set()
    await generator.complete_emitted.wait()
    generator.release_final.set()
    await _wait_until(lambda: any(item.type == "suggestion_final" for item in sink.suggestions))
    records = [
        record for record in metrics.records if record.stage == "service_first_visible_draft"
    ]
    assert len(records) == 1
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_first_visible_complete_sentence_records_complete_latency_status() -> None:
    clock = FakeClock(start_monotonic_ns=1_250_000_000)
    generator = GatedDeltaGenerator("Ship Friday [S1].")
    metrics = RecordingMetricSink()
    coordinator, sink, _retriever = coordinator_with(
        generator,
        clock=clock,
        retriever=SourceRetriever(),
        metrics=metrics,
    )

    await coordinator.on_transcript(
        remote_final(
            text="When do we ship?",
            service_emitted_monotonic_ns=1_000_000_000,
            capture_end_monotonic_ns=9_000_000_000,
        )
    )
    await generator.started.wait()
    await _wait_until(lambda: bool(sink.suggestions))

    records = [
        record for record in metrics.records if record.stage == "service_first_visible_draft"
    ]
    assert len(records) == 1
    assert records[0].status == "complete_sentence"
    assert records[0].started_monotonic_ns == 1_000_000_000
    assert records[0].duration_ms == 250.0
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
    fast_text = f"The launch is Friday {' '.join(f'[{item}]' for item in fast_ids)}."
    quality_text = f"Friday is the launch day {' '.join(f'[{item}]' for item in quality_ids)}."
    fast = ImmediateGenerator(fast_text, source_ids=fast_ids)
    quality = ImmediateGenerator(quality_text, source_ids=quality_ids)
    comparator = FixedSemanticComparator(similarity)
    metrics = RecordingMetricSink()
    coordinator, sink, _retriever = coordinator_with(
        fast,
        retriever=MultiSourceRetriever(),
        quality_generator=quality,
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(),
        semantic_comparator=comparator,
        metrics=metrics,
        material_change_threshold=0.90,
    )

    await coordinator.on_transcript(remote_final(text="When is launch?"))
    await _wait_until(lambda: _has_quality_metric(metrics))

    assert [record.status for record in _quality_metrics(metrics)] == [expected]
    if expected == "applied":
        assert sink.suggestions[-1].text == quality_text
        assert sink.suggestions[-1].generation_pass == "quality"
    else:
        assert sink.suggestions[-1].text == fast_text
    assert len(comparator.calls) == (0 if set(fast_ids) != set(quality_ids) else 1)
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_quality_reuses_fast_typed_request_without_second_retrieval() -> None:
    embedding = CountingEmbedding()
    retriever = SourceRetriever()
    fast = ImmediateGenerator("Fast answer.")
    quality = ImmediateGenerator("Quality answer.")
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
    await _wait_until(lambda: _has_quality_metric(metrics))

    assert quality.requests[0] is fast.requests[0]
    assert embedding.queries == ["Reuse this request"]
    assert retriever.queries == ["Reuse this request"]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_applied_quality_uses_the_normal_single_persistence_path() -> None:
    store = RecordingMeetingStore()
    metrics = RecordingMetricSink()
    coordinator, _sink, _retriever = coordinator_with(
        ImmediateGenerator("Fast persisted fallback [S1].", source_ids=("S1",)),
        retriever=FixedSourceRetriever(
            content="Fast persisted fallback. Quality persisted result.",
            title="Persistence",
        ),
        quality_generator=ImmediateGenerator("Quality persisted result [S1].", source_ids=("S1",)),
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(),
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=metrics,
        meeting_store=store,
    )

    await coordinator.on_transcript(remote_final(text="Persist the selected answer"))
    await _wait_until(lambda: _has_quality_metric(metrics))

    assert [suggestion.text for suggestion in store.suggestions] == [
        "Quality persisted result [S1]."
    ]
    await coordinator.aclose()


@pytest.mark.parametrize(
    "store",
    [RejectingSuggestionMeetingStore(), FailingSuggestionMeetingStore()],
    ids=["append-false", "append-exception"],
)
@pytest.mark.asyncio
async def test_applied_quality_reports_skipped_persist_when_selected_result_is_not_stored(
    store: RecordingMeetingStore,
) -> None:
    metrics = RecordingMetricSink()
    coordinator, _sink, _retriever = coordinator_with(
        ImmediateGenerator("Fast persisted fallback [S1].", source_ids=("S1",)),
        retriever=FixedSourceRetriever(
            content="Fast persisted fallback. Quality persisted result.",
            title="Persistence",
        ),
        quality_generator=ImmediateGenerator("Quality persisted result [S1].", source_ids=("S1",)),
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(),
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=metrics,
        meeting_store=store,
    )

    await coordinator.on_transcript(remote_final(text="Persist the selected answer"))
    await _wait_until(lambda: _has_quality_metric(metrics))

    assert store.suggestions == []
    assert [record.status for record in _quality_metrics(metrics)] == ["skipped_persist"]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_cancelled_quality_publish_keeps_fast_selection_and_persistence() -> None:
    store = RecordingMeetingStore()
    metrics = RecordingMetricSink()
    quality_text = "Quality persisted result [S1]."
    sink = CancellableQualitySink(quality_text)
    coordinator, _sink, _retriever = coordinator_with(
        ImmediateGenerator("Fast persisted fallback [S1].", source_ids=("S1",)),
        retriever=FixedSourceRetriever(
            content="Fast persisted fallback. Quality persisted result.",
            title="Persistence",
        ),
        quality_generator=ImmediateGenerator(quality_text, source_ids=("S1",)),
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(),
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=metrics,
        meeting_store=store,
        event_sink=sink,
    )

    await coordinator.on_transcript(remote_final(text="Persist the current answer only"))
    await sink.started.wait()
    await coordinator.on_transcript(
        me_final(
            utterance_id="me:1100:1120",
            end_sequence=1120,
            text="new speech cancels pending quality publish",
        )
    )
    await _wait_until(lambda: sink.cancelled and _has_quality_metric(metrics))

    assert quality_text not in [suggestion.text for suggestion in sink.suggestions]
    assert [suggestion.text for suggestion in store.suggestions] == [
        "Fast persisted fallback [S1]."
    ]
    assert [record.status for record in _quality_metrics(metrics)] == ["skipped_new_speech"]
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_applied_quality_persistence_is_drained_on_close_after_new_speech() -> None:
    store = GatedSuggestionMeetingStore()
    metrics = RecordingMetricSink()
    coordinator, _sink, _retriever = coordinator_with(
        ImmediateGenerator("Fast persisted fallback [S1].", source_ids=("S1",)),
        retriever=FixedSourceRetriever(
            content="Fast persisted fallback. Quality persisted result.",
            title="Persistence",
        ),
        quality_generator=ImmediateGenerator("Quality persisted result [S1].", source_ids=("S1",)),
        adaptive_quality_enabled=True,
        load_probe=StaticLoadProbe(),
        semantic_comparator=FixedSemanticComparator(0.1),
        metrics=metrics,
        meeting_store=store,
    )

    await coordinator.on_transcript(remote_final(text="Persist chosen quality"))
    await store.suggestion_started.wait()
    await coordinator.on_transcript(
        me_final(
            utterance_id="me:1000:1020",
            end_sequence=1020,
            text="new speech during selected result persistence",
        )
    )
    close_task = asyncio.create_task(coordinator.aclose())
    await asyncio.sleep(0)

    assert not close_task.done()
    assert _quality_metrics(metrics) == []
    store.release_suggestion.set()
    await close_task

    assert [suggestion.text for suggestion in store.suggestions] == [
        "Quality persisted result [S1]."
    ]
    assert [record.status for record in _quality_metrics(metrics)] == ["applied"]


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
            ImmediateGenerator(f"{secret} fast [S1].", source_ids=("S1",)),
            retriever=FixedSourceRetriever(
                content=f"{secret} fast. {secret} quality https://secret.invalid.",
                title="Secret fixture",
            ),
            quality_generator=ImmediateGenerator(
                f"{secret} quality https://secret.invalid [S1].",
                source_ids=("S1",),
            ),
            adaptive_quality_enabled=True,
            load_probe=load,
            semantic_comparator=comparator,
            metrics=metrics,
        )
        await coordinator.on_transcript(remote_final(text=f"{secret} transcript"))
        await _wait_until(lambda: _has_quality_metric(metrics))
        records = _quality_metrics(metrics)
        assert len(records) == 1
        outcomes.append(records[0].status)
        serialized.append(json.dumps(records[0].model_dump(mode="json")))
        assert records[0].status == expected
        await coordinator.aclose()

    gated_load = GatedLoadProbe()
    speech_metrics = RecordingMetricSink()
    coordinator, _sink, _retriever = coordinator_with(
        ImmediateGenerator(f"{secret} fast."),
        quality_generator=ImmediateGenerator(f"{secret} hidden quality."),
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
    await _wait_until(lambda: _has_quality_metric(speech_metrics))
    records = _quality_metrics(speech_metrics)
    assert len(records) == 1
    outcomes.append(records[0].status)
    serialized.append(json.dumps(records[0].model_dump(mode="json")))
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


def _quality_metrics(metrics: RecordingMetricSink):
    return [record for record in metrics.records if record.stage == "quality_pass"]


def _has_quality_metric(metrics: RecordingMetricSink) -> bool:
    return bool(_quality_metrics(metrics))


async def _wait_until(predicate, attempts: int = 200) -> None:
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition did not become true")
