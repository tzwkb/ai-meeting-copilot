from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import replace

import pytest

from copilot_service.generation.generator import AnswerGenerator
from copilot_service.generation.prompt import InputTooLong
from copilot_service.providers.openai_compatible import ProviderStreamError
from tests.unit.generation.helpers import make_request, make_source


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


class SentenceThenFailureLLM:
    def __init__(self, failure_code: str) -> None:
        self.failure_code = failure_code
        self.calls = 0

    async def stream_answer(
        self, _messages: Sequence[Mapping[str, str]], _cancellation: Cancellation
    ) -> AsyncIterator[str]:
        self.calls += 1
        yield "Ship Thursday [S1]. "
        yield "unfinished tail"
        raise ProviderStreamError(self.failure_code)


class SentenceThenPlainFailureLLM:
    def __init__(self) -> None:
        self.calls = 0

    async def stream_answer(
        self, _messages: Sequence[Mapping[str, str]], _cancellation: Cancellation
    ) -> AsyncIterator[str]:
        self.calls += 1
        yield "Ship Thursday [S1]. "
        raise RuntimeError("provider failed")


class PostSentenceCitationThenFailureLLM:
    async def stream_answer(
        self, _messages: Sequence[Mapping[str, str]], _cancellation: Cancellation
    ) -> AsyncIterator[str]:
        yield "Ship Thursday."
        yield " [S1]"
        raise ProviderStreamError("network_error")


class VerdictCitationThenFailureLLM:
    async def stream_answer(
        self, _messages: Sequence[Mapping[str, str]], _cancellation: Cancellation
    ) -> AsyncIterator[str]:
        yield "Yes. [S1]"
        raise ProviderStreamError("network_error")


class EnglishSentenceThenFailureLLM:
    async def stream_answer(
        self, _messages: Sequence[Mapping[str, str]], _cancellation: Cancellation
    ) -> AsyncIterator[str]:
        yield "Ship Thursday."
        raise ProviderStreamError("network_error")


class GatedPostSentenceCitationLLM:
    def __init__(self) -> None:
        self.release_citation = asyncio.Event()

    async def stream_answer(
        self, _messages: Sequence[Mapping[str, str]], _cancellation: Cancellation
    ) -> AsyncIterator[str]:
        yield "周四发货。"
        await self.release_citation.wait()
        yield " [S1]"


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


class PrefixThenRetryableFailureLLM:
    def __init__(self) -> None:
        self.calls = 0

    async def stream_answer(
        self, _messages: Sequence[Mapping[str, str]], _cancellation: Cancellation
    ) -> AsyncIterator[str]:
        self.calls += 1
        if self.calls == 1:
            yield "The release date should be Friday "
            raise ProviderStreamError("network_error")
        yield "The release date should be Monday."


class MarkdownPrefixThenDelayedSentenceLLM:
    def __init__(self) -> None:
        self.release = asyncio.Event()

    async def stream_answer(
        self, _messages: Sequence[Mapping[str, str]], _cancellation: Cancellation
    ) -> AsyncIterator[str]:
        yield "`rank(x)` compares a stock with all other stocks "
        await self.release.wait()
        yield "on the same day."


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


class CitationTailBlockingStream:
    def __init__(self) -> None:
        self.tail_started = asyncio.Event()
        self.tail_cancelled = asyncio.Event()
        self._sent_body = False

    def __aiter__(self) -> CitationTailBlockingStream:
        return self

    async def __anext__(self) -> str:
        if not self._sent_body:
            self._sent_body = True
            return "Ship Thursday."
        self.tail_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.tail_cancelled.set()
            raise
        raise StopAsyncIteration

    async def aclose(self) -> None:
        return None


class CancellationResistantCitationTailStream:
    def __init__(self) -> None:
        self.tail_started = asyncio.Event()
        self.tail_cancelled = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = asyncio.Event()
        self._sent_body = False
        self._running = False

    def __aiter__(self) -> CancellationResistantCitationTailStream:
        return self

    async def __anext__(self) -> str:
        if not self._sent_body:
            self._sent_body = True
            return "Ship Thursday."
        self.tail_started.set()
        self._running = True
        try:
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.tail_cancelled.set()
                await self.release.wait()
            raise RuntimeError("tail failed after cancellation")
        finally:
            self._running = False

    async def aclose(self) -> None:
        if self._running:
            raise RuntimeError("async generator already running")
        self.closed.set()


class SelfCancellingCitationTailStream:
    def __init__(self) -> None:
        self._sent_body = False

    def __aiter__(self) -> SelfCancellingCitationTailStream:
        return self

    async def __anext__(self) -> str:
        if not self._sent_body:
            self._sent_body = True
            return "Ship Thursday."
        raise asyncio.CancelledError

    async def aclose(self) -> None:
        return None


class CountingTailLLM(ScriptedLLM):
    def __init__(self, chunks: Sequence[str]) -> None:
        super().__init__(chunks)
        self.yielded_chunks = 0

    async def stream_answer(
        self, _messages: Sequence[Mapping[str, str]], cancellation: Cancellation
    ) -> AsyncIterator[str]:
        self.calls += 1
        for chunk in self.chunks:
            if cancellation.cancelled:
                return
            self.yielded_chunks += 1
            yield chunk


class SlowCitationTailStream:
    def __init__(self) -> None:
        self._sent_body = False
        self.tail_started = asyncio.Event()
        self.tail_cancelled = asyncio.Event()

    def __aiter__(self) -> SlowCitationTailStream:
        return self

    async def __anext__(self) -> str:
        if not self._sent_body:
            self._sent_body = True
            return "First answer. Second answer."
        self.tail_started.set()
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            self.tail_cancelled.set()
            raise
        return " Third answer."

    async def aclose(self) -> None:
        return None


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
async def test_generator_yields_one_readable_prefix_before_complete_sentence() -> None:
    provider = ScriptedLLM(("建议本周四先发布", "，并同步上线风险", " [S1]."))
    generator = AnswerGenerator(provider)

    events = [event async for event in generator.stream(make_request(), Cancellation())]

    assert [event.type for event in events] == ["delta", "delta", "final"]
    assert events[0].text == "建议本周四先发布…"
    assert events[0].status == "streaming_prefix"
    assert events[0].knowledge_source_ids == ()
    assert events[0].generation_origin == "cloud_streaming"
    assert events[0].llm_attempted is True
    assert events[0].llm_succeeded is False
    assert events[1].text == "建议本周四先发布，并同步上线风险 [S1]."
    assert events[1].status == "ok"
    assert events[-1].text == "建议本周四先发布，并同步上线风险 [S1]."


@pytest.mark.asyncio
async def test_streaming_prefix_hides_dangling_and_unknown_citations() -> None:
    provider = ScriptedLLM(
        (
            "Use the source backed threshold [S",
            "9] before submitting the alpha [S1].",
        )
    )
    generator = AnswerGenerator(provider)

    events = [event async for event in generator.stream(make_request(), Cancellation())]

    assert events[0].type == "delta"
    assert events[0].status == "streaming_prefix"
    assert events[0].text == "Use the source backed threshold…"
    assert "[" not in events[0].text
    assert events[0].knowledge_source_ids == ()
    assert events[-1].type == "final"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chunks",
    (
        ("The official Sharpe threshold is 1", ".25 [S1]."),
        ("The theoretical search space is 5", ",328."),
        ("The official threshold year is 202", "7."),
        ("The expected turnover cap is 5", "0%."),
        ("The calculated result is 74 ×", " 6."),
    ),
    ids=["decimal", "thousands", "year", "percent", "operator"],
)
async def test_streaming_prefix_waits_while_numeric_tail_can_continue(
    chunks: tuple[str, str],
) -> None:
    events = [
        event
        async for event in AnswerGenerator(ScriptedLLM(chunks)).stream(
            make_request(), Cancellation()
        )
    ]

    assert all(event.status != "streaming_prefix" for event in events)


@pytest.mark.asyncio
async def test_streaming_prefix_drops_a_possibly_partial_english_tail_word() -> None:
    events = [
        event
        async for event in AnswerGenerator(
            ScriptedLLM(("The release plan should shi", "p Friday."))
        ).stream(make_request(), Cancellation())
    ]

    prefix = next(event for event in events if event.status == "streaming_prefix")
    assert prefix.text == "The release plan should…"
    assert "shi" not in prefix.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_chunk",
    (
        "# The approved release plan ships this Friday",
        "- Ship Friday after final review",
        "**Ship Friday after final review",
    ),
    ids=["heading", "list", "emphasis"],
)
async def test_streaming_prefix_strips_harmless_markdown_for_a_fast_draft(
    first_chunk: str,
) -> None:
    events = [
        event
        async for event in AnswerGenerator(
            ScriptedLLM((first_chunk, " is approved."))
        ).stream(make_request(), Cancellation())
    ]

    prefix = next(event for event in events if event.status == "streaming_prefix")
    assert prefix.text in {
        "The approved release plan ships this…",
        "Ship Friday after final…",
    }
    assert not any(marker in prefix.text for marker in ("#", "- ", "**"))


@pytest.mark.asyncio
async def test_visible_markdown_prefix_keeps_first_attempt_alive_until_total_deadline() -> None:
    provider = MarkdownPrefixThenDelayedSentenceLLM()
    stream = AnswerGenerator(
        provider,
        first_sentence_deadline_seconds=0.01,
        total_deadline_seconds=0.2,
    ).stream(make_request(), Cancellation()).__aiter__()

    prefix = await asyncio.wait_for(anext(stream), timeout=0.05)
    assert prefix.text == "rank(x) compares a stock with all other stocks…"

    await asyncio.sleep(0.03)
    provider.release.set()
    remaining = [event async for event in stream]

    assert remaining[0].text == "`rank(x)` compares a stock with all other stocks on the same day."
    assert remaining[-1].type == "final"
    assert remaining[-1].generation_origin == "cloud_grounded"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_chunk",
    (
        "Use the source backed threshold [S1]",
        "Use the source backed threshold S1",
        "Use the source backed threshold 【S1】",
    ),
    ids=["bracketed", "bare", "fullwidth"],
)
async def test_streaming_prefix_truncates_at_the_first_citation_marker(
    first_chunk: str,
) -> None:
    events = [
        event
        async for event in AnswerGenerator(
            ScriptedLLM((first_chunk, " before submission."))
        ).stream(make_request(), Cancellation())
    ]

    prefix = next(event for event in events if event.status == "streaming_prefix")
    assert prefix.text == "Use the source backed threshold…"
    assert "S1" not in prefix.text
    assert "【" not in prefix.text


@pytest.mark.asyncio
async def test_streaming_prefix_is_bounded_without_splitting_the_visible_tail() -> None:
    long_chunk = " ".join(f"detail{index}" for index in range(100))
    events = [
        event
        async for event in AnswerGenerator(ScriptedLLM((long_chunk, "."))).stream(
            make_request(), Cancellation()
        )
    ]

    prefix = next(event for event in events if event.status == "streaming_prefix")
    assert len(prefix.text) <= 180
    assert prefix.text.endswith("…")
    assert not prefix.text.removesuffix("…").endswith("detai")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chunks", "expected"),
    (
        (("不一定。", "因为覆盖率也可能来自回填。"), "不一定，因为覆盖率也可能来自回填。"),
        (
            ("Not necessarily. ", "It depends on whether the data was backfilled."),
            "Not necessarily, it depends on whether the data was backfilled.",
        ),
        (("Yes. ", "The release can ship Friday."), "Yes, the release can ship Friday."),
    ),
)
async def test_short_verdict_waits_for_reason_before_first_delta(
    chunks: tuple[str, ...], expected: str
) -> None:
    generator = AnswerGenerator(ScriptedLLM(chunks), maximum_sentences=1)

    events = [event async for event in generator.stream(make_request(), Cancellation())]

    assert [event.text for event in events] == [expected, expected]
    assert [event.type for event in events] == ["delta", "final"]


@pytest.mark.asyncio
async def test_short_verdict_at_clean_eof_is_published_as_last_resort() -> None:
    generator = AnswerGenerator(ScriptedLLM(("不一定。",)), maximum_sentences=1)

    events = [event async for event in generator.stream(make_request(), Cancellation())]

    assert [event.text for event in events] == ["不一定。", "不一定。"]
    assert [event.type for event in events] == ["delta", "final"]


@pytest.mark.asyncio
async def test_merging_verdict_and_reason_moves_and_deduplicates_citations() -> None:
    request = replace(
        make_request(),
        sources=(make_source("Verdict evidence.", "S1"), make_source("Reason evidence.", "S2")),
    )
    result = await AnswerGenerator(
        ScriptedLLM(("Yes. [S1]", " Because it works. [S1] [S2]")),
        maximum_sentences=1,
    ).generate(request, Cancellation())

    assert result is not None
    assert result.text == "Yes, because it works [S1] [S2]."
    assert result.knowledge_source_ids == ("S1", "S2")


@pytest.mark.asyncio
async def test_short_factual_sentence_is_not_delayed_as_a_verdict() -> None:
    generator = AnswerGenerator(ScriptedLLM(("周五发货。下一步确认物流。",)), maximum_sentences=1)

    events = [event async for event in generator.stream(make_request(), Cancellation())]

    assert [event.text for event in events] == ["周五发货。", "周五发货。"]
    assert [event.type for event in events] == ["delta", "final"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_code", ("network_error", "output_truncated", "cloud_unavailable"))
async def test_complete_sentence_survives_later_stream_failure_without_retry(
    failure_code: str,
) -> None:
    provider = SentenceThenFailureLLM(failure_code)
    generator = AnswerGenerator(
        provider,
        maximum_first_sentence_attempts=2,
    )

    events = [event async for event in generator.stream(make_request(), Cancellation())]

    assert [event.text for event in events] == [
        "Ship Thursday [S1].",
        "Ship Thursday [S1].",
    ]
    assert events[-1].type == "final"
    assert events[-1].status == failure_code
    assert events[-1].generation_origin == "cloud_grounded"
    assert events[-1].degraded is False
    assert events[-1].llm_succeeded is True
    assert provider.calls == 1


@pytest.mark.asyncio
async def test_complete_sentence_survives_plain_provider_exception_with_error_status() -> None:
    provider = SentenceThenPlainFailureLLM()
    generator = AnswerGenerator(provider, maximum_first_sentence_attempts=2)

    result = await generator.generate(make_request(), Cancellation())

    assert result is not None
    assert result.text == "Ship Thursday [S1]."
    assert result.status == "cloud_unavailable"
    assert result.generation_origin == "cloud_grounded"
    assert provider.calls == 1


@pytest.mark.asyncio
async def test_english_sentence_is_preserved_when_next_provider_read_fails() -> None:
    result = await AnswerGenerator(EnglishSentenceThenFailureLLM()).generate(
        make_request(), Cancellation()
    )

    assert result is not None
    assert result.text == "Ship Thursday."
    assert result.status == "network_error"
    assert result.generation_origin == "cloud_grounded"


@pytest.mark.asyncio
async def test_clean_eof_after_complete_sentence_has_ok_final_status() -> None:
    generator = AnswerGenerator(ScriptedLLM(("Ship Thursday [S1].",)))

    events = [event async for event in generator.stream(make_request(), Cancellation())]

    assert events[-1].type == "final"
    assert events[-1].status == "ok"


@pytest.mark.asyncio
async def test_reaching_sentence_limit_has_ok_final_status() -> None:
    generator = AnswerGenerator(
        ScriptedLLM(("First answer. Second answer. Third answer.",)),
        maximum_sentences=2,
    )

    events = [event async for event in generator.stream(make_request(), Cancellation())]

    assert events[-1].type == "final"
    assert events[-1].text == "First answer. Second answer."
    assert events[-1].status == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chunks", "expected"),
    (
        (
            (
                "Delay 1 Sharpe should be > 1.",
                "25 and self-correlation should be < 0.",
                "7.",
            ),
            "Delay 1 Sharpe should be > 1.25 and self-correlation should be < 0.7.",
        ),
        (
            ("Use `ts_std_dev(datafield, N)!", "= 0` to compare coverage."),
            "Use `ts_std_dev(datafield, N)!= 0` to compare coverage.",
        ),
    ),
)
async def test_generator_preserves_tokens_split_at_ambiguous_punctuation(
    chunks: tuple[str, ...], expected: str
) -> None:
    generator = AnswerGenerator(ScriptedLLM(chunks))

    events = [event async for event in generator.stream(make_request(), Cancellation())]

    assert [event.text for event in events] == [expected, expected]


@pytest.mark.asyncio
async def test_generator_rejects_citation_only_output_after_sanitization() -> None:
    provider = ScriptedLLM(("[S9] [M4].",))
    generator = AnswerGenerator(provider)

    result = await generator.generate(
        replace(make_request(), sources=()),
        Cancellation(),
    )

    assert result is not None
    assert result.text != "."
    assert result.knowledge_source_ids == ()
    assert result.degraded is True
    assert result.llm_succeeded is False


@pytest.mark.asyncio
async def test_post_sentence_citation_in_same_chunk_is_kept_in_final() -> None:
    generator = AnswerGenerator(ScriptedLLM(("Ship Thursday. [S1]",)))

    events = [event async for event in generator.stream(make_request(), Cancellation())]

    assert events[0].type == "delta"
    assert events[-1].type == "final"
    assert events[-1].text == "Ship Thursday [S1]."
    assert events[-1].knowledge_source_ids == ("S1",)


@pytest.mark.asyncio
async def test_post_sentence_citation_in_later_chunk_does_not_delay_first_delta() -> None:
    provider = GatedPostSentenceCitationLLM()
    stream = AnswerGenerator(provider).stream(make_request(), Cancellation()).__aiter__()

    first = await asyncio.wait_for(anext(stream), timeout=0.1)

    assert first.type == "delta"
    assert first.text == "周四发货。"
    assert first.knowledge_source_ids == ()

    provider.release_citation.set()
    remaining = [event async for event in stream]

    assert remaining[-1].type == "final"
    assert remaining[-1].text == "周四发货 [S1]。"
    assert remaining[-1].knowledge_source_ids == ("S1",)


@pytest.mark.asyncio
async def test_post_sentence_citations_are_associated_with_their_own_sentences() -> None:
    request = replace(
        make_request(),
        sources=(make_source("First evidence.", "S1"), make_source("Second evidence.", "S2")),
    )
    generator = AnswerGenerator(ScriptedLLM(("First answer. [S1] Second answer. [S2]",)))

    result = await generator.generate(request, Cancellation())

    assert result is not None
    assert result.text == "First answer [S1]. Second answer [S2]."
    assert result.knowledge_source_ids == ("S1", "S2")


@pytest.mark.asyncio
async def test_default_sentence_budget_keeps_concrete_implementation_details() -> None:
    result = await AnswerGenerator(
        ScriptedLLM(
            (
                "Use `ts_rank(close, 60)` for the time-series transform. "
                "Change decay from 4 to 8. "
                "Filter MATRIX fields by region, universe, and coverage. "
                "Keep the change only if the platform checks improve.",
            )
        )
    ).generate(make_request(), Cancellation())

    assert result is not None
    assert result.text == (
        "Use `ts_rank(close, 60)` for the time-series transform. "
        "Change decay from 4 to 8. "
        "Filter MATRIX fields by region, universe, and coverage. "
        "Keep the change only if the platform checks improve."
    )


@pytest.mark.asyncio
async def test_citation_after_empty_intermediate_sentence_does_not_attach_backwards() -> None:
    request = replace(
        make_request(),
        sources=(make_source("First evidence.", "S1"), make_source("Other evidence.", "S2")),
    )
    result = await AnswerGenerator(
        ScriptedLLM(("First answer. [S1] 。 [S2] Second answer.",))
    ).generate(request, Cancellation())

    assert result is not None
    assert result.text == "First answer [S1]. Second answer."
    assert result.knowledge_source_ids == ("S1",)


@pytest.mark.asyncio
async def test_sentence_limit_reads_only_a_bounded_citation_tail() -> None:
    generator = AnswerGenerator(
        ScriptedLLM(("First answer. Second answer.", " [S1] Third answer.")),
        maximum_sentences=2,
    )

    result = await generator.generate(make_request(), Cancellation())

    assert result is not None
    assert result.text == "First answer. Second answer [S1]."
    assert "Third" not in result.text


@pytest.mark.asyncio
async def test_sentence_limit_accepts_at_most_four_tail_chunks_and_rejects_third_body() -> None:
    provider = CountingTailLLM(
        ("First answer. Second answer.", " ", "[", "S1", "]", " Third answer.")
    )
    result = await AnswerGenerator(provider, maximum_sentences=2).generate(
        make_request(), Cancellation()
    )

    assert result is not None
    assert result.text == "First answer. Second answer [S1]."
    assert provider.yielded_chunks == 5
    assert "Third" not in result.text


@pytest.mark.asyncio
async def test_sentence_limit_reads_at_most_128_tail_characters() -> None:
    provider = CountingTailLLM(("First answer. Second answer.", " " * 128, " Third answer."))
    result = await AnswerGenerator(provider, maximum_sentences=2).generate(
        make_request(), Cancellation()
    )

    assert result is not None
    assert result.text == "First answer. Second answer."
    assert provider.yielded_chunks == 2
    assert "Third" not in result.text


@pytest.mark.asyncio
async def test_sentence_limit_stops_waiting_for_citation_tail_after_50ms() -> None:
    provider_stream = SlowCitationTailStream()
    generator = AnswerGenerator(
        BlockingCloseLLM(provider_stream), maximum_sentences=2, total_deadline_seconds=1.0
    )
    loop = asyncio.get_running_loop()
    started = loop.time()

    result = await generator.generate(make_request(), Cancellation())
    elapsed = loop.time() - started

    assert result is not None
    assert result.text == "First answer. Second answer."
    assert elapsed < 0.15
    assert provider_stream.tail_started.is_set()
    assert provider_stream.tail_cancelled.is_set()


@pytest.mark.asyncio
async def test_sources_do_not_create_a_citation_without_a_raw_stream_id() -> None:
    result = await AnswerGenerator(ScriptedLLM(("Ship Thursday.",))).generate(
        make_request(), Cancellation()
    )

    assert result is not None
    assert result.text == "Ship Thursday."
    assert result.knowledge_source_ids == ()


@pytest.mark.asyncio
async def test_post_sentence_tail_removes_invalid_ids_and_preserves_technical_terms() -> None:
    generator = AnswerGenerator(ScriptedLLM(("Use [SQL] and [String] types. [S9] [M4] [S1foo]",)))

    result = await generator.generate(make_request(), Cancellation())

    assert result is not None
    assert result.text == "Use [SQL] and [String] types."
    assert result.knowledge_source_ids == ()
    assert result.meeting_ref_ids == ()


@pytest.mark.asyncio
async def test_network_failure_keeps_seen_post_sentence_citation_and_error_status() -> None:
    generator = AnswerGenerator(PostSentenceCitationThenFailureLLM(), maximum_sentences=1)

    result = await generator.generate(make_request(), Cancellation())

    assert result is not None
    assert result.text == "Ship Thursday [S1]."
    assert result.knowledge_source_ids == ("S1",)
    assert result.status == "network_error"


@pytest.mark.asyncio
async def test_network_failure_keeps_cited_short_verdict_as_last_resort() -> None:
    result = await AnswerGenerator(VerdictCitationThenFailureLLM(), maximum_sentences=1).generate(
        make_request(), Cancellation()
    )

    assert result is not None
    assert result.text == "Yes [S1]."
    assert result.knowledge_source_ids == ("S1",)
    assert result.status == "network_error"
    assert result.generation_origin == "cloud_grounded"


@pytest.mark.asyncio
async def test_long_complete_sentence_keeps_tail_citation_and_punctuation() -> None:
    sentence = " ".join([*(f"detail{index}" for index in range(65)), "tail-marker", "[S1]."])
    generator = AnswerGenerator(ScriptedLLM((sentence,)))

    result = await generator.generate(make_request(), Cancellation())

    assert result is not None
    assert result.text == sentence
    assert result.text.endswith("tail-marker [S1].")
    assert result.knowledge_source_ids == ("S1",)
    assert result.generation_origin == "cloud_grounded"
    assert result.degraded is False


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
async def test_visible_streaming_prefix_prevents_a_contradictory_silent_retry() -> None:
    provider = PrefixThenRetryableFailureLLM()
    generator = AnswerGenerator(
        provider,
        first_sentence_deadline_seconds=0.05,
        total_deadline_seconds=0.1,
        maximum_first_sentence_attempts=2,
    )

    events = [event async for event in generator.stream(make_request(), Cancellation())]

    assert provider.calls == 1
    assert events[0].text == "The release date should be Friday…"
    assert events[0].generation_origin == "cloud_streaming"
    assert events[-1].type == "final"
    assert events[-1].text == events[0].text
    assert events[-1].degraded is True
    assert events[-1].status == "generation_interrupted"
    assert events[-1].generation_origin == "local_grounding_fallback"
    assert events[-1].llm_attempted is True
    assert events[-1].llm_succeeded is False
    assert events[-1].knowledge_source_ids == ()
    assert events[-1].meeting_ref_ids == ()
    assert "Thursday" not in " ".join(event.text for event in events)
    assert "Monday" not in " ".join(event.text for event in events)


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
    task = asyncio.create_task(generator.generate(make_request("Ship Thursday."), Cancellation()))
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
            yield "First answer. "
            cancellation.cancelled = True
            await asyncio.sleep(0)
            yield "Late answer."

    generator = AnswerGenerator(LateLLM(()))
    events = [event async for event in generator.stream(make_request(), cancellation)]
    assert [event.text for event in events] == ["First answer."]


@pytest.mark.asyncio
async def test_cancelling_citation_tail_consumer_cleans_up_provider_task() -> None:
    provider_stream = CitationTailBlockingStream()
    stream = (
        AnswerGenerator(BlockingCloseLLM(provider_stream), maximum_sentences=1)
        .stream(make_request(), Cancellation())
        .__aiter__()
    )

    first = await anext(stream)
    assert first.text == "Ship Thursday."

    consumer = asyncio.create_task(anext(stream))
    await provider_stream.tail_started.wait()
    consumer.cancel()

    with pytest.raises(asyncio.CancelledError):
        await consumer
    await asyncio.sleep(0)

    assert provider_stream.tail_cancelled.is_set()


@pytest.mark.asyncio
async def test_cancelling_resistant_tail_is_closed_after_it_finishes() -> None:
    provider_stream = CancellationResistantCitationTailStream()
    stream = (
        AnswerGenerator(BlockingCloseLLM(provider_stream), maximum_sentences=1)
        .stream(make_request(), Cancellation())
        .__aiter__()
    )
    loop = asyncio.get_running_loop()
    unhandled: list[dict[str, object]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))

    try:
        assert (await anext(stream)).text == "Ship Thursday."
        consumer = asyncio.create_task(anext(stream))
        await provider_stream.tail_started.wait()
        consumer.cancel()

        with pytest.raises(asyncio.CancelledError):
            await consumer
        assert provider_stream.tail_cancelled.is_set()

        provider_stream.release.set()
        await asyncio.wait_for(provider_stream.closed.wait(), timeout=0.2)
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous_handler)

    assert unhandled == []


@pytest.mark.asyncio
async def test_self_cancelling_citation_tail_keeps_body_with_non_ok_final_status() -> None:
    result = await AnswerGenerator(
        BlockingCloseLLM(SelfCancellingCitationTailStream()), maximum_sentences=1
    ).generate(make_request(), Cancellation())

    assert result is not None
    assert result.text == "Ship Thursday."
    assert result.status == "cloud_unavailable"
    assert result.generation_origin == "cloud_grounded"


@pytest.mark.asyncio
async def test_request_cancellation_during_citation_tail_emits_no_final() -> None:
    cancellation = Cancellation()

    class RequestCancellingTailLLM:
        async def stream_answer(self, _messages, token):
            yield "Ship Thursday."
            cancellation.cancelled = True
            raise asyncio.CancelledError

    events = [
        event
        async for event in AnswerGenerator(RequestCancellingTailLLM(), maximum_sentences=1).stream(
            make_request(), cancellation
        )
    ]

    assert [event.type for event in events] == ["delta"]
