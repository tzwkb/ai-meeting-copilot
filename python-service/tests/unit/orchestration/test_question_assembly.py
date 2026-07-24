from __future__ import annotations

from collections.abc import Iterator

import pytest

from copilot_service.orchestration.question_assembly import (
    AssemblyAction,
    AssemblyState,
    QuestionAssemblyConfig,
    RemoteQuestionAssembler,
    SealReason,
)
from tests.factories import remote_final


def ids() -> Iterator[str]:
    index = 0
    while True:
        index += 1
        yield f"assembly-{index}"


def assembler(
    config: QuestionAssemblyConfig | None = None,
) -> RemoteQuestionAssembler:
    values = ids()
    return RemoteQuestionAssembler(config, id_factory=lambda: next(values))


def segment(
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


def test_one_to_four_remote_finals_form_one_versioned_question() -> None:
    subject = assembler()
    events = (
        segment(1, "你平时如何选择数据", start_ms=0, end_ms=1_000),
        segment(2, "然后怎样构造表达式", start_ms=1_500, end_ms=2_500),
        segment(3, "如何进行回测优化", start_ms=3_100, end_ms=4_100),
        segment(4, "最后怎么判断能否提交", start_ms=4_700, end_ms=5_700),
    )

    updates = tuple(
        subject.observe_remote_final(
            event,
            observed_service_monotonic_ns=index * 600_000_000,
        )
        for index, event in enumerate(events, start=1)
    )

    assert [item.action for item in updates] == [
        AssemblyAction.STARTED,
        AssemblyAction.APPENDED,
        AssemblyAction.APPENDED,
        AssemblyAction.APPENDED,
    ]
    assert updates[-1].question.revision == 4
    assert updates[-1].question.assembly_id == "assembly-1"
    assert updates[-1].question.text.splitlines() == [event.text for event in events]


def test_fifth_segment_seals_the_bounded_question_and_starts_another() -> None:
    subject = assembler()
    for index in range(1, 5):
        subject.observe_remote_final(
            segment(
                index,
                f"part {index}",
                start_ms=(index - 1) * 500,
                end_ms=(index - 1) * 500 + 300,
            ),
            observed_service_monotonic_ns=index,
        )

    update = subject.observe_remote_final(
        segment(5, "part 5", start_ms=2_000, end_ms=2_300),
        observed_service_monotonic_ns=5,
    )

    assert update.action is AssemblyAction.STARTED
    assert update.reason_code == SealReason.MAX_SEGMENTS.value
    assert update.sealed_previous is not None
    assert update.sealed_previous.state is AssemblyState.SEALED
    assert update.sealed_previous.seal_reason is SealReason.MAX_SEGMENTS
    assert update.question.assembly_id == "assembly-2"


@pytest.mark.parametrize(
    ("gap_ms", "same_assembly"),
    ((700, True), (1_800, True), (1_801, False)),
)
def test_gap_boundaries_are_inclusive_until_the_continuation_window(
    gap_ms: int,
    same_assembly: bool,
) -> None:
    subject = assembler()
    first = segment(1, "第一部分", start_ms=0, end_ms=1_000)
    second = segment(
        2,
        "第二部分",
        start_ms=1_000 + gap_ms,
        end_ms=1_500 + gap_ms,
    )
    first_update = subject.observe_remote_final(
        first,
        observed_service_monotonic_ns=0,
    )
    second_update = subject.observe_remote_final(
        second,
        observed_service_monotonic_ns=gap_ms * 1_000_000,
    )

    assert (first_update.question.assembly_id == second_update.question.assembly_id) is (
        same_assembly
    )


def test_question_mark_is_not_a_hard_boundary_for_a_fast_second_subquestion() -> None:
    subject = assembler()
    subject.observe_remote_final(
        segment(1, "为什么选择这个数据集？", start_ms=0, end_ms=1_000),
        observed_service_monotonic_ns=0,
    )

    update = subject.observe_remote_final(
        segment(2, "又如何控制换手率？", start_ms=1_600, end_ms=2_600),
        observed_service_monotonic_ns=600_000_000,
    )

    assert update.action is AssemblyAction.APPENDED
    assert update.reason_code == "strong_gap"


def test_explicit_new_topic_after_strong_gap_starts_a_new_question() -> None:
    subject = assembler()
    subject.observe_remote_final(
        segment(1, "请解释回测流程", start_ms=0, end_ms=1_000),
        observed_service_monotonic_ns=0,
    )

    update = subject.observe_remote_final(
        segment(2, "下一个问题，你如何处理冲突", start_ms=1_900, end_ms=2_900),
        observed_service_monotonic_ns=900_000_000,
    )

    assert update.action is AssemblyAction.STARTED
    assert update.reason_code == SealReason.EXPLICIT_NEW_TOPIC.value


def test_independent_me_boundary_seals_before_the_next_remote_final() -> None:
    subject = assembler()
    first = subject.observe_remote_final(
        segment(1, "第一问", start_ms=0, end_ms=1_000),
        observed_service_monotonic_ns=0,
    )

    sealed = subject.seal(SealReason.ME_BOUNDARY)
    second = subject.observe_remote_final(
        segment(2, "追问", start_ms=1_200, end_ms=2_000),
        observed_service_monotonic_ns=200_000_000,
    )

    assert sealed is not None
    assert sealed.assembly_id == first.question.assembly_id
    assert sealed.seal_reason is SealReason.ME_BOUNDARY
    assert second.question.assembly_id != first.question.assembly_id


def test_duplicate_replay_is_idempotent_and_conflicting_replay_is_rejected() -> None:
    subject = assembler()
    event = segment(1, "原始问题", start_ms=0, end_ms=1_000)
    first = subject.observe_remote_final(event, observed_service_monotonic_ns=0)
    replay = subject.observe_remote_final(event, observed_service_monotonic_ns=10)

    assert replay.action is AssemblyAction.DUPLICATE
    assert replay.question == first.question

    with pytest.raises(ValueError, match="conflicting remote final replay"):
        subject.observe_remote_final(
            event.model_copy(update={"text": "冲突文本"}),
            observed_service_monotonic_ns=20,
        )


def test_span_boundary_is_inclusive_at_thirty_seconds() -> None:
    span_subject = assembler()
    span_subject.observe_remote_final(
        segment(1, "first", start_ms=0, end_ms=100),
        observed_service_monotonic_ns=0,
    )
    span_update = span_subject.observe_remote_final(
        segment(2, "second", start_ms=500, end_ms=30_000),
        observed_service_monotonic_ns=1,
    )

    assert span_update.action is AssemblyAction.APPENDED
    assert span_update.question.assembly_id == "assembly-1"


def test_span_and_token_bounds_fail_safe_to_a_new_question() -> None:
    span_subject = assembler()
    span_subject.observe_remote_final(
        segment(1, "first", start_ms=0, end_ms=100),
        observed_service_monotonic_ns=0,
    )
    span_update = span_subject.observe_remote_final(
        segment(2, "second", start_ms=500, end_ms=30_001),
        observed_service_monotonic_ns=1,
    )
    assert span_update.reason_code == SealReason.MAX_SPAN.value

    token_subject = assembler(QuestionAssemblyConfig(max_question_tokens=64))
    token_subject.observe_remote_final(
        segment(1, " ".join(f"one{i}" for i in range(40)), start_ms=0, end_ms=1_000),
        observed_service_monotonic_ns=0,
    )
    token_update = token_subject.observe_remote_final(
        segment(2, " ".join(f"two{i}" for i in range(30)), start_ms=1_200, end_ms=2_000),
        observed_service_monotonic_ns=1,
    )
    assert token_update.reason_code == SealReason.MAX_TOKENS.value


def test_config_rejects_a_span_above_the_thirty_second_hard_cap() -> None:
    with pytest.raises(ValueError, match="span bound"):
        QuestionAssemblyConfig(max_span_ms=30_001)


def test_mark_generating_and_timeout_seal_require_the_exact_revision() -> None:
    subject = assembler()
    update = subject.observe_remote_final(
        segment(1, "question", start_ms=0, end_ms=1_000),
        observed_service_monotonic_ns=500,
    )

    assert subject.mark_generating(update.question.assembly_id, 2) is None
    generating = subject.mark_generating(update.question.assembly_id, 1)
    assert generating is not None
    assert generating.state is AssemblyState.GENERATING
    assert subject.continuation_deadline_ns(generating) == 1_800_000_500
    assert (
        subject.seal_if_current(
            generating.assembly_id,
            2,
            SealReason.CONTINUATION_TIMEOUT,
        )
        is None
    )
    sealed = subject.seal_if_current(
        generating.assembly_id,
        1,
        SealReason.CONTINUATION_TIMEOUT,
    )
    assert sealed is not None
    assert sealed.state is AssemblyState.SEALED
