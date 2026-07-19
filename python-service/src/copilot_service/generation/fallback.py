from __future__ import annotations

import re

from copilot_service.generation.models import (
    GenerationOrigin,
    GenerationRequest,
    GenerationResult,
)
from copilot_service.generation.prompt import choose_language


_BOUNDARY = re.compile(r"(?<=[。！？!?])|(?<=\.)(?=\s|$)")


def extractive_fallback(
    request: GenerationRequest,
    *,
    status: str,
    generation_origin: GenerationOrigin,
    llm_attempted: bool,
    llm_succeeded: bool,
) -> GenerationResult:
    language = choose_language(request.language, request.current_utterance.text)
    if request.sources:
        source = request.sources[0]
        candidates = [part.strip() for part in _BOUNDARY.split(source.content) if part.strip()]
        excerpt = candidates[0] if candidates else source.content.strip()
        excerpt = _bounded(excerpt, language)
        text = f"{excerpt} [{source.source_id}]" if excerpt else f"[{source.source_id}]"
        return GenerationResult(
            request_id=request.request_id,
            text=text,
            knowledge_source_ids=(source.source_id,),
            meeting_ref_ids=(),
            degraded=True,
            status=status,
            generation_origin=generation_origin,
            llm_attempted=llm_attempted,
            llm_succeeded=llm_succeeded,
        )
    if language == "zh":
        text = f"云端暂不可用；对方刚才说：{_bounded(request.current_utterance.text, language)}"
    else:
        text = f"Cloud unavailable; the last utterance was: {_bounded(request.current_utterance.text, language)}"
    return GenerationResult(
        request_id=request.request_id,
        text=text,
        knowledge_source_ids=(),
        meeting_ref_ids=(),
        degraded=True,
        status=status,
        generation_origin=generation_origin,
        llm_attempted=llm_attempted,
        llm_succeeded=llm_succeeded,
    )


def _bounded(value: str, language: str) -> str:
    if language == "zh":
        return value[:100].rstrip()
    words = value.split()
    return " ".join(words[:60])


__all__ = ["extractive_fallback"]
