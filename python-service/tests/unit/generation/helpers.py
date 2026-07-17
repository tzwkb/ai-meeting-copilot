from __future__ import annotations

import hashlib

from copilot_service.generation.models import GenerationRequest, ProviderContextLimits
from copilot_service.vector.models import SourceRef
from tests.factories import remote_final


def make_source(source_text: str, source_id: str = "S1") -> SourceRef:
    content_hash = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
    return SourceRef(
        source_id=source_id,
        chunk_id="a" * 64,
        document_id="document-1",
        document_revision="revision-1",
        relative_path="project/plan.md",
        title="Plan",
        heading_path=("Delivery",),
        source_start_char=0,
        source_end_char=len(source_text),
        content=source_text,
        content_hash=content_hash,
        modified_at="2026-07-17T00:00:00Z",
        score=1.0,
    )


def make_request(
    source_text: str = "Ship Thursday.", source_id: str = "S1"
) -> GenerationRequest:
    return GenerationRequest(
        request_id="request-1",
        current_utterance=remote_final(text="Can we ship this week?"),
        recent_turns=(),
        meeting_recalls=(),
        sources=(make_source(source_text, source_id),),
        language="auto",
        limits=ProviderContextLimits(context_window_tokens=8192),
    )
