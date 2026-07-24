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
from copilot_service.generation.sentence_buffer import CitationTailEvent, SentenceBuffer
from copilot_service.generation.streaming_prefix import sanitize_streaming_prefix
from copilot_service.providers.protocols import CancellationToken


_SOURCE_ID = re.compile(r"\[(S[1-5])\]")
_MEETING_ID = re.compile(r"\[(M[1-4])\]")
_HTTP_FAILURE_CODE = re.compile(r"http_(\d{3})")
_RETRYABLE_FAILURE_CODES = frozenset({"invalid_sse", "network_error", "timeout"})
_RETRYABLE_HTTP_STATUSES = frozenset({408, 409, 425, 429})
_ITERATOR_CLOSE_TIMEOUT_SECONDS = 0.05
_CITATION_TAIL_MAX_CHUNKS = 4
_CITATION_TAIL_MAX_CHARACTERS = 128
_CITATION_TAIL_TIMEOUT_SECONDS = 0.05
_TAIL_TASK_CLEANUP_TIMEOUT_SECONDS = 0.01
_ANY_CITATION_ID = re.compile(r"\[((?:S|M)\d+)\]")
_TERMINAL_PUNCTUATION = re.compile(r"([.!?。！？]+[\"'”’）)\]]*)$")
_STANDALONE_VERDICTS = frozenset(
    {
        "yes",
        "no",
        "maybe",
        "perhaps",
        "possibly",
        "probably",
        "probably not",
        "certainly",
        "definitely",
        "not necessarily",
        "uncertain",
        "unclear",
        "it depends",
        "depends",
        "true",
        "false",
        "correct",
        "incorrect",
        "possible",
        "impossible",
        "likely",
        "unlikely",
        "sure",
        "是",
        "不是",
        "可以",
        "不可以",
        "能",
        "不能",
        "会",
        "不会",
        "对",
        "不对",
        "正确",
        "不正确",
        "错误",
        "不一定",
        "未必",
        "可能",
        "也许",
        "不确定",
        "无法确定",
        "取决于",
        "视情况而定",
    }
)
_LOWERCASE_AFTER_ENGLISH_VERDICT = frozenset(
    {
        "A",
        "An",
        "Because",
        "It",
        "Since",
        "That",
        "The",
        "There",
        "They",
        "This",
        "We",
        "You",
    }
)
_VERDICT_TRAILING_PUNCTUATION = ".!?。！？"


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
        maximum_sentences: int = 6,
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
        allowed_meeting: set[str] = {recall.ref_id for recall in request.meeting_recalls}
        accepted: list[str] = []
        loop = asyncio.get_running_loop()
        started = loop.time()
        first_attempt_deadline = started + self._first_deadline
        total_deadline = started + self._total_deadline
        llm_attempted = False
        failure_status = "cloud_unavailable"
        completion_is_clean = False
        attempt = 0
        streaming_prefix: str | None = None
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
            completion_is_clean = False
            deferred_verdict: str | None = None
            citation_target_index: int | None = None
            citation_targets_deferred = False
            citation_tail_failed = False
            tail_reaper_pending = False
            try:
                iterator = self._provider.stream_answer(messages, cancellation).__aiter__()
                while len(accepted) < self._maximum_sentences and not _is_cancelled(cancellation):
                    deadline = (
                        first_attempt_deadline
                        if not accepted and streaming_prefix is None and attempt == 1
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
                            done, _pending = await asyncio.wait({next_task}, timeout=remaining)
                        except BaseException:
                            _detach_provider_task(next_task)
                            raise
                        if not done:
                            _detach_provider_task(next_task)
                            failure_status = (
                                "first_sentence_timeout" if not accepted else "total_timeout"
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
                        for event in buffer.finish_events():
                            if isinstance(event, CitationTailEvent):
                                if citation_targets_deferred and deferred_verdict is not None:
                                    deferred_verdict = _attach_post_sentence_citations(
                                        deferred_verdict,
                                        event.text,
                                        allowed_sources=allowed_sources,
                                        allowed_meeting=allowed_meeting,
                                    )
                                elif citation_target_index is not None:
                                    accepted[citation_target_index] = (
                                        _attach_post_sentence_citations(
                                            accepted[citation_target_index],
                                            event.text,
                                            allowed_sources=allowed_sources,
                                            allowed_meeting=allowed_meeting,
                                        )
                                    )
                                continue
                            sentence = event.text
                            cleaned = sanitize_citations(
                                sentence,
                                allowed=allowed_sources,
                                allowed_meeting=allowed_meeting,
                            )
                            cleaned = _bound_sentence(cleaned)
                            if not _has_substantive_text(cleaned):
                                citation_target_index = None
                                citation_targets_deferred = False
                                continue
                            combined, deferred_verdict = _combine_or_defer_verdict(
                                cleaned, deferred_verdict
                            )
                            if combined is None:
                                citation_target_index = None
                                citation_targets_deferred = True
                                continue
                            cleaned = combined
                            accepted.append(cleaned)
                            citation_target_index = len(accepted) - 1
                            citation_targets_deferred = False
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
                        if deferred_verdict is not None and not accepted:
                            accepted.append(deferred_verdict)
                            yield GenerationDelta(
                                type="delta",
                                request_id=request.request_id,
                                text=deferred_verdict,
                                knowledge_source_ids=_ordered_ids(_SOURCE_ID, deferred_verdict),
                                meeting_ref_ids=_ordered_ids(_MEETING_ID, deferred_verdict),
                                degraded=False,
                                status="ok",
                                generation_origin="cloud_grounded",
                                llm_attempted=True,
                                llm_succeeded=True,
                            )
                        pending = None
                        if not accepted and attempt == self._maximum_first_sentence_attempts:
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
                        completion_is_clean = True
                        break
                    if _is_cancelled(cancellation):
                        break
                    sentence_after_limit = False
                    for event in buffer.push_events(chunk):
                        if isinstance(event, CitationTailEvent):
                            if citation_targets_deferred and deferred_verdict is not None:
                                deferred_verdict = _attach_post_sentence_citations(
                                    deferred_verdict,
                                    event.text,
                                    allowed_sources=allowed_sources,
                                    allowed_meeting=allowed_meeting,
                                )
                            elif citation_target_index is not None:
                                accepted[citation_target_index] = _attach_post_sentence_citations(
                                    accepted[citation_target_index],
                                    event.text,
                                    allowed_sources=allowed_sources,
                                    allowed_meeting=allowed_meeting,
                                )
                            continue
                        if len(accepted) >= self._maximum_sentences:
                            sentence_after_limit = True
                            break
                        sentence = event.text
                        cleaned = sanitize_citations(
                            sentence,
                            allowed=allowed_sources,
                            allowed_meeting=allowed_meeting,
                        )
                        cleaned = _bound_sentence(cleaned)
                        if not _has_substantive_text(cleaned):
                            citation_target_index = None
                            citation_targets_deferred = False
                            continue
                        combined, deferred_verdict = _combine_or_defer_verdict(
                            cleaned, deferred_verdict
                        )
                        if combined is None:
                            citation_target_index = None
                            citation_targets_deferred = True
                            continue
                        cleaned = combined
                        accepted.append(cleaned)
                        citation_target_index = len(accepted) - 1
                        citation_targets_deferred = False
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
                    if streaming_prefix is None and not accepted and deferred_verdict is None:
                        prefix = sanitize_streaming_prefix(buffer.pending)
                        if prefix is not None:
                            streaming_prefix = prefix
                            yield GenerationDelta(
                                type="delta",
                                request_id=request.request_id,
                                text=prefix,
                                knowledge_source_ids=(),
                                meeting_ref_ids=(),
                                degraded=False,
                                status="streaming_prefix",
                                generation_origin="cloud_streaming",
                                llm_attempted=True,
                                llm_succeeded=False,
                            )
                    if (
                        len(accepted) >= self._maximum_sentences
                        and not sentence_after_limit
                        and buffer.awaiting_citation_tail
                    ):
                        tail_deadline = min(
                            total_deadline,
                            loop.time() + _CITATION_TAIL_TIMEOUT_SECONDS,
                        )
                        tail_chunks = 0
                        tail_characters = 0
                        while (
                            buffer.awaiting_citation_tail
                            and tail_chunks < _CITATION_TAIL_MAX_CHUNKS
                            and tail_characters < _CITATION_TAIL_MAX_CHARACTERS
                        ):
                            remaining = tail_deadline - loop.time()
                            if remaining <= 0:
                                break
                            tail_task = asyncio.ensure_future(anext(iterator))
                            try:
                                done, _pending = await asyncio.wait({tail_task}, timeout=remaining)
                            except BaseException:
                                tail_reaper_pending = await _cancel_tail_task(tail_task, iterator)
                                raise
                            if not done:
                                tail_reaper_pending = await _cancel_tail_task(tail_task, iterator)
                                break
                            try:
                                tail_chunk = tail_task.result()
                            except StopAsyncIteration:
                                tail_events, _body_started = buffer.push_citation_tail(
                                    "", final=True
                                )
                                for tail_event in tail_events:
                                    if citation_target_index is not None:
                                        accepted[citation_target_index] = (
                                            _attach_post_sentence_citations(
                                                accepted[citation_target_index],
                                                tail_event.text,
                                                allowed_sources=allowed_sources,
                                                allowed_meeting=allowed_meeting,
                                            )
                                        )
                                break
                            except asyncio.CancelledError:
                                if _is_cancelled(cancellation):
                                    break
                                failure_status = "cloud_unavailable"
                                citation_tail_failed = True
                                break
                            tail_chunks += 1
                            remaining_characters = _CITATION_TAIL_MAX_CHARACTERS - tail_characters
                            bounded_tail_chunk = tail_chunk[:remaining_characters]
                            tail_characters += len(bounded_tail_chunk)
                            tail_events, body_started = buffer.push_citation_tail(
                                bounded_tail_chunk
                            )
                            for tail_event in tail_events:
                                if citation_target_index is not None:
                                    accepted[citation_target_index] = (
                                        _attach_post_sentence_citations(
                                            accepted[citation_target_index],
                                            tail_event.text,
                                            allowed_sources=allowed_sources,
                                            allowed_meeting=allowed_meeting,
                                        )
                                    )
                            if body_started:
                                break
                if len(accepted) >= self._maximum_sentences and not citation_tail_failed:
                    completion_is_clean = True
            except Exception as error:
                failure_status = _provider_failure_status(error)
                retryable_failure = not accepted and _is_retryable_failure(error)
            finally:
                if iterator is not None and not tail_reaper_pending:
                    await _close_iterator(iterator, absolute_deadline=total_deadline)

            if (
                not accepted
                and deferred_verdict is not None
                and _has_citation(deferred_verdict)
                and not _is_cancelled(cancellation)
            ):
                accepted.append(deferred_verdict)
                yield GenerationDelta(
                    type="delta",
                    request_id=request.request_id,
                    text=deferred_verdict,
                    knowledge_source_ids=_ordered_ids(_SOURCE_ID, deferred_verdict),
                    meeting_ref_ids=_ordered_ids(_MEETING_ID, deferred_verdict),
                    degraded=False,
                    status="ok",
                    generation_origin="cloud_grounded",
                    llm_attempted=True,
                    llm_succeeded=True,
                )

            if streaming_prefix is not None and not accepted:
                retryable_failure = False
            if (
                accepted
                or _is_cancelled(cancellation)
                or not retryable_failure
                or loop.time() >= total_deadline
            ):
                break

        if _is_cancelled(cancellation):
            return
        if not accepted and streaming_prefix is not None:
            yield GenerationDelta(
                type="final",
                request_id=request.request_id,
                text=streaming_prefix,
                knowledge_source_ids=(),
                meeting_ref_ids=(),
                degraded=True,
                status="generation_interrupted",
                generation_origin="local_grounding_fallback",
                llm_attempted=True,
                llm_succeeded=False,
            )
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
            status="ok" if completion_is_clean else failure_status,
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
    return value.strip()


def _attach_post_sentence_citations(
    sentence: str,
    raw_tail: str,
    *,
    allowed_sources: set[str],
    allowed_meeting: set[str],
) -> str:
    cleaned_tail = sanitize_citations(
        raw_tail,
        allowed=allowed_sources,
        allowed_meeting=allowed_meeting,
    )
    existing = set(_ANY_CITATION_ID.findall(sentence))
    identifiers = [
        identifier
        for identifier in dict.fromkeys(_ANY_CITATION_ID.findall(cleaned_tail))
        if identifier not in existing
    ]
    if not identifiers:
        return sentence
    citations = " ".join(f"[{identifier}]" for identifier in identifiers)
    punctuation = _TERMINAL_PUNCTUATION.search(sentence)
    if punctuation is None:
        return f"{sentence.rstrip()} {citations}"
    prefix = sentence[: punctuation.start()].rstrip()
    return f"{prefix} {citations}{punctuation.group(0)}"


def _has_substantive_text(value: str) -> bool:
    return any(character.isalnum() for character in value)


def _has_citation(value: str) -> bool:
    return _SOURCE_ID.search(value) is not None or _MEETING_ID.search(value) is not None


def _combine_or_defer_verdict(
    sentence: str, deferred_verdict: str | None
) -> tuple[str | None, str | None]:
    if deferred_verdict is not None:
        return _merge_verdict_with_sentence(deferred_verdict, sentence), None
    if _is_standalone_verdict(sentence):
        return None, sentence
    return sentence, None


def _is_standalone_verdict(value: str) -> bool:
    without_citations = _SOURCE_ID.sub("", _MEETING_ID.sub("", value))
    normalized = without_citations.strip().strip(_VERDICT_TRAILING_PUNCTUATION)
    return normalized.strip().casefold() in _STANDALONE_VERDICTS


def _merge_verdict_with_sentence(verdict: str, sentence: str) -> str:
    citations = tuple(
        dict.fromkeys(_ANY_CITATION_ID.findall(verdict) + _ANY_CITATION_ID.findall(sentence))
    )
    verdict = _without_citations(verdict).rstrip().rstrip(_VERDICT_TRAILING_PUNCTUATION).rstrip()
    sentence = _without_citations(sentence).lstrip()
    if any("\u4e00" <= character <= "\u9fff" for character in verdict):
        merged = f"{verdict}，{sentence}"
    else:
        first_word = sentence.partition(" ")[0]
        if first_word in _LOWERCASE_AFTER_ENGLISH_VERDICT:
            sentence = sentence[0].lower() + sentence[1:]
        merged = f"{verdict}, {sentence}"
    return _append_citations_before_punctuation(merged, citations)


def _without_citations(value: str) -> str:
    without_citations = _ANY_CITATION_ID.sub("", value)
    without_citations = re.sub(r"[ \t]+([,.;:!?，。；：！？])", r"\1", without_citations)
    return re.sub(r"[ \t]{2,}", " ", without_citations).strip()


def _append_citations_before_punctuation(value: str, identifiers: Sequence[str]) -> str:
    if not identifiers:
        return value
    citations = " ".join(f"[{identifier}]" for identifier in identifiers)
    punctuation = _TERMINAL_PUNCTUATION.search(value)
    if punctuation is None:
        return f"{value.rstrip()} {citations}"
    return f"{value[: punctuation.start()].rstrip()} {citations}{punctuation.group(0)}"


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
    if not _has_substantive_text(cleaned):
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


def _provider_failure_status(error: Exception) -> str:
    code = getattr(error, "code", None)
    if isinstance(code, str) and code.strip():
        return code.strip().lower()
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, ConnectionError):
        return "network_error"
    return "cloud_unavailable"


async def _close_iterator(iterator: object, *, absolute_deadline: float | None = None) -> None:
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


async def _wait_for_close(task: asyncio.Future[Any], *, deadline: float) -> None:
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


async def _cancel_tail_task(task: asyncio.Future[Any], iterator: object) -> bool:
    if task.done():
        _consume_provider_task(task)
        return False
    task.cancel()
    try:
        done, _pending = await asyncio.wait({task}, timeout=_TAIL_TASK_CLEANUP_TIMEOUT_SECONDS)
    except BaseException:
        return _schedule_tail_task_reaper(task, iterator)
    if done:
        _consume_provider_task(task)
        return False
    return _schedule_tail_task_reaper(task, iterator)


def _schedule_tail_task_reaper(task: asyncio.Future[Any], iterator: object) -> bool:
    task.add_done_callback(_consume_provider_task)
    task.add_done_callback(lambda completed: _reap_iterator_after_tail(completed, iterator))
    return True


def _reap_iterator_after_tail(task: asyncio.Future[Any], iterator: object) -> None:
    close_task = task.get_loop().create_task(_close_iterator(iterator))
    close_task.add_done_callback(_consume_close_task)


def _consume_provider_task(task: asyncio.Future[Any]) -> None:
    if not task.cancelled():
        task.exception()


__all__ = ["AnswerGenerator", "LLMStreamProvider"]
