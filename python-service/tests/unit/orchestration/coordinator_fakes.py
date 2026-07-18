from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from copilot_service.domain.cancellation import CancellationToken
from copilot_service.domain.models import SuggestionEvent, TranscriptEvent
from copilot_service.generation.models import (
    GenerationDelta,
    GenerationRequest,
    ProviderContextLimits,
)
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


class ImmediateGenerator:
    def __init__(self, text: str = "Fast answer.") -> None:
        self.text = text
        self.requests: list[GenerationRequest] = []

    async def stream(
        self, request: GenerationRequest, _cancellation: CancellationToken
    ) -> AsyncIterator[GenerationDelta]:
        self.requests.append(request)
        yield GenerationDelta(
            type="delta",
            request_id=request.request_id,
            text=self.text,
            knowledge_source_ids=(),
            meeting_ref_ids=(),
            degraded=False,
            status="ok",
        )
        yield GenerationDelta(
            type="final",
            request_id=request.request_id,
            text=self.text,
            knowledge_source_ids=(),
            meeting_ref_ids=(),
            degraded=False,
            status="ok",
        )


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
):
    selected_clock = clock or FakeClock()
    selected_embedding = embedding or FakeEmbeddingProvider()
    selected_retriever = retriever or RecordingRetriever()
    sink = RecordingSink()
    coordinator = RealtimeCoordinator(
        embedding_provider=selected_embedding,
        retriever=selected_retriever,
        meeting_memory=InMemoryMeetingMemory(),
        generator=generator,
        quality_generator=quality_generator,
        meeting_store=None,
        event_sink=sink,
        context_limits=ProviderContextLimits(8192),
        clock=selected_clock,
        adaptive_quality_enabled=adaptive_quality_enabled,
    )
    return coordinator, sink, selected_retriever
