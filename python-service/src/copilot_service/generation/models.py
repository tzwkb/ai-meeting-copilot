from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from copilot_service.domain.meeting_memory import (
    MeetingMemorySnapshotV1,
    TranscriptLedgerStateV1,
    validate_memory_snapshot,
)
from copilot_service.domain.models import AudioChannel, TranscriptEvent
from copilot_service.vector.models import SourceRef


LanguageMode = Literal["auto", "zh", "en"]
GenerationOrigin = Literal[
    "local_provisional",
    "cloud_streaming",
    "cloud_grounded",
    "local_grounding_fallback",
    "local_retrieval_fallback",
    "local_input_fallback",
]


@dataclass(frozen=True, slots=True)
class ProviderContextLimits:
    context_window_tokens: int
    max_output_tokens: int = 320
    safety_margin_tokens: int = 256
    token_counter: Callable[[str], int] | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        if self.context_window_tokens < 2048:
            raise ValueError("provider context window must be at least 2048 tokens")
        if self.max_output_tokens <= 0:
            raise ValueError("provider output budget must be positive")
        if self.safety_margin_tokens < 256:
            object.__setattr__(self, "safety_margin_tokens", 256)
        if self.hard_input_tokens <= 0:
            raise ValueError("provider context leaves no input budget")

    @property
    def hard_input_tokens(self) -> int:
        return (
            self.context_window_tokens
            - self.max_output_tokens
            - self.safety_margin_tokens
        )

    def count(self, value: str) -> int:
        if self.token_counter is None:
            return len(value.encode("utf-8"))
        result = self.token_counter(value)
        if isinstance(result, bool) or not isinstance(result, int) or result < 0:
            raise ValueError("provider tokenizer returned an invalid count")
        return result


@dataclass(frozen=True, slots=True)
class RecentTurn:
    session_id: UUID
    utterance_id: str
    capture_end_monotonic_ns: int
    channel: AudioChannel
    text: str

    def __post_init__(self) -> None:
        if not self.utterance_id or self.capture_end_monotonic_ns < 0 or not self.text:
            raise ValueError("recent turn provenance is incomplete")


@dataclass(frozen=True, slots=True)
class MeetingRecall:
    ref_id: Literal["M1", "M2", "M3", "M4"]
    session_id: UUID
    utterance_id: str
    capture_end_monotonic_ns: int
    channel: AudioChannel
    text: str

    def __post_init__(self) -> None:
        if not self.utterance_id or self.capture_end_monotonic_ns < 0 or not self.text:
            raise ValueError("meeting recall provenance is incomplete")


@dataclass(frozen=True, slots=True)
class GenerationRequest:
    request_id: str
    current_utterance: TranscriptEvent
    recent_turns: tuple[RecentTurn, ...]
    meeting_recalls: tuple[MeetingRecall, ...]
    sources: tuple[SourceRef, ...]
    language: LanguageMode
    limits: ProviderContextLimits
    ledger: TranscriptLedgerStateV1 | None = None
    memory_snapshot: MeetingMemorySnapshotV1 | None = None
    assembled_question: str | None = None
    assembly_id: str | None = None
    assembly_revision: int | None = None
    assembly_segment_identities: tuple[tuple[UUID, str, int], ...] = ()

    def __post_init__(self) -> None:
        if not self.request_id:
            raise ValueError("generation request ID is required")
        if len(self.meeting_recalls) > 4 or len(self.sources) > 5:
            raise ValueError("generation evidence exceeds bounded cardinality")
        source_ids = tuple(source.source_id for source in self.sources)
        recall_ids = tuple(recall.ref_id for recall in self.meeting_recalls)
        if len(source_ids) != len(set(source_ids)) or len(recall_ids) != len(set(recall_ids)):
            raise ValueError("generation evidence IDs must be unique")
        if (self.ledger is None) != (self.memory_snapshot is None):
            raise ValueError("structured memory requires both ledger and snapshot")
        if self.ledger is not None and self.memory_snapshot is not None:
            validate_memory_snapshot(self.memory_snapshot, self.ledger)
        assembly_values = (
            self.assembled_question,
            self.assembly_id,
            self.assembly_revision,
        )
        if any(value is not None for value in assembly_values) != all(
            value is not None for value in assembly_values
        ):
            raise ValueError("assembled question provenance must be complete")
        if self.assembled_question is not None:
            if not self.assembled_question.strip() or not self.assembly_id:
                raise ValueError("assembled question text and ID must not be empty")
            if self.assembly_revision is None or self.assembly_revision <= 0:
                raise ValueError("assembly revision must be positive")
            if len(self.assembly_segment_identities) != self.assembly_revision:
                raise ValueError("assembly segment identities must match its revision")
            if len(self.assembly_segment_identities) != len(
                set(self.assembly_segment_identities)
            ):
                raise ValueError("assembly segment identities must be unique")
            trigger_identity = (
                self.current_utterance.session_id,
                self.current_utterance.utterance_id,
                self.current_utterance.revision,
            )
            if self.assembly_segment_identities[-1] != trigger_identity:
                raise ValueError("current utterance must be the assembly trigger")
        elif self.assembly_segment_identities:
            raise ValueError("segment identities require an assembled question")

    @property
    def question_text(self) -> str:
        return self.assembled_question or self.current_utterance.text


@dataclass(frozen=True, slots=True)
class GenerationDelta:
    type: Literal["delta", "final"]
    request_id: str
    text: str
    knowledge_source_ids: tuple[str, ...]
    meeting_ref_ids: tuple[str, ...]
    degraded: bool
    status: str
    generation_origin: GenerationOrigin
    llm_attempted: bool
    llm_succeeded: bool


@dataclass(frozen=True, slots=True)
class GenerationResult:
    request_id: str
    text: str
    knowledge_source_ids: tuple[str, ...]
    meeting_ref_ids: tuple[str, ...]
    degraded: bool
    status: str
    generation_origin: GenerationOrigin
    llm_attempted: bool
    llm_succeeded: bool


__all__ = [
    "GenerationDelta",
    "GenerationRequest",
    "GenerationResult",
    "LanguageMode",
    "MeetingRecall",
    "ProviderContextLimits",
    "RecentTurn",
]
