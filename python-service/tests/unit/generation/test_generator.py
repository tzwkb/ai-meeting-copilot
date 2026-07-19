from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Mapping, Sequence

import pytest

from copilot_service.generation.generator import AnswerGenerator
from copilot_service.generation.prompt import InputTooLong
from copilot_service.providers.openai_compatible import ProviderStreamError
from tests.unit.generation.helpers import make_request


class Cancellation:
    cancelled = False


class ScriptedLLM:
    def __init__(self, chunks: Sequence[str], delay: float = 0.0) -> None:
        self.chunks = chunks
        self.delay = delay
        self.calls = 0

    async def stream_answer(
        self, _messages: Sequence[Mapping[str, str]], cancellation: Cancellation
    ) -> AsyncIterator[str]:
        self.calls += 1
        for chunk in self.chunks:
            if self.delay:
                await asyncio.sleep(self.delay)
            if cancellation.cancelled:
                return
            yield chunk


class RetryThenSentenceLLM:
    def __init__(self, failure_code: str) -> None:
        self.failure_code = failure_code
        self.calls = 0

    async def stream_answer(
        self, _messages: Sequence[Mapping[str, str]], _cancellation: Cancellation
    ) -> AsyncIterator[str]:
        self.calls += 1
        if self.calls == 1:
            raise ProviderStreamError(self.failure_code)
        yield "Ship Thursday [S1]."


class AlwaysFailingLLM:
    def __init__(self, failure_code: str) -> None:
        self.failure_code = failure_code
        self.calls = 0

    async def stream_answer(
        self, _messages: Sequence[Mapping[str, str]], _cancellation: Cancellation
    ) -> AsyncIterator[str]:
        self.calls += 1
        raise ProviderStreamError(self.failure_code)
        yield ""


class IncompleteThenSentenceLLM:
    def __init__(self) -> None:
        self.calls = 0

    async def stream_answer(
        self, _messages: Sequence[Mapping[str, str]], _cancellation: Cancellation
    ) -> AsyncIterator[str]:
        self.calls += 1
        if self.calls == 1:
            yield "unfinished response"
            return
        yield "Ship Thursday [S1]."


class AlwaysIncompleteLLM:
    def __init__(self) -> None:
        self.calls = 0

    async def stream_answer(
        self, _messages: Sequence[Mapping[str, str]], _cancellation: Cancellation
    ) -> AsyncIterator[str]:
        self.calls += 1
        yield "Ship Thursday [S1]"


class BlockingAttemptsLLM:
    def __init__(self) -> None:
        self.calls = 0
        self.started = asyncio.Event()

    async def stream_answer(
        self, _messages: Sequence[Mapping[str, str]], _cancellation: Cancellation
    ) -> AsyncIterator[str]:
        self.calls += 1
        self.started.set()
        await asyncio.Event().wait()
        yield ""


class BlockingCloseStream:
    def __init__(self) -> None:
        self.close_active = False
        self.close_cancelled = False

    def __aiter__(self) -> BlockingCloseStream:
        return self

    async def __anext__(self) -> str:
        await asyncio.Event().wait()
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.close_active = True
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.close_cancelled = True
            raise
        finally:
            self.close_active = False


class BlockingCloseLLM:
    def __init__(self, stream: AsyncIterator[str]) -> None:
        self.stream = stream

    def stream_answer(
        self,
        _messages: Sequence[Mapping[str, str]],
        _cancellation: Cancellation,
    ) -> AsyncIterator[str]:
        return self.stream


class CancellationResistantFailingCloseStream(BlockingCloseStream):
    def __init__(self) -> None:
        super().__init__()
        self.close_finished = asyncio.Event()

    async def aclose(self) -> None:
        self.close_active = True
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.close_cancelled = True
            await asyncio.sleep(0.25)
            raise RuntimeError("close failed after cancellation")
        finally:
            self.close_active = False
            self.close_finished.set()


class BlockingSynchronousCloseStream:
    def __init__(self) -> None:
        self.close_started = threading.Event()
        self.close_release = threading.Event()
        self.close_finished = threading.Event()

    def __aiter__(self) -> BlockingSynchronousCloseStream:
        return self

    async def __anext__(self) -> str:
        await asyncio.Event().wait()
        raise StopAsyncIteration

    def aclose(self) -> None:
        self.close_started.set()
        try:
            self.close_release.wait()
        finally:
            self.close_finished.set()


class CancellationResistantNextStream:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.release = asyncio.Event()

    def __aiter__(self) -> CancellationResistantNextStream:
        return self

    async def __anext__(self) -> str:
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            await self.release.wait()
        raise StopAsyncIteration


class SelfCancellingStream:
    def __aiter__(self) -> SelfCancellingStream:
        return self

    async def __anext__(self) -> str:
        raise asyncio.CancelledError


@pytest.mark.asyncio
async def test_generator_yields_only_complete_sentences_and_removes_unknown_ids() -> None:
    provider = ScriptedLLM(("Ship", " Thursday [S1] [S9]. Half"))
    generator = AnswerGenerator(provider)
    events = [event async for event in generator.stream(make_request(), Cancellation())]
    assert events[0].type == "delta"
    assert events[0].text == "Ship Thursday [S1]."
    assert events[-1].type == "final"
    assert "Half" not in events[-1].text
    assert events[-1].knowledge_source_ids == ("S1",)
    assert events[-1].generation_origin == "cloud_grounded"
    assert events[-1].llm_attempted is True
    assert events[-1].llm_succeeded is True
    assert provider.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_code",
    (
        "timeout",
        "network_error",
        "invalid_sse",
        "http_408",
        "http_409",
        "http_425",
        "http_429",
        "http_500",
        "http_599",
    ),
)
async def test_retryable_first_attempt_failure_can_use_second_attempt(
    failure_code: str,
) -> None:
    provider = RetryThenSentenceLLM(failure_code)
    generator = AnswerGenerator(
        provider,
        first_sentence_deadline_seconds=0.05,
        total_deadline_seconds=0.1,
        maximum_first_sentence_attempts=2,
    )

    result = await generator.generate(make_request(), Cancellation())

    assert result is not None
    assert result.text == "Ship Thursday [S1]."
    assert result.generation_origin == "cloud_grounded"
    assert provider.calls == 2


@pytest.mark.asyncio
async def test_incomplete_first_stream_can_retry_without_reusing_partial_text() -> None:
    provider = IncompleteThenSentenceLLM()
    generator = AnswerGenerator(
        provider,
        first_sentence_deadline_seconds=0.05,
        total_deadline_seconds=0.1,
        maximum_first_sentence_attempts=2,
    )

    result = await generator.generate(make_request(), Cancellation())

    assert result is not None
    assert result.text == "Ship Thursday [S1]."
    assert "unfinished" not in result.text
    assert provider.calls == 2


@pytest.mark.asyncio
async def test_last_quick_attempt_can_complete_naturally_ended_text() -> None:
    provider = AlwaysIncompleteLLM()
    generator = AnswerGenerator(
        provider,
        first_sentence_deadline_seconds=0.05,
        total_deadline_seconds=0.2,
        maximum_first_sentence_attempts=3,
    )

    result = await generator.generate(make_request(), Cancellation())

    assert result is not None
    assert result.text == "Ship Thursday [S1]."
    assert result.generation_origin == "cloud_grounded"
    assert result.llm_attempted is True
    assert result.llm_succeeded is True
    assert provider.calls == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_code",
    ("http_401", "http_403", "http_404", "credential_unavailable"),
)
async def test_non_retryable_first_attempt_failure_is_not_retried(
    failure_code: str,
) -> None:
    provider = AlwaysFailingLLM(failure_code)
    generator = AnswerGenerator(
        provider,
        first_sentence_deadline_seconds=0.05,
        total_deadline_seconds=0.1,
        maximum_first_sentence_attempts=2,
    )

    result = await generator.generate(make_request(), Cancellation())

    assert result is not None
    assert result.generation_origin == "local_grounding_fallback"
    assert provider.calls == 1


@pytest.mark.asyncio
async def test_retry_attempt_shares_original_absolute_total_deadline() -> None:
    provider = BlockingAttemptsLLM()
    generator = AnswerGenerator(
        provider,
        first_sentence_deadline_seconds=0.1,
        total_deadline_seconds=0.18,
        maximum_first_sentence_attempts=2,
    )
    loop = asyncio.get_running_loop()
    started = loop.time()

    result = await generator.generate(make_request(), Cancellation())
    elapsed = loop.time() - started

    assert result is not None
    assert result.status == "first_sentence_timeout"
    assert provider.calls == 2
    assert elapsed < 0.24


@pytest.mark.asyncio
async def test_task_cancellation_stops_before_retry_and_keeps_close_bounded() -> None:
    provider = BlockingAttemptsLLM()
    generator = AnswerGenerator(
        provider,
        first_sentence_deadline_seconds=1.0,
        total_deadline_seconds=2.0,
        maximum_first_sentence_attempts=2,
    )
    task = asyncio.create_task(generator.generate(make_request(), Cancellation()))
    await provider.started.wait()

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=0.2)
    assert provider.calls == 1


@pytest.mark.asyncio
async def test_provider_child_cancellation_uses_fallback_when_request_is_current() -> None:
    generator = AnswerGenerator(
        BlockingCloseLLM(SelfCancellingStream()),
        first_sentence_deadline_seconds=0.05,
        total_deadline_seconds=0.1,
        maximum_first_sentence_attempts=2,
    )

    result = await generator.generate(make_request("Ship Thursday."), Cancellation())

    assert result is not None
    assert result.status == "cloud_unavailable"
    assert result.generation_origin == "local_grounding_fallback"
    assert result.llm_attempted is True
    assert result.llm_succeeded is False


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
    assert result.generation_origin == "local_grounding_fallback"
    assert result.llm_attempted is True
    assert result.llm_succeeded is False


@pytest.mark.asyncio
async def test_input_too_long_fallback_never_enters_provider_iteration() -> None:
    class TooLongAssembler:
        def build(self, _request):
            raise InputTooLong

    provider = ScriptedLLM(("must not run.",))
    generator = AnswerGenerator(provider, assembler=TooLongAssembler())

    result = await generator.generate(make_request("Ship Thursday."), Cancellation())

    assert result is not None
    assert result.status == "input_too_long"
    assert result.generation_origin == "local_input_fallback"
    assert result.llm_attempted is False
    assert result.llm_succeeded is False
    assert provider.calls == 0


@pytest.mark.asyncio
async def test_cancellation_resistant_provider_next_cannot_break_first_deadline() -> None:
    stream = CancellationResistantNextStream()
    generator = AnswerGenerator(
        BlockingCloseLLM(stream),
        first_sentence_deadline_seconds=0.01,
        total_deadline_seconds=0.1,
    )
    task = asyncio.create_task(
        generator.generate(make_request("Ship Thursday."), Cancellation())
    )
    await stream.started.wait()
    await asyncio.sleep(0.08)
    try:
        assert task.done()
    finally:
        stream.release.set()
        result = await asyncio.wait_for(task, timeout=0.2)

    assert result is not None
    assert result.status == "first_sentence_timeout"
    assert result.generation_origin == "local_grounding_fallback"
    assert result.llm_attempted is True
    assert result.llm_succeeded is False
    assert stream.cancelled.is_set()


@pytest.mark.asyncio
async def test_blocked_stream_close_cannot_delay_first_sentence_fallback() -> None:
    stream = BlockingCloseStream()
    generator = AnswerGenerator(
        BlockingCloseLLM(stream),
        first_sentence_deadline_seconds=0.01,
        total_deadline_seconds=0.1,
    )

    result = await asyncio.wait_for(
        generator.generate(make_request("Ship Thursday."), Cancellation()),
        timeout=0.25,
    )

    assert result is not None
    assert result.status == "first_sentence_timeout"
    assert result.text == "Ship Thursday. [S1]"
    assert stream.close_cancelled
    assert not stream.close_active


@pytest.mark.asyncio
async def test_cancellation_resistant_close_cannot_delay_or_leak_exception() -> None:
    stream = CancellationResistantFailingCloseStream()
    generator = AnswerGenerator(
        BlockingCloseLLM(stream),
        first_sentence_deadline_seconds=0.01,
        total_deadline_seconds=0.1,
    )
    loop = asyncio.get_running_loop()
    unhandled: list[dict[str, object]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))
    started = loop.time()
    try:
        result = await generator.generate(make_request("Ship Thursday."), Cancellation())
        elapsed = loop.time() - started
        await asyncio.wait_for(stream.close_finished.wait(), timeout=0.5)
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous_handler)

    assert result is not None
    assert result.status == "first_sentence_timeout"
    assert elapsed < 0.15
    assert stream.close_cancelled
    assert not stream.close_active
    assert unhandled == []


@pytest.mark.asyncio
async def test_synchronous_close_is_skipped_without_leaking_executor_thread() -> None:
    stream = BlockingSynchronousCloseStream()
    generator = AnswerGenerator(
        BlockingCloseLLM(stream),
        first_sentence_deadline_seconds=0.01,
        total_deadline_seconds=0.1,
    )
    loop = asyncio.get_running_loop()
    started = loop.time()

    try:
        result = await generator.generate(make_request("Ship Thursday."), Cancellation())
        elapsed = loop.time() - started
        await asyncio.sleep(0.05)
    finally:
        stream.close_release.set()
        if stream.close_started.is_set():
            assert await asyncio.to_thread(stream.close_finished.wait, 0.5)

    assert result is not None
    assert result.status == "first_sentence_timeout"
    assert elapsed < 0.15
    assert not stream.close_started.is_set()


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
