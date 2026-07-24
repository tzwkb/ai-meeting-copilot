import pytest

from copilot_service.domain.models import AudioChannel
from copilot_service.speech.trigger_filter import TriggerFilter
from tests.factories import me_final, remote_final, remote_partial


@pytest.mark.parametrize(
    "text",
    [
        "",
        "uh",
        "hello",
        "hello there",
        "你好！",
        "you",
        "You.",
        "YOU",
        "Shh.",
        "shhhhh!",
        "Aww.",
        "Mm-hmm.",
        "Okay.",
        "Thank you.",
        "Thanks!",
        "谢谢。",
        "Yeah.",
        "嘘",
        "嘘嘘……",
        "嗯嗯嗯",
        "嗯哼",
        "咳咳",
        "对对对",
        "嗯，啊，就是，那个，呢",
        "uh, um, you know, hmm",
        "好，好的，对，收到，okay，yeah",
        "uh um okay yeah deadline",
        "嗯嗯嗯嗯嗯嗯嗯嗯 group rank",
    ],
)
def test_pure_noise_or_greeting_does_not_trigger(text: str) -> None:
    filter_ = TriggerFilter()
    assert not filter_.should_generate(remote_final(text=text))
    assert not filter_.should_interrupt(remote_partial(text=text))


@pytest.mark.parametrize(
    "text",
    [
        "Can you explain the threshold?",
        "Why?",
        "The German deadline moved to Thursday",
        "SSH key",
        "嗯，我想问 group rank 怎么用",
        "对吗",
        "可以吗",
    ],
)
def test_meaningful_question_or_statement_still_triggers(text: str) -> None:
    filter_ = TriggerFilter()
    assert filter_.should_generate(remote_final(text=text))
    assert filter_.should_interrupt(remote_partial(text=text))


def test_greeting_prefix_does_not_hide_real_content() -> None:
    assert TriggerFilter().should_generate(remote_final(text="Hello, what is the deadline?"))


def test_only_remote_final_can_trigger() -> None:
    filter_ = TriggerFilter()
    assert not filter_.should_generate(remote_partial(text="What is the deadline"))
    assert filter_.should_interrupt(remote_partial(text="What is the deadline"))
    assert me_final().channel is AudioChannel.ME
    assert not filter_.should_generate(me_final(text="What is the deadline"))
    assert not filter_.should_interrupt(me_final(text="What is the deadline"))
    assert not filter_.should_generate(remote_final(text="What is the deadline"), no_trigger=True)
    assert not filter_.should_interrupt(
        remote_partial(text="What is the deadline"),
        no_trigger=True,
    )
