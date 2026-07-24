from __future__ import annotations

import asyncio

import pytest

from copilot_service.domain.models import SuggestionEvent
from copilot_service.orchestration.coordinator import CoordinatorStatus
from copilot_service.orchestration.question_assembly import RemoteQuestionAssembler
from copilot_service.orchestration.question_assembly import QuestionAssemblyConfig
from tests.factories import me_final, remote_final
from tests.fakes.clock import FakeClock
from tests.unit.orchestration.coordinator_fakes import (
    ImmediateGenerator,
    RecordingMetricSink,
    RecordingMeetingStore,
    coordinator_with,
)


async def settle(attempts: int = 20) -> None:
    for _ in range(attempts):
        await asyncio.sleep(0)


def deterministic_assembler() -> RemoteQuestionAssembler:
    sequence = iter(("assembly-1", "assembly-2", "assembly-3"))
    return RemoteQuestionAssembler(id_factory=lambda: next(sequence))


def question_part(
    index: int,
    text: str,
    *,
    start_ms: int,
    end_ms: int,
):
    return remote_final(
        utterance_id=f"remote:{index * 100}:{index * 100 + 20}",
        revision=1,
        text=text,
        start_sequence=index * 100,
        end_sequence=index * 100 + 20,
        capture_start_monotonic_ns=start_ms * 1_000_000,
        capture_end_monotonic_ns=end_ms * 1_000_000,
    )


@pytest.mark.asyncio
async def test_complete_assembled_question_drives_retrieval_generation_and_persistence() -> None:
    clock = FakeClock(start_monotonic_ns=10_000_000_000)
    generator = ImmediateGenerator("完整回答")
    store = RecordingMeetingStore()
    coordinator, sink, retriever = coordinator_with(
        generator,
        clock=clock,
        meeting_store=store,
        question_assembler=deterministic_assembler(),
        auto_generation_handoff_seconds=0.4,
    )
    first = question_part(
        1,
        "你平时怎么自己挖掘 Alpha",
        start_ms=0,
        end_ms=1_000,
    )
    second = question_part(
        2,
        "从数据选择到最终提交的流程是什么",
        start_ms=1_600,
        end_ms=2_600,
    )

    await coordinator.on_transcript(first)
    await settle()
    clock.advance_ms(600)
    await coordinator.on_transcript(second)
    await settle()

    expected = f"{first.text}\n{second.text}"
    assert retriever.queries[-1] == expected
    started = [
        event
        for event in sink.events
        if isinstance(event, CoordinatorStatus) and event.status == "started"
    ]
    assert started[-1].assembly_id == "assembly-1"
    assert started[-1].assembly_revision == 2
    assert started[-1].assembled_question == expected

    await clock.advance_and_run(0.4)
    await settle()

    assert len(generator.requests) == 1
    request = generator.requests[0]
    assert request.question_text == expected
    assert request.assembly_id == "assembly-1"
    assert request.assembly_revision == 2
    assert request.current_utterance == second
    assert store.suggestions == []
    latest_suggestion = [
        event for event in sink.events if isinstance(event, SuggestionEvent)
    ][-1]
    assert latest_suggestion.assembled_question == expected
    assert latest_suggestion.assembly_revision == 2

    await clock.advance_and_run(1.4)
    await settle()

    assert len(store.suggestions) == 1
    assert store.suggestions[0].assembled_question == expected
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_first_fragment_provisional_is_never_persisted_after_continuation() -> None:
    clock = FakeClock(start_monotonic_ns=20_000_000_000)
    generator = ImmediateGenerator("answer")
    store = RecordingMeetingStore()
    coordinator, _sink, _retriever = coordinator_with(
        generator,
        clock=clock,
        meeting_store=store,
        question_assembler=deterministic_assembler(),
    )
    first = question_part(1, "第一段问题", start_ms=0, end_ms=1_000)
    second = question_part(2, "然后补充第二段", start_ms=1_500, end_ms=2_500)

    await coordinator.on_transcript(first)
    await settle()
    assert len(generator.requests) == 1
    assert store.suggestions == []

    clock.advance_ms(500)
    await coordinator.on_transcript(second)
    await settle()
    assert len(generator.requests) == 2
    assert store.suggestions == []

    await clock.advance_and_run(1.8)
    await settle()

    assert len(store.suggestions) == 1
    assert store.suggestions[0].assembly_revision == 2
    assert store.suggestions[0].assembled_question == "第一段问题\n然后补充第二段"
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_independent_microphone_final_seals_question_and_next_remote_starts_new() -> None:
    clock = FakeClock(start_monotonic_ns=30_000_000_000)
    generator = ImmediateGenerator("answer")
    store = RecordingMeetingStore()
    coordinator, sink, _retriever = coordinator_with(
        generator,
        clock=clock,
        meeting_store=store,
        question_assembler=deterministic_assembler(),
    )
    first = question_part(1, "第一问", start_ms=0, end_ms=1_000)
    answer = me_final(
        text="这是候选人的回答",
        interrupts_current_request=False,
        capture_start_monotonic_ns=1_200_000_000,
        capture_end_monotonic_ns=2_000_000_000,
    )
    follow_up = question_part(2, "追问", start_ms=2_100, end_ms=2_800)

    await coordinator.on_transcript(first)
    await settle()
    assert store.suggestions == []

    await coordinator.on_transcript(answer)
    await settle()
    assert len(store.suggestions) == 1

    await coordinator.on_transcript(follow_up)
    await settle()
    started = [
        event
        for event in sink.events
        if isinstance(event, CoordinatorStatus) and event.status == "started"
    ]
    assert started[0].assembly_id == "assembly-1"
    assert started[-1].assembly_id == "assembly-2"
    assert started[-1].assembled_question == "追问"
    await coordinator.aclose()


@pytest.mark.asyncio
async def test_assembly_metrics_are_content_free() -> None:
    clock = FakeClock(start_monotonic_ns=40_000_000_000)
    metrics = RecordingMetricSink()
    coordinator, _sink, _retriever = coordinator_with(
        ImmediateGenerator("private answer"),
        clock=clock,
        metrics=metrics,
        question_assembler=deterministic_assembler(),
    )

    await coordinator.on_transcript(
        question_part(
            1,
            "private interview question",
            start_ms=0,
            end_ms=1_000,
        )
    )
    await clock.advance_and_run(1.8)
    await settle()
    await coordinator.aclose()

    assembly_records = [
        record
        for record in metrics.records
        if record.stage.startswith("question_assembly")
    ]
    payload = "\n".join(record.model_dump_json() for record in assembly_records)
    assert [record.stage for record in assembly_records] == [
        "question_assembly",
        "question_assembly_seal",
    ]
    assert "private interview question" not in payload
    assert "private answer" not in payload


@pytest.mark.asyncio
async def test_continuous_remote_audio_cannot_hold_question_past_max_span() -> None:
    clock = FakeClock(start_monotonic_ns=50_000_000_000)
    metrics = RecordingMetricSink()
    store = RecordingMeetingStore()
    assembler = RemoteQuestionAssembler(
        QuestionAssemblyConfig(max_span_ms=2_000),
        id_factory=lambda: "assembly-1",
    )
    coordinator, _sink, _retriever = coordinator_with(
        ImmediateGenerator("answer"),
        clock=clock,
        metrics=metrics,
        meeting_store=store,
        question_assembler=assembler,
    )

    await coordinator.on_transcript(
        question_part(1, "第一段问题", start_ms=0, end_ms=1_000)
    )
    await settle()
    clock.advance_ms(1_000)
    coordinator.observe_remote_audio_activity()
    await clock.advance_and_run(0.8)
    coordinator.observe_remote_audio_activity()
    await clock.advance_and_run(0.2)
    await settle()

    assert len(store.suggestions) == 1
    assert assembler.current is not None
    assert assembler.current.seal_reason is not None
    assert assembler.current.seal_reason.value == "max_span"
    assembly_seals = [
        record
        for record in metrics.records
        if record.stage == "question_assembly_seal"
    ]
    assert assembly_seals[-1].status == "max_span"
    coordinator.observe_remote_audio_activity()
    await coordinator.aclose()
