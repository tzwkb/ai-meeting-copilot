from __future__ import annotations

import asyncio
import inspect
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Protocol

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
    ) -> None:
        if (
            first_sentence_deadline_seconds <= 0
            or total_deadline_seconds < first_sentence_deadline_seconds
            or maximum_sentences <= 0
        ):
            raise ValueError("generation deadlines or sentence bound are invalid")
        self._provider = provider
        self._assembler = assembler or PromptAssembler()
        self._first_deadline = first_sentence_deadline_seconds
        self._total_deadline = total_deadline_seconds
        self._maximum_sentences = maximum_sentences

    async def stream(
        self, request: GenerationRequest, cancellation: CancellationToken
    ) -> AsyncIterator[GenerationDelta]:
        try:
            messages = self._assembler.build(request)
        except InputTooLong:
            fallback = extractive_fallback(request, status="input_too_long")
            yield self._final_delta(fallback)
            return

        allowed_sources = {source.source_id for source in request.sources}
        allowed_meeting: set[str] = {
            recall.ref_id for recall in request.meeting_recalls
        }
        buffer = SentenceBuffer()
        accepted: list[str] = []
        loop = asyncio.get_running_loop()
        started = loop.time()
        iterator = self._provider.stream_answer(messages, cancellation).__aiter__()
        failure_status = "cloud_unavailable"
        try:
            while len(accepted) < self._maximum_sentences and not _is_cancelled(cancellation):
                deadline = started + (
                    self._first_deadline if not accepted else self._total_deadline
                )
                remaining = deadline - loop.time()
                if remaining <= 0:
                    failure_status = (
                        "first_sentence_timeout" if not accepted else "total_timeout"
                    )
                    break
                try:
                    chunk = await asyncio.wait_for(anext(iterator), timeout=remaining)
                except StopAsyncIteration:
                    break
                except TimeoutError:
                    failure_status = (
                        "first_sentence_timeout" if not accepted else "total_timeout"
                    )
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
                    )
                    if len(accepted) >= self._maximum_sentences:
                        break
        except Exception:
            failure_status = "cloud_unavailable"
        finally:
            close = getattr(iterator, "aclose", None)
            if callable(close):
                result = close()
                if inspect.isawaitable(result):
                    try:
                        await result
                    except Exception:
                        pass

        if _is_cancelled(cancellation):
            return
        if not accepted:
            fallback = extractive_fallback(request, status=failure_status)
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
        )


def _ordered_ids(pattern: re.Pattern[str], text: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(pattern.findall(text)))


def _bound_sentence(value: str) -> str:
    chinese = sum("\u3400" <= character <= "\u9fff" for character in value)
    english_words = value.split()
    if chinese >= len(english_words):
        return value[:100].rstrip()
    return " ".join(english_words[:60])


def _is_cancelled(value: object) -> bool:
    attribute = getattr(value, "cancelled", False)
    if callable(attribute):
        attribute = attribute()
    return bool(attribute)


__all__ = ["AnswerGenerator", "LLMStreamProvider"]
