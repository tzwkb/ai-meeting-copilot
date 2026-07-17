from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence

import pytest

from copilot_service.generation.generator import AnswerGenerator
from tests.unit.generation.helpers import make_request


class Cancellation:
    cancelled = False


class ScriptedLLM:
    def __init__(self, chunks: Sequence[str], delay: float = 0.0) -> None:
        self.chunks = chunks
        self.delay = delay

    async def stream_answer(
        self, _messages: Sequence[Mapping[str, str]], cancellation: Cancellation
    ) -> AsyncIterator[str]:
        for chunk in self.chunks:
            if self.delay:
                await asyncio.sleep(self.delay)
            if cancellation.cancelled:
                return
            yield chunk


@pytest.mark.asyncio
async def test_generator_yields_only_complete_sentences_and_removes_unknown_ids() -> None:
    generator = AnswerGenerator(ScriptedLLM(("Ship", " Thursday [S1] [S9]. Half")))
    events = [event async for event in generator.stream(make_request(), Cancellation())]
    assert events[0].type == "delta"
    assert events[0].text == "Ship Thursday [S1]."
    assert events[-1].type == "final"
    assert "Half" not in events[-1].text
    assert events[-1].knowledge_source_ids == ("S1",)


@pytest.mark.asyncio
async def test_first_sentence_timeout_uses_trusted_extractive_fallback() -> None:
    generator = AnswerGenerator(
        ScriptedLLM(("unfinished",), delay=0.05),
        first_sentence_deadline_seconds=0.01,
        total_deadline_seconds=0.1,
    )
    result = await generator.generate(make_request("Ship Thursday."), Cancellation())
    assert result is not None
    assert result.degraded
    assert result.status == "first_sentence_timeout"
    assert result.text == "Ship Thursday. [S1]"


@pytest.mark.asyncio
async def test_cancellation_suppresses_late_and_final_output() -> None:
    cancellation = Cancellation()

    class LateLLM(ScriptedLLM):
        async def stream_answer(self, messages, token):
            yield "First answer."
            cancellation.cancelled = True
            await asyncio.sleep(0)
            yield "Late answer."

    generator = AnswerGenerator(LateLLM(()))
    events = [event async for event in generator.stream(make_request(), cancellation)]
    assert [event.text for event in events] == ["First answer."]
