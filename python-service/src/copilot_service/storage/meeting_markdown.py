from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal, cast
from uuid import UUID

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from copilot_service.domain.meeting_memory import (
    MeetingMemorySnapshotV1,
    TranscriptLedgerStateV1,
    resolve_memory_anchor,
    validate_memory_snapshot,
)
from copilot_service.domain.models import (
    EvidenceStatus,
    FinalRevisionCursor,
    KnowledgeSourceID,
    MeetingRef,
    SuggestionCursor,
)
from copilot_service.vector.models import SourceRef


_SHA256 = re.compile(r"[0-9a-f]{64}")
NonNegativeInt = Annotated[int, Field(ge=0, strict=True)]
PositiveInt = Annotated[int, Field(gt=0, strict=True)]
ContinuationReason = Literal["meeting_memory_limit"]


class _StorageModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PersistedSourceRefV1(_StorageModel):
    request_id: Annotated[str, Field(min_length=1, max_length=256)]
    source_id: KnowledgeSourceID
    chunk_id: Annotated[str, Field(min_length=1, max_length=256)]
    document_id: Annotated[str, Field(min_length=1, max_length=256)]
    document_revision: Annotated[str, Field(min_length=1, max_length=256)]
    relative_path: Annotated[str, Field(min_length=1, max_length=4096)]
    title: Annotated[str, Field(max_length=1024)]
    heading_path: tuple[Annotated[str, Field(max_length=1024)], ...]
    source_start_char: NonNegativeInt
    source_end_char: NonNegativeInt
    content_hash: str
    modified_at: Annotated[str, Field(min_length=1, max_length=128)]
    score: Annotated[float, Field(allow_inf_nan=False)]

    @classmethod
    def from_source_ref(
        cls, source: SourceRef, *, request_id: str
    ) -> PersistedSourceRefV1:
        return cls(
            request_id=request_id,
            source_id=cast(KnowledgeSourceID, source.source_id),
            chunk_id=source.chunk_id,
            document_id=source.document_id,
            document_revision=source.document_revision,
            relative_path=source.relative_path,
            title=source.title,
            heading_path=source.heading_path,
            source_start_char=source.source_start_char,
            source_end_char=source.source_end_char,
            content_hash=source.content_hash,
            modified_at=source.modified_at,
            score=source.score,
        )

    @field_validator("relative_path")
    @classmethod
    def validate_relative_path(cls, value: str) -> str:
        parts = value.split("/")
        if (
            value.startswith("/")
            or "\\" in value
            or any(part in {"", ".", ".."} for part in parts)
            or any(ord(character) < 32 for character in value)
        ):
            raise ValueError("source path must be canonical and relative")
        return value

    @field_validator("content_hash")
    @classmethod
    def validate_content_hash(cls, value: str) -> str:
        if not _SHA256.fullmatch(value):
            raise ValueError("content_hash must be a lowercase SHA-256")
        return value

    @model_validator(mode="after")
    def validate_source_span(self) -> PersistedSourceRefV1:
        if self.source_start_char > self.source_end_char:
            raise ValueError("source span must be half-open and ordered")
        if not math.isfinite(self.score):
            raise ValueError("source score must be finite")
        return self


class PersistedSuggestionV1(_StorageModel):
    session_id: UUID
    trigger_utterance_id: Annotated[str, Field(min_length=1, max_length=512)]
    trigger_revision: NonNegativeInt
    request_id: Annotated[str, Field(min_length=1, max_length=256)]
    wall_time: datetime
    text: Annotated[str, Field(min_length=1)]
    evidence_status: EvidenceStatus
    knowledge_source_ids: tuple[KnowledgeSourceID, ...]
    meeting_refs: tuple[MeetingRef, ...]
    degraded: bool
    end_sequence: NonNegativeInt
    assembly_id: Annotated[str, Field(min_length=1, max_length=128)] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    assembly_revision: PositiveInt | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    assembled_question: Annotated[str, Field(min_length=1, max_length=4096)] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )

    @field_validator("wall_time")
    @classmethod
    def validate_wall_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("suggestion wall_time must be timezone-aware")
        return value

    @model_validator(mode="after")
    def validate_assembly_provenance(self) -> PersistedSuggestionV1:
        values = (
            self.assembly_id,
            self.assembly_revision,
            self.assembled_question,
        )
        if any(value is not None for value in values) != all(
            value is not None for value in values
        ):
            raise ValueError("persisted assembly provenance must be complete")
        return self


class SuggestionStateV1(_StorageModel):
    schema_version: Literal[1] = 1
    ledger_generation: NonNegativeInt
    suggestions: tuple[PersistedSuggestionV1, ...] = ()
    sources: tuple[PersistedSourceRefV1, ...] = ()

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version(cls, value: object) -> object:
        if type(value) is not int or value != 1:
            raise ValueError("unsupported suggestion state schema version")
        return value

    @model_validator(mode="after")
    def validate_suggestions(self) -> SuggestionStateV1:
        identities: set[tuple[UUID, str, int]] = set()
        for suggestion in self.suggestions:
            identity = (
                suggestion.session_id,
                suggestion.trigger_utterance_id,
                suggestion.trigger_revision,
            )
            if identity in identities:
                raise ValueError("persisted suggestion identities must be unique")
            identities.add(identity)
        source_ids = [(source.request_id, source.source_id) for source in self.sources]
        if len(source_ids) != len(set(source_ids)):
            raise ValueError("persisted source IDs must be unique per request")
        return self


class MeetingDocumentSnapshot(_StorageModel):
    meeting_id: Annotated[str, Field(min_length=1, max_length=256)]
    series_id: Annotated[str, Field(min_length=1, max_length=256)]
    segment_number: PositiveInt
    previous_segment_id: (
        Annotated[str, Field(min_length=1, max_length=256)] | None
    ) = None
    next_segment_id: (
        Annotated[str, Field(min_length=1, max_length=256)] | None
    ) = None
    continuation_reason: ContinuationReason | None = None
    title: Annotated[str, Field(min_length=1, max_length=512)]
    started_at: datetime
    ended_at: datetime | None
    answer_language: Annotated[str, Field(min_length=1, max_length=64)]
    knowledge_index_version: Annotated[str, Field(min_length=1, max_length=256)]
    asr_model: Annotated[str, Field(min_length=1, max_length=256)]
    llm_model: Annotated[str, Field(min_length=1, max_length=256)]
    ledger: TranscriptLedgerStateV1
    suggestions: tuple[PersistedSuggestionV1, ...] = ()
    sources: tuple[PersistedSourceRefV1, ...] = ()
    memory_snapshot: MeetingMemorySnapshotV1

    @field_validator("started_at", "ended_at")
    @classmethod
    def validate_wall_times(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("meeting wall times must be timezone-aware")
        return value

    @model_validator(mode="after")
    def validate_generations(self) -> MeetingDocumentSnapshot:
        if self.ended_at is not None and self.ended_at < self.started_at:
            raise ValueError("meeting end must not precede start")
        if (
            self.previous_segment_id == self.meeting_id
            or self.next_segment_id == self.meeting_id
        ):
            raise ValueError("continuation links must identify another segment")
        if self.segment_number == 1 and self.previous_segment_id is not None:
            raise ValueError("the first segment cannot have a previous segment")
        if self.segment_number > 1 and self.previous_segment_id is None:
            raise ValueError("continued segments require a previous segment")
        if (
            self.previous_segment_id is not None or self.next_segment_id is not None
        ) and self.continuation_reason is None:
            raise ValueError("linked segments require a continuation reason")
        validate_memory_snapshot(self.memory_snapshot, self.ledger)
        return self


class RecoveredMeeting(_StorageModel):
    path: Path
    meeting_id: Annotated[str, Field(min_length=1, max_length=256)]
    series_id: Annotated[str, Field(min_length=1, max_length=256)]
    segment_number: PositiveInt
    previous_segment_id: (
        Annotated[str, Field(min_length=1, max_length=256)] | None
    ) = None
    next_segment_id: (
        Annotated[str, Field(min_length=1, max_length=256)] | None
    ) = None
    continuation_reason: ContinuationReason | None = None
    known_segment_ids: tuple[
        Annotated[str, Field(min_length=1, max_length=256)], ...
    ] = ()
    title: str
    started_at: datetime
    ended_at: datetime | None
    answer_language: str
    knowledge_index_version: str
    asr_model: str
    llm_model: str
    ledger_generation: NonNegativeInt
    ledger: TranscriptLedgerStateV1
    suggestions: tuple[PersistedSuggestionV1, ...]
    sources: tuple[PersistedSourceRefV1, ...]
    memory_snapshot: MeetingMemorySnapshotV1 | None
    last_final_revision_cursor: FinalRevisionCursor | None
    completed_suggestion_cursor: SuggestionCursor | None
    warnings: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_recovered_state(self) -> RecoveredMeeting:
        if len(self.known_segment_ids) != len(set(self.known_segment_ids)):
            raise ValueError("known segment IDs must be unique")
        if self.meeting_id not in self.known_segment_ids:
            raise ValueError("known segment IDs must include the recovered segment")
        if (
            self.previous_segment_id == self.meeting_id
            or self.next_segment_id == self.meeting_id
        ):
            raise ValueError("continuation links must identify another segment")
        if self.segment_number == 1 and self.previous_segment_id is not None:
            raise ValueError("the first segment cannot have a previous segment")
        if self.segment_number > 1 and self.previous_segment_id is None:
            raise ValueError("continued segments require a previous segment")
        if (
            self.previous_segment_id is not None or self.next_segment_id is not None
        ) and self.continuation_reason is None:
            raise ValueError("linked segments require a continuation reason")
        if self.ledger_generation != self.ledger.ledger_generation:
            raise ValueError("recovered generation must match ledger")
        if self.last_final_revision_cursor != self.ledger.last_final_revision_cursor:
            raise ValueError("recovered final cursor must match ledger")
        if self.completed_suggestion_cursor != self.ledger.completed_suggestion_cursor:
            raise ValueError("recovered suggestion cursor must match ledger")
        return self


class MarkdownStateError(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def canonical_json(model: BaseModel) -> str:
    return json.dumps(
        model.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _frontmatter(snapshot: MeetingDocumentSnapshot) -> str:
    metadata: dict[str, object] = {
        "meeting_id": snapshot.meeting_id,
        "series_id": snapshot.series_id,
        "segment_number": snapshot.segment_number,
        "previous_segment_id": snapshot.previous_segment_id,
        "next_segment_id": snapshot.next_segment_id,
        "continuation_reason": snapshot.continuation_reason,
        "title": snapshot.title,
        "started_at": snapshot.started_at.isoformat(),
        "ended_at": snapshot.ended_at.isoformat() if snapshot.ended_at is not None else None,
        "answer_language": snapshot.answer_language,
        "knowledge_index_version": snapshot.knowledge_index_version,
        "asr_model": snapshot.asr_model,
        "llm_model": snapshot.llm_model,
        "ledger_generation": snapshot.ledger.ledger_generation,
        "last_final_revision_cursor": (
            snapshot.ledger.last_final_revision_cursor.model_dump(mode="json")
            if snapshot.ledger.last_final_revision_cursor is not None
            else None
        ),
        "completed_suggestion_cursor": (
            snapshot.ledger.completed_suggestion_cursor.model_dump(mode="json")
            if snapshot.ledger.completed_suggestion_cursor is not None
            else None
        ),
    }
    return yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False).rstrip()


def _display_transcript(ledger: TranscriptLedgerStateV1) -> str:
    lines: list[str] = []
    for entry in ledger.entries:
        channel = "Remote" if entry.channel.value == "remote" else "Me"
        text = entry.text.replace("\n", "\n  ")
        lines.append(f"- {entry.wall_time:%H:%M:%S} {channel}: {text}")
    return "\n".join(lines)


def _display_suggestions(
    suggestions: tuple[PersistedSuggestionV1, ...],
    sources: tuple[PersistedSourceRefV1, ...],
) -> str:
    by_id = {(source.request_id, source.source_id): source for source in sources}
    groups: list[str] = []
    for suggestion in suggestions:
        display_text = suggestion.text.replace("\n", "\n  ")
        if display_text.startswith("## "):
            display_text = f"\\{display_text}"
        lines = [f"### {suggestion.wall_time:%H:%M:%S}"]
        if suggestion.assembled_question is not None:
            display_question = suggestion.assembled_question.replace("\n", "\n  ")
            lines.extend((f"Question: {display_question}", ""))
        lines.append(display_text)
        if suggestion.knowledge_source_ids:
            lines.extend(("", "Sources:"))
            for source_id in suggestion.knowledge_source_ids:
                source = by_id.get((suggestion.request_id, source_id))
                if source is None:
                    lines.append(f"- [{source_id}]")
                    continue
                heading = " > ".join(source.heading_path).replace("\n", " ")
                suffix = f" > {heading}" if heading else ""
                source_path = source.relative_path.replace("\n", " ")
                lines.append(f"- [{source_id}] {source_path}{suffix}")
        groups.append("\n".join(lines))
    return "\n\n".join(groups)


def _display_memory(
    snapshot: MeetingMemorySnapshotV1, ledger: TranscriptLedgerStateV1
) -> str:
    labels = {
        "decision": "Decision",
        "action": "Action",
        "open_question": "Open Question",
        "entity": "Entity",
    }
    lines: list[str] = []
    for item in snapshot.items:
        rendered: list[str] = []
        for anchor in item.anchors:
            span = resolve_memory_anchor(ledger, anchor).replace("\n", "\n  ")
            rendered.append(
                f"[{str(anchor.session_id)[:8]}… / {anchor.utterance_id}]: {span}"
            )
        lines.append(f"- {labels[item.kind.value]} " + " | ".join(rendered))
    return "\n".join(lines)


def render_meeting_markdown(snapshot: MeetingDocumentSnapshot) -> str:
    suggestion_state = SuggestionStateV1(
        ledger_generation=snapshot.ledger.ledger_generation,
        suggestions=snapshot.suggestions,
        sources=snapshot.sources,
    )
    sections = [
        "---",
        _frontmatter(snapshot),
        "---",
        "",
        f"# {snapshot.title}",
        "",
        "## Transcript",
        _display_transcript(snapshot.ledger),
        "",
        "## Transcript State",
        "```json",
        canonical_json(snapshot.ledger),
        "```",
        "",
        "## Suggestions",
        _display_suggestions(snapshot.suggestions, snapshot.sources),
        "",
        "## Suggestions State",
        "```json",
        canonical_json(suggestion_state),
        "```",
        "",
        "## Meeting Memory",
        _display_memory(snapshot.memory_snapshot, snapshot.ledger),
        "",
        "## Meeting Memory State",
        "```json",
        canonical_json(snapshot.memory_snapshot),
        "```",
        "",
    ]
    return "\n".join(sections)


def _load_frontmatter(markdown: str) -> dict[str, object]:
    if not markdown.startswith("---\n"):
        raise MarkdownStateError("transcript_state_unavailable")
    closing = markdown.find("\n---\n", 4)
    if closing < 0:
        raise MarkdownStateError("transcript_state_unavailable")
    try:
        loaded = yaml.safe_load(markdown[4:closing])
    except yaml.YAMLError as error:
        raise MarkdownStateError("transcript_state_unavailable") from error
    if not isinstance(loaded, dict) or not all(isinstance(key, str) for key in loaded):
        raise MarkdownStateError("transcript_state_unavailable")
    return loaded


def meeting_id_from_markdown(markdown: str) -> str:
    meeting_id = _load_frontmatter(markdown).get("meeting_id")
    if not isinstance(meeting_id, str) or not meeting_id:
        raise MarkdownStateError("transcript_state_unavailable")
    return meeting_id


def _canonical_block(markdown: str, heading: str) -> dict[str, object]:
    marker = f"## {heading}\n"
    if markdown.count(marker) != 1:
        raise ValueError("canonical state section must occur exactly once")
    start = markdown.index(marker) + len(marker)
    end = markdown.find("\n## ", start)
    section = markdown[start:] if end < 0 else markdown[start:end]
    match = re.fullmatch(r"```json\n([^\n]*(?:\n[^\n]*)*)\n```\n?", section)
    if match is None:
        raise ValueError("canonical state section must contain one JSON fence")
    encoded = match.group(1)
    try:
        loaded = json.loads(encoded)
    except json.JSONDecodeError as error:
        raise ValueError("canonical state is not JSON") from error
    if not isinstance(loaded, dict):
        raise ValueError("canonical state must be an object")
    canonical = json.dumps(
        loaded,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    if canonical != encoded:
        raise ValueError("state JSON must be canonical")
    return loaded


def _versioned(
    value: dict[str, object],
    migrations: dict[int, Callable[[dict[str, object]], Any]],
) -> Any:
    version = value.get("schema_version")
    if type(version) is not int or version not in migrations:
        raise ValueError("unknown state schema version")
    return migrations[version](value)


_TRANSCRIPT_MIGRATIONS: dict[int, Callable[[dict[str, object]], TranscriptLedgerStateV1]] = {
    1: TranscriptLedgerStateV1.model_validate,
}
_SUGGESTION_MIGRATIONS: dict[int, Callable[[dict[str, object]], SuggestionStateV1]] = {
    1: SuggestionStateV1.model_validate,
}
_MEMORY_MIGRATIONS: dict[int, Callable[[dict[str, object]], MeetingMemorySnapshotV1]] = {
    1: MeetingMemorySnapshotV1.model_validate,
}


def parse_meeting_markdown(
    path: Path, markdown: str, *, expected_meeting_id: str
) -> RecoveredMeeting:
    metadata = _load_frontmatter(markdown)
    if metadata.get("meeting_id") != expected_meeting_id:
        raise MarkdownStateError("meeting_not_found")
    try:
        ledger_raw = _canonical_block(markdown, "Transcript State")
        ledger = _versioned(ledger_raw, _TRANSCRIPT_MIGRATIONS)
        generation = metadata["ledger_generation"]
        if type(generation) is not int or generation != ledger.ledger_generation:
            raise ValueError("frontmatter generation does not match ledger")
        front_final = (
            FinalRevisionCursor.model_validate(metadata["last_final_revision_cursor"])
            if metadata.get("last_final_revision_cursor") is not None
            else None
        )
        front_suggestion = (
            SuggestionCursor.model_validate(metadata["completed_suggestion_cursor"])
            if metadata.get("completed_suggestion_cursor") is not None
            else None
        )
        if front_final != ledger.last_final_revision_cursor:
            raise ValueError("frontmatter final cursor does not match ledger")
        if front_suggestion != ledger.completed_suggestion_cursor:
            raise ValueError("frontmatter suggestion cursor does not match ledger")
    except (KeyError, TypeError, ValueError) as error:
        raise MarkdownStateError("transcript_state_unavailable") from error

    warnings: list[str] = []
    try:
        suggestion_raw = _canonical_block(markdown, "Suggestions State")
        suggestion_state = _versioned(suggestion_raw, _SUGGESTION_MIGRATIONS)
        if suggestion_state.ledger_generation != ledger.ledger_generation:
            raise ValueError("suggestion generation does not match ledger")
        suggestions = suggestion_state.suggestions
        sources = suggestion_state.sources
        cursor = ledger.completed_suggestion_cursor
        if cursor is not None and not any(
            suggestion.session_id == cursor.session_id
            and suggestion.trigger_utterance_id == cursor.trigger_utterance_id
            and suggestion.trigger_revision == cursor.trigger_revision
            and suggestion.end_sequence == cursor.end_sequence
            for suggestion in suggestions
        ):
            raise ValueError("suggestion cursor is missing from suggestion state")
    except (TypeError, ValueError):
        suggestions = ()
        sources = ()
        warnings.append("suggestion_state_unavailable")

    try:
        memory_raw = _canonical_block(markdown, "Meeting Memory State")
        memory_snapshot = _versioned(memory_raw, _MEMORY_MIGRATIONS)
        validate_memory_snapshot(memory_snapshot, ledger)
    except (TypeError, ValueError):
        memory_snapshot = None
        warnings.append("memory_snapshot_unavailable")

    try:
        return RecoveredMeeting.model_validate(
            {
                "path": path,
                "meeting_id": expected_meeting_id,
                "series_id": metadata.get("series_id", expected_meeting_id),
                "segment_number": metadata.get("segment_number", 1),
                "previous_segment_id": metadata.get("previous_segment_id"),
                "next_segment_id": metadata.get("next_segment_id"),
                "continuation_reason": metadata.get("continuation_reason"),
                "known_segment_ids": (expected_meeting_id,),
                "title": metadata["title"],
                "started_at": metadata["started_at"],
                "ended_at": metadata.get("ended_at"),
                "answer_language": metadata["answer_language"],
                "knowledge_index_version": metadata["knowledge_index_version"],
                "asr_model": metadata["asr_model"],
                "llm_model": metadata["llm_model"],
                "ledger_generation": ledger.ledger_generation,
                "ledger": ledger,
                "suggestions": suggestions,
                "sources": sources,
                "memory_snapshot": memory_snapshot,
                "last_final_revision_cursor": ledger.last_final_revision_cursor,
                "completed_suggestion_cursor": ledger.completed_suggestion_cursor,
                "warnings": tuple(warnings),
            }
        )
    except (KeyError, TypeError, ValueError) as error:
        raise MarkdownStateError("transcript_state_unavailable") from error


def resolve_continuation_chain(
    recovered: RecoveredMeeting,
    candidates: Sequence[tuple[Path, str]],
) -> RecoveredMeeting:
    documents: dict[str, list[tuple[Path, str]]] = {}
    for path, markdown in candidates:
        try:
            identifier = meeting_id_from_markdown(markdown)
        except MarkdownStateError:
            continue
        documents.setdefault(identifier, []).append((path, markdown))

    def invalid_chain() -> MarkdownStateError:
        return MarkdownStateError("meeting_continuation_chain_invalid")

    def load(identifier: str) -> RecoveredMeeting:
        matches = documents.get(identifier, ())
        if len(matches) != 1:
            raise invalid_chain()
        path, markdown = matches[0]
        try:
            return parse_meeting_markdown(
                path,
                markdown,
                expected_meeting_id=identifier,
            )
        except MarkdownStateError as error:
            raise invalid_chain() from error

    if len(documents.get(recovered.meeting_id, ())) != 1:
        raise invalid_chain()
    resolved = {recovered.meeting_id: recovered}
    cursor = recovered
    while cursor.previous_segment_id is not None:
        previous_id = cursor.previous_segment_id
        if previous_id in resolved:
            raise invalid_chain()
        previous = load(previous_id)
        _validate_continuation_pair(previous, cursor)
        resolved[previous_id] = previous
        cursor = previous
    if cursor.segment_number != 1 or cursor.meeting_id != recovered.series_id:
        raise invalid_chain()

    cursor = recovered
    while cursor.next_segment_id is not None:
        next_id = cursor.next_segment_id
        if next_id in resolved:
            raise invalid_chain()
        following = load(next_id)
        _validate_continuation_pair(cursor, following)
        resolved[next_id] = following
        cursor = following
    ordered = tuple(
        item.meeting_id
        for item in sorted(
            resolved.values(),
            key=lambda item: item.segment_number,
        )
    )
    return recovered.model_copy(update={"known_segment_ids": ordered})


def _validate_continuation_pair(
    previous: RecoveredMeeting,
    following: RecoveredMeeting,
) -> None:
    if (
        previous.series_id != following.series_id
        or previous.segment_number + 1 != following.segment_number
        or previous.next_segment_id != following.meeting_id
        or following.previous_segment_id != previous.meeting_id
        or previous.continuation_reason != following.continuation_reason
    ):
        raise MarkdownStateError("meeting_continuation_chain_invalid")
