import pytest

from copilot_service.domain.models import AudioChannel
from copilot_service.speech.trigger_filter import TriggerFilter
from tests.factories import me_final, remote_final, remote_partial


@pytest.mark.parametrize(
    "text",
    ["", "uh", "hello", "hello there", "你好！", "you", "You.", "YOU"],
)
def test_pure_noise_or_greeting_does_not_trigger(text: str) -> None:
    assert not TriggerFilter().should_generate(remote_final(text=text))


@pytest.mark.parametrize(
    "text",
    ["Can you explain the threshold?", "Why?", "The German deadline moved to Thursday"],
)
def test_meaningful_question_or_statement_still_triggers(text: str) -> None:
    assert TriggerFilter().should_generate(remote_final(text=text))


def test_greeting_prefix_does_not_hide_real_content() -> None:
    assert TriggerFilter().should_generate(remote_final(text="Hello, what is the deadline?"))


def test_only_remote_final_can_trigger() -> None:
    filter_ = TriggerFilter()
    assert not filter_.should_generate(remote_partial(text="What is the deadline"))
    assert me_final().channel is AudioChannel.ME
    assert not filter_.should_generate(me_final(text="What is the deadline"))
    assert not filter_.should_generate(remote_final(text="What is the deadline"), no_trigger=True)
