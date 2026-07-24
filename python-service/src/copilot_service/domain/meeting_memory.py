from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime
from enum import Enum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from copilot_service.domain.models import AudioChannel, FinalRevisionCursor, SuggestionCursor


_SHA256 = re.compile(r"[0-9a-f]{64}")
_MAX_MEMORY_ITEMS = 128
_MAX_ANCHORS_PER_ITEM = 8
NonNegativeInt = Annotated[int, Field(ge=0, strict=True)]
PositiveInt = Annotated[int, Field(gt=0, strict=True)]


class _PersistenceModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def normalize_final_text(value: str) -> str:
    normalized = unicodedata.normalize("NFC", value).strip()
    if not normalized:
        raise ValueError("final text must not be empty")
    return normalized


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class TranscriptLedgerEntryV1(_PersistenceModel):
    session_id: UUID
    utterance_id: Annotated[str, Field(min_length=1, max_length=512)]
    channel: AudioChannel
    revision: NonNegativeInt
    first_sequence: NonNegativeInt
    end_sequence: NonNegativeInt
    capture_start_monotonic_ns: NonNegativeInt
    capture_end_monotonic_ns: NonNegativeInt
    wall_time: datetime
    language: Annotated[str, Field(min_length=1, max_length=64)]
    confidence: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)] | None = None
    text: Annotated[str, Field(min_length=1)]
    text_sha256: str

    @field_validator("wall_time")
    @classmethod
    def validate_wall_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("wall_time must be timezone-aware")
        return value

    @field_validator("text_sha256")
    @classmethod
    def validate_sha256(cls, value: str) -> str:
        if not _SHA256.fullmatch(value):
            raise ValueError("text_sha256 must be a lowercase SHA-256")
        return value

    @model_validator(mode="after")
    def validate_entry(self) -> TranscriptLedgerEntryV1:
        if self.first_sequence > self.end_sequence:
            raise ValueError("first_sequence must not exceed end_sequence")
        if self.capture_start_monotonic_ns > self.capture_end_monotonic_ns:
            raise ValueError("capture start must not exceed capture end")
        if self.text != normalize_final_text(self.text):
            raise ValueError("text must be normalized NFC final text")
        if self.text_sha256 != sha256_text(self.text):
            raise ValueError("text_sha256 does not match text")
        return self


class TranscriptLedgerStateV1(_PersistenceModel):
    schema_version: Literal[1] = 1
    ledger_generation: NonNegativeInt = 0
    last_final_revision_cursor: FinalRevisionCursor | None = None
    completed_suggestion_cursor: SuggestionCursor | None = None
    entries: tuple[TranscriptLedgerEntryV1, ...] = ()

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version(cls, value: object) -> object:
        if type(value) is not int or value != 1:
            raise ValueError("unsupported transcript ledger schema version")
        return value

    @field_validator(
        "last_final_revision_cursor", "completed_suggestion_cursor", mode="before"
    )
    @classmethod
    def validate_raw_cursor(cls, value: object) -> object:
        if isinstance(value, dict):
            integer_keys = (
                ("revision", "end_sequence")
                if "utterance_id" in value
                else ("trigger_revision", "end_sequence")
            )
            if any(type(value.get(key)) is not int for key in integer_keys):
                raise ValueError("persisted cursors require exact integer fields")
        return value

    @model_validator(mode="after")
    def validate_ledger(self) -> TranscriptLedgerStateV1:
        identities: set[tuple[UUID, str, int]] = set()
        previous: dict[tuple[UUID, AudioChannel], TranscriptLedgerEntryV1] = {}
        entries_by_identity: dict[tuple[UUID, str, int], TranscriptLedgerEntryV1] = {}
        for entry in self.entries:
            identity = (entry.session_id, entry.utterance_id, entry.revision)
            if identity in identities:
                raise ValueError("ledger entry identities must be unique")
            identities.add(identity)
            entries_by_identity[identity] = entry

            epoch_channel = (entry.session_id, entry.channel)
            earlier = previous.get(epoch_channel)
            if earlier is not None and (
                entry.first_sequence < earlier.first_sequence
                or entry.end_sequence < earlier.end_sequence
                or entry.capture_start_monotonic_ns < earlier.capture_start_monotonic_ns
                or entry.capture_end_monotonic_ns < earlier.capture_end_monotonic_ns
            ):
                raise ValueError("ledger bounds must be monotonic inside a capture epoch")
            previous[epoch_channel] = entry

        if self.last_final_revision_cursor is not None:
            final_cursor = self.last_final_revision_cursor
            target = entries_by_identity.get(
                (
                    final_cursor.session_id,
                    final_cursor.utterance_id,
                    final_cursor.revision,
                )
            )
            if target is None or target.end_sequence != final_cursor.end_sequence:
                raise ValueError("final cursor must identify an exact ledger entry")

        if self.completed_suggestion_cursor is not None:
            suggestion_cursor = self.completed_suggestion_cursor
            target = entries_by_identity.get(
                (
                    suggestion_cursor.session_id,
                    suggestion_cursor.trigger_utterance_id,
                    suggestion_cursor.trigger_revision,
                )
            )
            if target is None or target.end_sequence != suggestion_cursor.end_sequence:
                raise ValueError("suggestion cursor must identify an exact ledger entry")
        return self


class MemoryAnchorV1(_PersistenceModel):
    session_id: UUID
    utterance_id: Annotated[str, Field(min_length=1, max_length=512)]
    start_char: NonNegativeInt
    end_char: PositiveInt
    span_sha256: str

    @field_validator("span_sha256")
    @classmethod
    def validate_sha256(cls, value: str) -> str:
        if not _SHA256.fullmatch(value):
            raise ValueError("span_sha256 must be a lowercase SHA-256")
        return value

    @model_validator(mode="after")
    def validate_span(self) -> MemoryAnchorV1:
        if self.start_char >= self.end_char:
            raise ValueError("memory span must be non-empty and half-open")
        return self


class MemoryItemKind(str, Enum):
    DECISION = "decision"
    ACTION = "action"
    OPEN_QUESTION = "open_question"
    ENTITY = "entity"


class MemoryItemV1(_PersistenceModel):
    kind: MemoryItemKind
    anchors: Annotated[tuple[MemoryAnchorV1, ...], Field(min_length=1, max_length=8)]

    @model_validator(mode="after")
    def validate_unique_anchors(self) -> MemoryItemV1:
        identities = {
            (
                anchor.session_id,
                anchor.utterance_id,
                anchor.start_char,
                anchor.end_char,
                anchor.span_sha256,
            )
            for anchor in self.anchors
        }
        if len(identities) != len(self.anchors):
            raise ValueError("memory item anchors must be unique")
        return self


class MeetingMemorySnapshotV1(_PersistenceModel):
    schema_version: Literal[1] = 1
    ledger_generation: NonNegativeInt
    items: Annotated[tuple[MemoryItemV1, ...], Field(max_length=128)] = ()

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version(cls, value: object) -> object:
        if type(value) is not int or value != 1:
            raise ValueError("unsupported meeting memory schema version")
        return value


def _latest_entry_by_utterance(
    ledger: TranscriptLedgerStateV1,
) -> dict[tuple[UUID, str], TranscriptLedgerEntryV1]:
    result: dict[tuple[UUID, str], TranscriptLedgerEntryV1] = {}
    for entry in ledger.entries:
        key = (entry.session_id, entry.utterance_id)
        current = result.get(key)
        if current is None or entry.revision > current.revision:
            result[key] = entry
    return result


def resolve_memory_anchor(
    ledger: TranscriptLedgerStateV1, anchor: MemoryAnchorV1
) -> str:
    entry = _latest_entry_by_utterance(ledger).get((anchor.session_id, anchor.utterance_id))
    if entry is None:
        raise ValueError("memory anchor does not identify a ledger utterance")
    if anchor.end_char > len(entry.text):
        raise ValueError("memory anchor exceeds ledger text")
    span = entry.text[anchor.start_char : anchor.end_char]
    if sha256_text(span) != anchor.span_sha256:
        raise ValueError("memory anchor hash does not match ledger span")
    return span


def validate_memory_snapshot(
    snapshot: MeetingMemorySnapshotV1, ledger: TranscriptLedgerStateV1
) -> None:
    if snapshot.ledger_generation != ledger.ledger_generation:
        raise ValueError("memory snapshot generation does not match ledger")
    if len(snapshot.items) > _MAX_MEMORY_ITEMS:
        raise ValueError("memory snapshot exceeds item bound")
    for item in snapshot.items:
        if len(item.anchors) > _MAX_ANCHORS_PER_ITEM:
            raise ValueError("memory item exceeds anchor bound")
        for anchor in item.anchors:
            resolve_memory_anchor(ledger, anchor)
