from typing import Any
from uuid import UUID

from copilot_service.domain.meeting_memory import sha256_text
from copilot_service.domain.models import (
    AudioChannel,
    EvidenceStatus,
    MeetingRef,
    SuggestionEvent,
    TranscriptEvent,
)
from copilot_service.vector.models import SourceRef

SESSION_ID = UUID("11111111-1111-1111-1111-111111111111")
CAPTURE_START_NS = 100_000_000
CAPTURE_END_NS = 1_000_000_000
SERVICE_EMITTED_NS = 50_000_000


def _transcript(
    event_type: str,
    utterance_id: str,
    revision: int,
    text: str,
    end_sequence: int,
    **overrides: Any,
) -> TranscriptEvent:
    channel_value, start_value, _ = utterance_id.split(":", maxsplit=2)
    payload: dict[str, Any] = {
        "protocol_version": 1,
        "type": event_type,
        "session_id": SESSION_ID,
        "utterance_id": utterance_id,
        "revision": revision,
        "request_id": None,
        "service_emitted_monotonic_ns": SERVICE_EMITTED_NS,
        "channel": AudioChannel(channel_value),
        "start_sequence": int(start_value),
        "end_sequence": end_sequence,
        "capture_start_monotonic_ns": CAPTURE_START_NS,
        "capture_end_monotonic_ns": CAPTURE_END_NS,
        "text": text,
        "language": "en",
        "confidence": 0.9,
    }
    payload.update(overrides)
    return TranscriptEvent.model_validate(payload)


def partial(utterance_id: str, revision: int, text: str) -> TranscriptEvent:
    return _transcript("transcript_partial", utterance_id, revision, text, 420)


def final(utterance_id: str, revision: int, text: str) -> TranscriptEvent:
    return _transcript("transcript_final", utterance_id, revision, text, 420)


def remote_partial(
    utterance_id: str = "remote:100:420",
    revision: int = 1,
    text: str = "partial",
    end_sequence: int = 420,
    **overrides: Any,
) -> TranscriptEvent:
    return _transcript(
        "transcript_partial", utterance_id, revision, text, end_sequence, **overrides
    )


def remote_final(
    utterance_id: str = "remote:100:420",
    revision: int = 1,
    text: str = "final",
    end_sequence: int = 420,
    **overrides: Any,
) -> TranscriptEvent:
    return _transcript("transcript_final", utterance_id, revision, text, end_sequence, **overrides)


def me_final(
    utterance_id: str = "me:100:420",
    revision: int = 1,
    text: str = "context",
    end_sequence: int = 420,
    **overrides: Any,
) -> TranscriptEvent:
    return _transcript("transcript_final", utterance_id, revision, text, end_sequence, **overrides)


def suggestion_final(
    request_id: str = "r1",
    text: str = "answer",
    end_sequence: int = 420,
    **overrides: Any,
) -> SuggestionEvent:
    payload: dict[str, Any] = {
        "protocol_version": 1,
        "type": "suggestion_final",
        "session_id": SESSION_ID,
        "utterance_id": "remote:100:420",
        "revision": 1,
        "request_id": request_id,
        "service_emitted_monotonic_ns": SERVICE_EMITTED_NS,
        "text": text,
        "evidence_status": EvidenceStatus.GROUNDED,
        "knowledge_source_ids": ["S1"],
        "meeting_refs": [
            MeetingRef(
                ref_id="M1",
                session_id=SESSION_ID,
                utterance_id="me:80:90",
                capture_end_monotonic_ns=90_000_000,
                channel=AudioChannel.ME,
            )
        ],
        "degraded": False,
        "generation_pass": "initial",
        "generation_origin": "cloud_grounded",
        "llm_attempted": True,
        "llm_succeeded": True,
        "end_sequence": end_sequence,
    }
    payload.update(overrides)
    return SuggestionEvent.model_validate(payload)


def source_ref(source_id: str = "S1") -> SourceRef:
    return SourceRef(
        source_id=source_id,
        chunk_id="1" * 64,
        document_id="doc-1",
        document_revision="rev-1",
        relative_path="plans/release.md",
        title="Release",
        heading_path=("Delivery",),
        source_start_char=0,
        source_end_char=12,
        content="Ship Friday",
        content_hash=sha256_text("Ship Friday"),
        modified_at="2026-07-17T08:00:00Z",
        score=0.8,
    )
