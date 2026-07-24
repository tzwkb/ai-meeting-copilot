from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass

from copilot_service.domain.cancellation import CancellationToken
from copilot_service.config import QualityCalibration
from copilot_service.domain.meeting_memory import TranscriptLedgerStateV1
from copilot_service.domain.models import SuggestionEvent, TranscriptEvent
from copilot_service.generation.models import (
    GenerationDelta,
    GenerationRequest,
    ProviderContextLimits,
)
from copilot_service.metrics.schema import MetricRecord
from copilot_service.orchestration.coordinator import CoordinatorStatus, RealtimeCoordinator
from copilot_service.orchestration.meeting_memory import (
    MeetingAppendReservation,
    MeetingRecallSet,
)
from copilot_service.providers.protocols import EmbeddedQuery
from tests.fakes.clock import FakeClock
from tests.unit.orchestration.fakes import FakeEmbeddingProvider


class RecordingRetriever:
    def __init__(self) -> None:
        self.queries: list[str] = []

    async def query(self, prepared: EmbeddedQuery):
        self.queries.append(prepared.text)
        return ()


class InMemoryMeetingMemory:
    def __init__(self) -> None:
        self.events: list[TranscriptEvent] = []
        self.generation = 0

    async def prepare_append(
        self,
        event: TranscriptEvent,
        *,
        force_continuation: bool = False,
    ) -> MeetingAppendReservation:
        del force_continuation
        return MeetingAppendReservation(
            event.session_id,
            event.utterance_id,
            event.revision,
            1,
        )

    async def append_final(
        self,
        event: TranscriptEvent,
        *,
        reservation: MeetingAppendReservation | None = None,
    ) -> None:
        del reservation
        self.events.append(event)
        self.generation += 1

    def rebase_generation(self, generation: int) -> None:
        self.generation = generation

    async def recall(self, _query: EmbeddedQuery, token_budget: int) -> MeetingRecallSet:
        assert token_budget == 500
        return MeetingRecallSet((), (), None)

    async def compact_if_idle(self):
        return None


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[SuggestionEvent | CoordinatorStatus] = []

    def __call__(self, event: SuggestionEvent | CoordinatorStatus) -> None:
        self.events.append(event)

    @property
    def suggestions(self) -> list[SuggestionEvent]:
        return [event for event in self.events if isinstance(event, SuggestionEvent)]

    @property
    def visible_text(self) -> str:
        return " ".join(event.text for event in self.suggestions)


class RejectingFinalSink:
    def __init__(self) -> None:
        self.events: list[SuggestionEvent | CoordinatorStatus] = []
        self.final_rejected = asyncio.Event()

    def __call__(self, event: SuggestionEvent | CoordinatorStatus) -> bool | None:
        if isinstance(event, SuggestionEvent) and event.type == "suggestion_final":
            self.final_rejected.set()
            return False
        self.events.append(event)
        return None

    @property
    def suggestions(self) -> list[SuggestionEvent]:
        return [event for event in self.events if isinstance(event, SuggestionEvent)]


class ImmediateGenerator:
    def __init__(
        self,
        text: str = "Fast answer.",
        *,
        source_ids: tuple[str, ...] = (),
        meeting_ref_ids: tuple[str, ...] = (),
        final_only: bool = False,
        degraded: bool = False,
        generation_origin: str = "cloud_grounded",
        llm_attempted: bool = True,
        llm_succeeded: bool = True,
    ) -> None:
        self.text = text
        self.source_ids = source_ids
        self.meeting_ref_ids = meeting_ref_ids
        self.final_only = final_only
        self.degraded = degraded
        self.generation_origin = generation_origin
        self.llm_attempted = llm_attempted
        self.llm_succeeded = llm_succeeded
        self.requests: list[GenerationRequest] = []

    async def stream(
        self, request: GenerationRequest, _cancellation: CancellationToken
    ) -> AsyncIterator[GenerationDelta]:
        self.requests.append(request)
        if not self.final_only:
            yield GenerationDelta(
                type="delta",
                request_id=request.request_id,
                text=self.text,
                knowledge_source_ids=self.source_ids,
                meeting_ref_ids=self.meeting_ref_ids,
                degraded=self.degraded,
                status="ok",
                generation_origin=self.generation_origin,
                llm_attempted=self.llm_attempted,
                llm_succeeded=self.llm_succeeded,
            )
        yield GenerationDelta(
            type="final",
            request_id=request.request_id,
            text=self.text,
            knowledge_source_ids=self.source_ids,
            meeting_ref_ids=self.meeting_ref_ids,
            degraded=self.degraded,
            status="ok",
            generation_origin=self.generation_origin,
            llm_attempted=self.llm_attempted,
            llm_succeeded=self.llm_succeeded,
        )


class GatedGenerator:
    def __init__(self, text: str, *, source_ids: tuple[str, ...] = ()) -> None:
        self.text = text
        self.source_ids = source_ids
        self.requests: list[GenerationRequest] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False

    async def stream(
        self, request: GenerationRequest, cancellation: CancellationToken
    ) -> AsyncIterator[GenerationDelta]:
        self.requests.append(request)
        self.started.set()
        try:
            yield GenerationDelta(
                type="delta",
                request_id=request.request_id,
                text=f"{self.text} draft",
                knowledge_source_ids=self.source_ids,
                meeting_ref_ids=(),
                degraded=False,
                status="ok",
                generation_origin="cloud_grounded",
                llm_attempted=True,
                llm_succeeded=True,
            )
            await self.release.wait()
            yield GenerationDelta(
                type="final",
                request_id=request.request_id,
                text=self.text,
                knowledge_source_ids=self.source_ids,
                meeting_ref_ids=(),
                degraded=False,
                status="ok",
                generation_origin="cloud_grounded",
                llm_attempted=True,
                llm_succeeded=True,
            )
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        finally:
            self.cancelled = self.cancelled or cancellation.cancelled


@dataclass(frozen=True, slots=True)
class LoadSnapshot:
    ingress_pending: int | None
    asr_pending: int | None


class StaticLoadProbe:
    def __init__(
        self,
        *,
        ingress_pending: int | None = 0,
        asr_pending: int | None = 0,
    ) -> None:
        self.value = LoadSnapshot(ingress_pending, asr_pending)
        self.calls = 0

    async def snapshot(self) -> LoadSnapshot:
        self.calls += 1
        return self.value


class GatedLoadProbe(StaticLoadProbe):
    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def snapshot(self) -> LoadSnapshot:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return self.value


class SequenceLoadProbe:
    def __init__(self, snapshots: list[LoadSnapshot]) -> None:
        if not snapshots:
            raise ValueError("load probe requires at least one snapshot")
        self._snapshots = snapshots
        self.calls = 0

    async def snapshot(self) -> LoadSnapshot:
        index = min(self.calls, len(self._snapshots) - 1)
        self.calls += 1
        return self._snapshots[index]


class FixedSemanticComparator:
    version = "test-answer-cosine-v1:test-model@immutable-revision"

    def __init__(self, similarity: float) -> None:
        self.similarity = similarity
        self.calls: list[tuple[str, str]] = []

    async def compare(self, left: str, right: str) -> float:
        self.calls.append((left, right))
        return self.similarity


class RecordingMetricSink:
    def __init__(self) -> None:
        self.records: list[MetricRecord] = []

    def record_nowait(self, record: MetricRecord) -> bool:
        self.records.append(record)
        return True


class RecordingMeetingStore:
    def __init__(self) -> None:
        self._generation = 0
        self.suggestions: list[SuggestionEvent] = []

    @property
    def ledger_generation(self) -> int:
        return self._generation

    @property
    def ledger(self) -> TranscriptLedgerStateV1:
        return TranscriptLedgerStateV1(
            ledger_generation=self._generation,
            last_final_revision_cursor=None,
            completed_suggestion_cursor=None,
            entries=(),
        )

    async def requires_continuation(self, _event: TranscriptEvent) -> bool:
        return False

    async def append_transcript(self, _event: TranscriptEvent) -> bool:
        self._generation += 1
        return True

    async def append_suggestion(self, event: SuggestionEvent, *, source_refs=()) -> bool:
        del source_refs
        self.suggestions.append(event)
        self._generation += 1
        return True

    async def update_memory_snapshot(self, snapshot, ledger_generation: int) -> bool:
        del snapshot, ledger_generation
        return True


class GatedSuggestionMeetingStore(RecordingMeetingStore):
    def __init__(self) -> None:
        super().__init__()
        self.suggestion_started = asyncio.Event()
        self.release_suggestion = asyncio.Event()

    async def append_suggestion(self, event: SuggestionEvent, *, source_refs=()) -> bool:
        self.suggestion_started.set()
        await self.release_suggestion.wait()
        return await super().append_suggestion(event, source_refs=source_refs)


class RejectingSuggestionMeetingStore(RecordingMeetingStore):
    async def append_suggestion(self, event: SuggestionEvent, *, source_refs=()) -> bool:
        del event, source_refs
        return False


class FailingSuggestionMeetingStore(RecordingMeetingStore):
    async def append_suggestion(self, event: SuggestionEvent, *, source_refs=()) -> bool:
        del event, source_refs
        raise RuntimeError("suggestion persistence failed")


class ControlledGenerator:
    def __init__(self) -> None:
        self.started: dict[str, asyncio.Event] = {}
        self.queues: dict[str, asyncio.Queue[GenerationDelta | None]] = {}

    async def stream(
        self, request: GenerationRequest, _cancellation: CancellationToken
    ) -> AsyncIterator[GenerationDelta]:
        started = self.started.setdefault(request.current_utterance.utterance_id, asyncio.Event())
        queue = self.queues.setdefault(request.current_utterance.utterance_id, asyncio.Queue())
        started.set()
        while (item := await queue.get()) is not None:
            yield item

    async def wait_until_streaming(self, utterance_id: str) -> None:
        while utterance_id not in self.started:
            await asyncio.sleep(0)
        await self.started[utterance_id].wait()

    async def emit_late_delta(self, utterance_id: str, text: str) -> None:
        queue = self.queues[utterance_id]
        await queue.put(
            GenerationDelta(
                type="delta",
                request_id="request-1",
                text=text,
                knowledge_source_ids=(),
                meeting_ref_ids=(),
                degraded=False,
                status="ok",
                generation_origin="cloud_grounded",
                llm_attempted=True,
                llm_succeeded=True,
            )
        )
        await queue.put(None)
        await asyncio.sleep(0)


def coordinator_with(
    generator,
    *,
    clock: FakeClock | None = None,
    embedding: FakeEmbeddingProvider | None = None,
    retriever: RecordingRetriever | None = None,
    quality_generator=None,
    adaptive_quality_enabled: bool = False,
    load_probe=None,
    semantic_comparator=None,
    metrics=None,
    material_change_threshold: float = 0.92,
    fast_latency_budget_ms: float = 2_000.0,
    generation_hard_deadline_seconds: float = 6.0,
    auto_generation_handoff_seconds: float = 0.0,
    question_assembler=None,
    meeting_store=None,
    event_sink=None,
):
    selected_clock = clock or FakeClock(start_monotonic_ns=1_100_000_000)
    selected_embedding = embedding or FakeEmbeddingProvider()
    selected_retriever = retriever or RecordingRetriever()
    sink = event_sink or RecordingSink()
    coordinator = RealtimeCoordinator(
        embedding_provider=selected_embedding,
        retriever=selected_retriever,
        meeting_memory=InMemoryMeetingMemory(),
        generator=generator,
        quality_generator=quality_generator,
        meeting_store=meeting_store,
        event_sink=sink,
        context_limits=ProviderContextLimits(8192),
        clock=selected_clock,
        adaptive_quality_enabled=adaptive_quality_enabled,
        load_probe=load_probe,
        semantic_comparator=semantic_comparator,
        quality_calibration=(
            QualityCalibration(
                schema_version=1,
                validation_status="provisional_unvalidated",
                comparator_version=semantic_comparator.version,
                material_change_threshold=material_change_threshold,
            )
            if adaptive_quality_enabled and semantic_comparator is not None
            else None
        ),
        metrics=metrics,
        fast_latency_budget_ms=fast_latency_budget_ms,
        generation_hard_deadline_seconds=generation_hard_deadline_seconds,
        auto_generation_handoff_seconds=auto_generation_handoff_seconds,
        question_assembler=question_assembler,
    )
    return coordinator, sink, selected_retriever
