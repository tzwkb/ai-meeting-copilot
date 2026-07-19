from __future__ import annotations

import asyncio
import inspect
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any, Protocol

from copilot_service.generation.fallback import extractive_fallback
from copilot_service.generation.models import (
    GenerationDelta,
    GenerationRequest,
    GenerationResult,
)
from copilot_service.generation.prompt import InputTooLong, PromptAssembler, sanitize_citations
from copilot_service.generation.sentence_buffer import SentenceBuffer
from copilot_service.providers.protocols import CancellationToken


_SOURCE_ID = re.compile(r"\[(S[1-5])\]")
_MEETING_ID = re.compile(r"\[(M[1-4])\]")
_HTTP_FAILURE_CODE = re.compile(r"http_(\d{3})")
_RETRYABLE_FAILURE_CODES = frozenset({"invalid_sse", "network_error", "timeout"})
_RETRYABLE_HTTP_STATUSES = frozenset({408, 409, 425, 429})
_ITERATOR_CLOSE_TIMEOUT_SECONDS = 0.05


class LLMStreamProvider(Protocol):
    def stream_answer(
        self,
        messages: Sequence[Mapping[str, str]],
        cancellation: CancellationToken,
    ) -> AsyncIterator[str]: ...


class AnswerGenerator:
    def __init__(
        self,
        provider: LLMStreamProvider,
        *,
        assembler: PromptAssembler | None = None,
        first_sentence_deadline_seconds: float = 1.0,
        total_deadline_seconds: float = 3.0,
        maximum_sentences: int = 2,
        maximum_first_sentence_attempts: int = 1,
    ) -> None:
        if (
            first_sentence_deadline_seconds <= 0
            or total_deadline_seconds < first_sentence_deadline_seconds
            or maximum_sentences <= 0
            or not 1 <= maximum_first_sentence_attempts <= 3
        ):
            raise ValueError("generation deadlines or sentence bound are invalid")
        self._provider = provider
        self._assembler = assembler or PromptAssembler()
        self._first_deadline = first_sentence_deadline_seconds
        self._total_deadline = total_deadline_seconds
        self._maximum_sentences = maximum_sentences
        self._maximum_first_sentence_attempts = maximum_first_sentence_attempts

    async def stream(
        self, request: GenerationRequest, cancellation: CancellationToken
    ) -> AsyncIterator[GenerationDelta]:
        try:
            messages = self._assembler.build(request)
        except InputTooLong:
            fallback = extractive_fallback(
                request,
                status="input_too_long",
                generation_origin="local_input_fallback",
                llm_attempted=False,
                llm_succeeded=False,
            )
            yield self._final_delta(fallback)
            return

        allowed_sources = {source.source_id for source in request.sources}
        allowed_meeting: set[str] = {
            recall.ref_id for recall in request.meeting_recalls
        }
        accepted: list[str] = []
        loop = asyncio.get_running_loop()
        started = loop.time()
        first_attempt_deadline = started + self._first_deadline
        total_deadline = started + self._total_deadline
        llm_attempted = False
        failure_status = "cloud_unavailable"
        attempt = 0
        while (
            attempt < self._maximum_first_sentence_attempts
            and not accepted
            and not _is_cancelled(cancellation)
            and loop.time() < total_deadline
        ):
            attempt += 1
            buffer = SentenceBuffer()
            iterator: AsyncIterator[str] | None = None
            retryable_failure = False
            failure_status = "cloud_unavailable"
            try:
                iterator = self._provider.stream_answer(messages, cancellation).__aiter__()
                while (
                    len(accepted) < self._maximum_sentences
                    and not _is_cancelled(cancellation)
                ):
                    deadline = (
                        first_attempt_deadline
                        if not accepted and attempt == 1
                        else total_deadline
                    )
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        failure_status = (
                            "first_sentence_timeout" if not accepted else "total_timeout"
                        )
                        retryable_failure = not accepted
                        break
                    try:
                        llm_attempted = True
                        next_task = asyncio.ensure_future(anext(iterator))
                        try:
                            done, _pending = await asyncio.wait(
                                {next_task}, timeout=remaining
                            )
                        except BaseException:
                            _detach_provider_task(next_task)
                            raise
                        if not done:
                            _detach_provider_task(next_task)
                            failure_status = (
                                "first_sentence_timeout"
                                if not accepted
                                else "total_timeout"
                            )
                            retryable_failure = not accepted
                            break
                        try:
                            chunk = next_task.result()
                        except asyncio.CancelledError:
                            if _is_cancelled(cancellation):
                                raise
                            failure_status = "cloud_unavailable"
                            retryable_failure = not accepted
                            break
                    except StopAsyncIteration:
                        pending = None
                        if (
                            not accepted
                            and attempt == self._maximum_first_sentence_attempts
                        ):
                            pending = _complete_naturally_ended_text(
                                buffer.pending,
                                allowed_sources=allowed_sources,
                                allowed_meeting=allowed_meeting,
                            )
                        if pending:
                            accepted.append(pending)
                            yield GenerationDelta(
                                type="delta",
                                request_id=request.request_id,
                                text=pending,
                                knowledge_source_ids=_ordered_ids(_SOURCE_ID, pending),
                                meeting_ref_ids=_ordered_ids(_MEETING_ID, pending),
                                degraded=False,
                                status="ok",
                                generation_origin="cloud_grounded",
                                llm_attempted=True,
                                llm_succeeded=True,
                            )
                        retryable_failure = not accepted
                        break
                    if _is_cancelled(cancellation):
                        break
                    for sentence in buffer.push(chunk):
                        cleaned = sanitize_citations(
                            sentence,
                            allowed=allowed_sources,
                            allowed_meeting=allowed_meeting,
                        )
                        cleaned = _bound_sentence(cleaned)
                        if not cleaned:
                            continue
                        accepted.append(cleaned)
                        yield GenerationDelta(
                            type="delta",
                            request_id=request.request_id,
                            text=cleaned,
                            knowledge_source_ids=_ordered_ids(_SOURCE_ID, cleaned),
                            meeting_ref_ids=_ordered_ids(_MEETING_ID, cleaned),
                            degraded=False,
                            status="ok",
                            generation_origin="cloud_grounded",
                            llm_attempted=True,
                            llm_succeeded=True,
                        )
                        if len(accepted) >= self._maximum_sentences:
                            break
            except Exception as error:
                failure_status = "cloud_unavailable"
                retryable_failure = not accepted and _is_retryable_failure(error)
            finally:
                if iterator is not None:
                    await _close_iterator(iterator, absolute_deadline=total_deadline)

            if (
                accepted
                or _is_cancelled(cancellation)
                or not retryable_failure
                or loop.time() >= total_deadline
            ):
                break

        if _is_cancelled(cancellation):
            return
        if not accepted:
            fallback = extractive_fallback(
                request,
                status=failure_status,
                generation_origin="local_grounding_fallback",
                llm_attempted=llm_attempted,
                llm_succeeded=False,
            )
            yield self._final_delta(fallback)
            return
        final_text = " ".join(accepted)
        yield GenerationDelta(
            type="final",
            request_id=request.request_id,
            text=final_text,
            knowledge_source_ids=_ordered_ids(_SOURCE_ID, final_text),
            meeting_ref_ids=_ordered_ids(_MEETING_ID, final_text),
            degraded=False,
            status="ok" if failure_status == "cloud_unavailable" else failure_status,
            generation_origin="cloud_grounded",
            llm_attempted=True,
            llm_succeeded=True,
        )

    async def generate(
        self, request: GenerationRequest, cancellation: CancellationToken
    ) -> GenerationResult | None:
        final: GenerationDelta | None = None
        async for delta in self.stream(request, cancellation):
            if delta.type == "final":
                final = delta
        if final is None:
            return None
        return GenerationResult(
            request_id=final.request_id,
            text=final.text,
            knowledge_source_ids=final.knowledge_source_ids,
            meeting_ref_ids=final.meeting_ref_ids,
            degraded=final.degraded,
            status=final.status,
            generation_origin=final.generation_origin,
            llm_attempted=final.llm_attempted,
            llm_succeeded=final.llm_succeeded,
        )

    @staticmethod
    def _final_delta(value: GenerationResult) -> GenerationDelta:
        return GenerationDelta(
            type="final",
            request_id=value.request_id,
            text=value.text,
            knowledge_source_ids=value.knowledge_source_ids,
            meeting_ref_ids=value.meeting_ref_ids,
            degraded=value.degraded,
            status=value.status,
            generation_origin=value.generation_origin,
            llm_attempted=value.llm_attempted,
            llm_succeeded=value.llm_succeeded,
        )


def _ordered_ids(pattern: re.Pattern[str], text: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(pattern.findall(text)))


def _bound_sentence(value: str) -> str:
    chinese = sum("\u3400" <= character <= "\u9fff" for character in value)
    english_words = value.split()
    if chinese >= len(english_words):
        return value[:100].rstrip()
    return " ".join(english_words[:60])


def _complete_naturally_ended_text(
    value: str,
    *,
    allowed_sources: set[str],
    allowed_meeting: set[str],
) -> str:
    cleaned = sanitize_citations(
        value,
        allowed=allowed_sources,
        allowed_meeting=allowed_meeting,
    )
    cleaned = _bound_sentence(cleaned)
    if not cleaned:
        return ""
    return cleaned if cleaned.endswith(("。", "！", "？", ".", "!", "?")) else cleaned + "."


def _is_cancelled(value: object) -> bool:
    attribute = getattr(value, "cancelled", False)
    if callable(attribute):
        attribute = attribute()
    return bool(attribute)


def _is_retryable_failure(error: Exception) -> bool:
    if isinstance(error, (TimeoutError, ConnectionError)):
        return True
    code = getattr(error, "code", None)
    if not isinstance(code, str):
        code = str(error)
    normalized = code.strip().lower()
    if normalized in _RETRYABLE_FAILURE_CODES:
        return True
    match = _HTTP_FAILURE_CODE.fullmatch(normalized)
    if match is None:
        return False
    status = int(match.group(1))
    return status in _RETRYABLE_HTTP_STATUSES or 500 <= status <= 599


async def _close_iterator(
    iterator: object, *, absolute_deadline: float | None = None
) -> None:
    close = getattr(iterator, "aclose", None)
    # Unknown synchronous cleanup can block both the event loop and executor shutdown.
    if not callable(close) or not (
        inspect.isasyncgen(iterator) or inspect.iscoroutinefunction(close)
    ):
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _ITERATOR_CLOSE_TIMEOUT_SECONDS
    if absolute_deadline is not None:
        deadline = min(deadline, absolute_deadline)
    try:
        result = close()
        if inspect.isawaitable(result):
            task = asyncio.ensure_future(result)
            await _wait_for_close(task, deadline=deadline)
    except Exception:
        return


async def _wait_for_close(
    task: asyncio.Future[Any], *, deadline: float
) -> None:
    remaining = max(0.0, deadline - asyncio.get_running_loop().time())
    try:
        if remaining > 0:
            await asyncio.wait({task}, timeout=remaining)
    except BaseException:
        task.cancel()
        task.add_done_callback(_consume_close_task)
        raise
    if task.done():
        _consume_close_task(task)
        return
    task.cancel()
    task.add_done_callback(_consume_close_task)
    await asyncio.sleep(0)


def _consume_close_task(task: asyncio.Future[Any]) -> None:
    if not task.cancelled():
        task.exception()


def _detach_provider_task(task: asyncio.Future[Any]) -> None:
    task.cancel()
    task.add_done_callback(_consume_provider_task)


def _consume_provider_task(task: asyncio.Future[Any]) -> None:
    if not task.cancelled():
        task.exception()


__all__ = ["AnswerGenerator", "LLMStreamProvider"]
