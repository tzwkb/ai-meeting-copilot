from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from itertools import count
from random import Random
from uuid import UUID

import pytest

from copilot_service.domain.cancellation import CancellationToken
from copilot_service.domain.models import SuggestionEvent, TranscriptEvent
from copilot_service.generation.models import GenerationDelta, GenerationRequest
from copilot_service.orchestration.question_assembly import (
    AssemblyAction,
    AssemblyState,
    RemoteQuestionAssembler,
    SealReason,
    normalize_question_segment,
)
from copilot_service.providers.protocols import EmbeddedQuery
from copilot_service.speech.echo import EchoClassification
from copilot_service.speech.pipeline import ProcessedTranscript
from tests.factories import me_final, remote_final, remote_partial
from tests.fakes.clock import FakeClock
from tests.unit.orchestration.coordinator_fakes import (
    ImmediateGenerator,
    RecordingMeetingStore,
    RecordingRetriever,
    coordinator_with,
)

_ASSEMBLY_SEED = 0xA55E_4B1E
_RACE_SEED = 0xC0DE_CAFE
_SCENARIO_COUNT = 1_000
_TEXTS = (
    "请解释你的研究流程",
    "然后说明数据如何选择",
    "以及怎样控制过拟合",
    "how do you validate the result",
    "finally explain the submission decision",
    "下一个问题，如何处理异常值",
)


async def _settle(attempts: int = 12) -> None:
    for _ in range(attempts):
        await asyncio.sleep(0)


async def _wait_until(predicate, *, seed: int, attempts: int = 80) -> None:
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError(f"seed {seed}: asynchronous race did not settle")


def _segment(
    scenario: int,
    index: int,
    text: str,
    *,
    session_id: UUID,
    start_ms: int,
    end_ms: int,
) -> TranscriptEvent:
    start_sequence = scenario * 10_000 + index * 100
    end_sequence = start_sequence + 20
    return remote_final(
        utterance_id=f"remote:{start_sequence}:{end_sequence}",
        text=text,
        start_sequence=start_sequence,
        end_sequence=end_sequence,
        session_id=session_id,
        capture_start_monotonic_ns=start_ms * 1_000_000,
        capture_end_monotonic_ns=end_ms * 1_000_000,
    )


def test_one_thousand_seeded_assembly_sequences_preserve_all_structural_invariants() -> None:
    random = Random(_ASSEMBLY_SEED)
    for scenario in range(_SCENARIO_COUNT):
        scenario_seed = random.getrandbits(64)
        case = Random(scenario_seed)
        assembly_ids = count(1)
        assembler = RemoteQuestionAssembler(
            id_factory=lambda: f"seed-{scenario_seed}-assembly-{next(assembly_ids)}"
        )
        remote_count = case.randint(1, 6)
        me_boundaries = {
            case.randint(1, remote_count) for _ in range(case.randint(0, 3))
        }
        session_id = UUID(int=scenario + 1)
        capture_cursor_ms = 0
        raw_events: list[TranscriptEvent] = []
        owners: dict[tuple[UUID, str, int], str] = {}
        latest_revision: dict[str, int] = {}
        sealed: dict[str, tuple[int, tuple[tuple[UUID, str, int], ...], str]] = {}

        for index in range(1, remote_count + 1):
            if index in me_boundaries:
                prior = assembler.seal(SealReason.ME_BOUNDARY)
                if prior is not None:
                    sealed[prior.assembly_id] = (
                        prior.revision,
                        tuple(sorted(prior.segment_identities)),
                        prior.text,
                    )
            if case.random() < 0.18:
                session_id = UUID(int=20_000 + scenario * 8 + index)
            gap_ms = case.choice((0, 350, 700, 701, 1_799, 1_800, 1_801, 2_400))
            capture_cursor_ms += gap_ms
            duration_ms = case.randint(80, 700)
            event = _segment(
                scenario,
                index,
                case.choice(_TEXTS),
                session_id=session_id,
                start_ms=capture_cursor_ms,
                end_ms=capture_cursor_ms + duration_ms,
            )
            capture_cursor_ms += duration_ms
            raw_events.append(event)
            raw_before = tuple(item.model_dump_json() for item in raw_events)

            update = assembler.observe_remote_final(
                event,
                observed_service_monotonic_ns=capture_cursor_ms * 1_000_000,
            )
            question = update.question
            if update.sealed_previous is not None:
                previous = update.sealed_previous
                sealed[previous.assembly_id] = (
                    previous.revision,
                    tuple(sorted(previous.segment_identities)),
                    previous.text,
                )
            if question.assembly_id in sealed:
                assert (
                    question.revision,
                    tuple(sorted(question.segment_identities)),
                    question.text,
                ) == sealed[question.assembly_id], f"seed {scenario_seed}: sealed assembly grew"
            if update.action is not AssemblyAction.DUPLICATE:
                prior_revision = latest_revision.get(question.assembly_id, 0)
                assert question.revision > prior_revision, (
                    f"seed {scenario_seed}: revision did not increase"
                )
                latest_revision[question.assembly_id] = question.revision
            assert question.revision == len(question.segments)
            assert all(item.session_id == question.session_id for item in question.segments)
            assert question.text.splitlines() == [
                normalize_question_segment(item.text) for item in question.segments
            ]
            for item in question.segments:
                identity = (item.session_id, item.utterance_id, item.revision)
                owner = owners.setdefault(identity, question.assembly_id)
                assert owner == question.assembly_id, (
                    f"seed {scenario_seed}: segment entered multiple assemblies"
                )

            if case.random() < 0.35:
                replay = assembler.observe_remote_final(
                    event,
                    observed_service_monotonic_ns=(capture_cursor_ms + 1) * 1_000_000,
                )
                assert replay.action is AssemblyAction.DUPLICATE
                assert replay.question.assembly_id == question.assembly_id
            if case.random() < 0.15:
                with pytest.raises(ValueError, match="conflicting remote final replay"):
                    assembler.observe_remote_final(
                        event.model_copy(update={"text": f"conflict-{scenario_seed}"}),
                        observed_service_monotonic_ns=(capture_cursor_ms + 2) * 1_000_000,
                    )
            if case.random() < 0.12:
                before = assembler.current
                assert (
                    assembler.seal_if_current(
                        question.assembly_id,
                        question.revision + 1,
                        SealReason.CONTINUATION_TIMEOUT,
                    )
                    is None
                )
                assert assembler.current == before
            assert tuple(item.model_dump_json() for item in raw_events) == raw_before

        final = assembler.seal(SealReason.CLOSED)
        if final is not None:
            sealed[final.assembly_id] = (
                final.revision,
                tuple(sorted(final.segment_identities)),
                final.text,
            )
        assert assembler.current is not None
        assert assembler.current.state is AssemblyState.SEALED


class _DefiantGenerator:
    def __init__(self) -> None:
        self.requests: list[GenerationRequest] = []
        self.gates: dict[str, asyncio.Event] = {}
        self.active = 0

    async def stream(
        self,
        request: GenerationRequest,
        _cancellation: CancellationToken,
    ) -> AsyncIterator[GenerationDelta]:
        self.requests.append(request)
        gate = self.gates.setdefault(request.request_id, asyncio.Event())
        self.active += 1
        try:
            while not gate.is_set():
                try:
                    await gate.wait()
                except asyncio.CancelledError:
                    continue
            yield GenerationDelta(
                type="final",
                request_id=request.request_id,
                text=f"race-answer-{request.request_id}",
                knowledge_source_ids=(),
                meeting_ref_ids=(),
                degraded=False,
                status="ok",
                generation_origin="cloud_grounded",
                llm_attempted=True,
                llm_succeeded=True,
            )
        finally:
            self.active -= 1


class _GatedRetriever:
    def __init__(self, *, defy_cancellation: bool) -> None:
        self.defy_cancellation = defy_cancellation
        self.queries: list[str] = []
        self.started: set[str] = set()
        self.completed: list[str] = []
        self.gates: dict[str, asyncio.Event] = {}
        self.active = 0

    async def query(self, prepared: EmbeddedQuery):
        text = prepared.text
        self.queries.append(text)
        gate = self.gates.setdefault(text, asyncio.Event())
        self.started.add(text)
        self.active += 1
        try:
            while not gate.is_set():
                try:
                    await gate.wait()
                except asyncio.CancelledError:
                    if not self.defy_cancellation:
                        raise
            self.completed.append(text)
            return ()
        finally:
            self.active -= 1


def _me_event(scenario: int, index: int, *, session_id: UUID) -> TranscriptEvent:
    start_sequence = 20_000_000 + scenario * 1_000 + index * 20
    end_sequence = start_sequence + 10
    return me_final(
        utterance_id=f"me:{start_sequence}:{end_sequence}",
        text=f"candidate-context-{scenario}-{index}",
        start_sequence=start_sequence,
        end_sequence=end_sequence,
        session_id=session_id,
        capture_start_monotonic_ns=start_sequence * 1_000_000,
        capture_end_monotonic_ns=end_sequence * 1_000_000,
    )


@pytest.mark.asyncio
async def test_one_thousand_seeded_completion_races_never_publish_or_persist_stale_work() -> None:
    random = Random(_RACE_SEED)
    for scenario in range(_SCENARIO_COUNT):
        scenario_seed = random.getrandbits(64)
        case = Random(scenario_seed)
        clock = FakeClock(start_monotonic_ns=10_000_000_000 + scenario * 100_000_000)
        generator = _DefiantGenerator()
        store = RecordingMeetingStore()
        race_mode = case.choice(("generation", "retrieval"))
        lifecycle = case.choice(("continue", "continue", "pause", "reset", "close"))
        retriever = (
            _GatedRetriever(
                defy_cancellation=race_mode == "retrieval" and lifecycle == "continue"
            )
            if race_mode == "retrieval"
            else RecordingRetriever()
        )
        assembly_ids = count(1)
        assembler = RemoteQuestionAssembler(
            id_factory=lambda: f"race-{scenario_seed}-assembly-{next(assembly_ids)}"
        )
        coordinator, sink, _ = coordinator_with(
            generator,
            clock=clock,
            retriever=retriever,
            meeting_store=store,
            question_assembler=assembler,
        )
        session_id = UUID(int=40_000 + scenario)
        remote_count = case.randint(1, 6)
        me_count = case.randint(0, 3)
        me_positions = [case.randint(1, remote_count) for _ in range(me_count)]
        expected_queries: set[str] = set()
        capture_cursor_ms = 0

        for index in range(1, remote_count + 1):
            gap_ms = case.choice((0, 250, 699, 700, 1_200, 1_799, 1_801))
            clock.advance_ms(gap_ms)
            capture_cursor_ms += gap_ms
            event = _segment(
                scenario,
                index,
                f"question-{scenario}-{index}",
                session_id=session_id,
                start_ms=capture_cursor_ms,
                end_ms=capture_cursor_ms + 120,
            )
            capture_cursor_ms += 120
            prior_request_count = len(generator.requests)
            await coordinator.on_transcript(event)
            assert assembler.current is not None
            expected_queries.add(assembler.current.text)
            if race_mode == "generation":
                await _wait_until(
                    lambda: len(generator.requests) > prior_request_count,
                    seed=scenario_seed,
                )
            else:
                assert isinstance(retriever, _GatedRetriever)
                current_query = assembler.current.text
                await _wait_until(
                    lambda: current_query in retriever.started,
                    seed=scenario_seed,
                )

            for me_index, position in enumerate(me_positions, start=1):
                if position != index:
                    continue
                event_me = _me_event(scenario, me_index, session_id=session_id)
                if case.random() < 0.5:
                    await coordinator.on_transcript(
                        ProcessedTranscript(
                            event=event_me,
                            should_generate=False,
                            context_eligible=False,
                            echo=EchoClassification.DUPLICATE,
                        )
                    )
                else:
                    await coordinator.on_transcript(event_me)

        winning_request_id: str | None
        if lifecycle == "pause":
            await coordinator.checkpoint(cancel_generation=True)
            winning_request_id = None
        elif lifecycle == "reset":
            await coordinator.checkpoint(cancel_generation=True)
            session_id = UUID(int=80_000 + scenario)
            reset_event = _segment(
                scenario,
                50,
                f"reset-question-{scenario}",
                session_id=session_id,
                start_ms=capture_cursor_ms + 100,
                end_ms=capture_cursor_ms + 220,
            )
            prior_request_count = len(generator.requests)
            await coordinator.on_transcript(reset_event)
            assert assembler.current is not None
            expected_queries.add(assembler.current.text)
            if race_mode == "generation":
                await _wait_until(
                    lambda: len(generator.requests) > prior_request_count,
                    seed=scenario_seed,
                )
            else:
                assert isinstance(retriever, _GatedRetriever)
                reset_query = assembler.current.text
                await _wait_until(
                    lambda: reset_query in retriever.started,
                    seed=scenario_seed,
                )
            winning_request_id = coordinator.latest_request_id
        elif lifecycle == "close":
            await coordinator.aclose()
            winning_request_id = None
        else:
            winning_request_id = coordinator.latest_request_id

        if isinstance(retriever, _GatedRetriever):
            retrieval_order = list(retriever.gates)
            case.shuffle(retrieval_order)
            for query in retrieval_order:
                retriever.gates[query].set()
                await asyncio.sleep(0)
            if winning_request_id is not None:
                await _wait_until(
                    lambda: any(
                        request.request_id == winning_request_id
                        for request in generator.requests
                    ),
                    seed=scenario_seed,
                )

        generation_order = list(generator.gates)
        case.shuffle(generation_order)
        for request_id in generation_order:
            generator.gates[request_id].set()
            await asyncio.sleep(0)
        await _wait_until(
            lambda: generator.active == 0,
            seed=scenario_seed,
        )
        if isinstance(retriever, _GatedRetriever):
            await _wait_until(
                lambda: retriever.active == 0,
                seed=scenario_seed,
            )
        await _settle()

        visible = [event for event in sink.suggestions if isinstance(event, SuggestionEvent)]
        if winning_request_id is None:
            assert visible == [], f"seed {scenario_seed}: cancelled work reached the UI"
            assert store.suggestions == [], (
                f"seed {scenario_seed}: cancelled work reached persistence"
            )
        else:
            assert visible
            assert {event.request_id for event in visible} == {winning_request_id}
            await clock.advance_and_run(2.5)
            await _settle()
            assert len(store.suggestions) == 1, (
                f"seed {scenario_seed}: final history is not singular"
            )
            assert store.suggestions[0].request_id == winning_request_id
            winning_request = next(
                request
                for request in generator.requests
                if request.request_id == winning_request_id
            )
            assert (
                store.suggestions[0].assembled_question
                == winning_request.assembled_question
            )

        assert all("race-answer-" not in query for query in retriever.queries)
        assert set(retriever.queries).issubset(expected_queries)
        if lifecycle != "close":
            await coordinator.aclose()
        assert generator.active == 0
        if isinstance(retriever, _GatedRetriever):
            assert retriever.active == 0
        assert clock.pending_sleep_deadlines_ns == ()


@pytest.mark.asyncio
async def test_ten_thousand_seeded_events_never_publish_a_stale_request() -> None:
    coordinator, sink, _retriever = coordinator_with(ImmediateGenerator())
    for index in range(9_999):
        await coordinator.on_transcript(
            remote_partial(
                utterance_id=f"remote:{index}:{index + 1}",
                revision=1,
                text=f"partial {index}",
                end_sequence=index + 1,
                start_sequence=index,
            )
        )
    final = remote_final(
        utterance_id="remote:10000:10001",
        text="Final eligible statement",
        end_sequence=10_001,
        start_sequence=10_000,
    )
    await coordinator.on_transcript(final)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert all(event.request_id == coordinator.latest_request_id for event in sink.suggestions)
    await coordinator.aclose()
