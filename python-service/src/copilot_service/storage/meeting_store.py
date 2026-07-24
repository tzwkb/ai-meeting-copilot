from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import unicodedata
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TypeVar, cast

from copilot_service.clock import Clock
from copilot_service.domain.meeting_memory import (
    MeetingMemorySnapshotV1,
    TranscriptLedgerEntryV1,
    TranscriptLedgerStateV1,
    normalize_final_text,
    sha256_text,
    validate_memory_snapshot,
)
from copilot_service.domain.models import (
    FinalRevisionCursor,
    SuggestionCursor,
    SuggestionEvent,
    TranscriptEvent,
)
from copilot_service.storage.atomic import atomic_replace
from copilot_service.storage.autosave import AutosaveScheduler
from copilot_service.storage.meeting_markdown import (
    ContinuationReason,
    MarkdownStateError,
    MeetingDocumentSnapshot,
    PersistedSourceRefV1,
    PersistedSuggestionV1,
    RecoveredMeeting,
    meeting_id_from_markdown,
    parse_meeting_markdown,
    render_meeting_markdown,
    resolve_continuation_chain,
)
from copilot_service.vector.models import SourceRef


AtomicWriter = Callable[[Path, str], Awaitable[None]]
_T = TypeVar("_T")
_INVALID_FILENAME = re.compile(r"[/:\\?*\"<>|\x00-\x1f\x7f]+")
_CONTINUATION_REASONS = {"meeting_memory_limit"}


class StorageCheckpointError(RuntimeError):
    def __init__(self, code: str, *, retryable: bool = True) -> None:
        self.code = code
        self.retryable = retryable
        super().__init__(code)


class MeetingRecoveryError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class _SegmentState:
    meeting_id: str
    series_id: str
    segment_number: int
    previous_segment_id: str | None
    next_segment_id: str | None
    continuation_reason: ContinuationReason | None
    title: str
    started_at: datetime
    ended_at: datetime | None
    inprogress_path: Path
    archive_path: Path
    ledger: TranscriptLedgerStateV1
    suggestions: tuple[PersistedSuggestionV1, ...]
    sources: tuple[PersistedSourceRefV1, ...]
    memory_snapshot: MeetingMemorySnapshotV1
    transcript_bytes: int
    known_segment_ids: tuple[str, ...]


async def _default_atomic_writer(path: Path, data: str) -> None:
    await asyncio.to_thread(atomic_replace, path, data)


async def _settle_before_cancelling(awaitable: Awaitable[_T]) -> _T:
    future = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError as cancellation:
        if future.done():
            raise
        while not future.done():
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                if future.done():
                    break
            except BaseException:
                break
        if not future.cancelled():
            future.exception()
        raise cancellation


async def _finish_despite_cancellation(awaitable: Awaitable[_T]) -> _T:
    future = asyncio.ensure_future(awaitable)
    while True:
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            if future.done():
                return future.result()


def _validate_meeting_id(value: str) -> str:
    if (
        not value
        or len(value) > 256
        or "/" in value
        or "\\" in value
        or value in {".", ".."}
        or any(ord(character) < 32 for character in value)
    ):
        raise ValueError("meeting_id must be a server-issued identifier, not a path")
    return value


def _safe_title(value: str, started_at: datetime) -> str:
    normalized = unicodedata.normalize("NFC", value).replace("\n", " ").replace("\r", " ")
    normalized = _INVALID_FILENAME.sub("-", normalized)
    normalized = " ".join(normalized.split()).strip(" .-")
    if not normalized:
        normalized = f"Meeting {started_at:%H%M}"
    return normalized[:120].rstrip(" .-")


def _same_transcript_event(entry: TranscriptLedgerEntryV1, event: TranscriptEvent) -> bool:
    try:
        text = normalize_final_text(event.text)
    except ValueError:
        return False
    return (
        entry.session_id == event.session_id
        and entry.utterance_id == event.utterance_id
        and entry.channel == event.channel
        and entry.revision == event.revision
        and entry.first_sequence == event.start_sequence
        and entry.end_sequence == event.end_sequence
        and entry.capture_start_monotonic_ns == event.capture_start_monotonic_ns
        and entry.capture_end_monotonic_ns == event.capture_end_monotonic_ns
        and entry.language == event.language
        and entry.confidence == event.confidence
        and entry.text == text
        and entry.text_sha256 == sha256_text(text)
    )


def _same_suggestion_event(suggestion: PersistedSuggestionV1, event: SuggestionEvent) -> bool:
    return (
        suggestion.session_id == event.session_id
        and suggestion.trigger_utterance_id == event.utterance_id
        and suggestion.trigger_revision == event.revision
        and suggestion.request_id == event.request_id
        and suggestion.text == event.text
        and suggestion.evidence_status == event.evidence_status
        and suggestion.knowledge_source_ids == event.knowledge_source_ids
        and suggestion.meeting_refs == event.meeting_refs
        and suggestion.degraded == event.degraded
        and suggestion.end_sequence == event.end_sequence
        and suggestion.assembly_id == event.assembly_id
        and suggestion.assembly_revision == event.assembly_revision
        and suggestion.assembled_question == event.assembled_question
    )


class MeetingStore:
    def __init__(
        self,
        *,
        output_root: Path,
        clock: Clock,
        meeting_id: str,
        answer_language: str,
        knowledge_index_version: str,
        asr_model: str,
        llm_model: str,
        atomic_writer: AtomicWriter | None = None,
        finalize_timeout_seconds: float = 1.0,
        maximum_events: int = 10_000,
        maximum_transcript_bytes: int = 16 * 1024 * 1024,
    ) -> None:
        if (
            finalize_timeout_seconds <= 0
            or maximum_events <= 0
            or maximum_transcript_bytes <= 0
        ):
            raise ValueError("meeting store bounds and timeout must be positive")
        self._output_root = Path(output_root).resolve()
        self._clock = clock
        self._meeting_id = _validate_meeting_id(meeting_id)
        self._series_id = self._meeting_id
        self._segment_number = 1
        self._previous_segment_id: str | None = None
        self._next_segment_id: str | None = None
        self._continuation_reason: ContinuationReason | None = None
        self._known_segment_ids = {self._meeting_id}
        self._answer_language = answer_language
        self._knowledge_index_version = knowledge_index_version
        self._asr_model = asr_model
        self._llm_model = llm_model
        self._finalize_timeout_seconds = finalize_timeout_seconds
        self._maximum_events = maximum_events
        self._maximum_transcript_bytes = maximum_transcript_bytes
        self.atomic_writer: AtomicWriter = atomic_writer or _default_atomic_writer
        self._state_lock = asyncio.Lock()
        self._operation_lock = asyncio.Lock()
        self._fatal_error_code: str | None = None
        self._started = False
        self._finalized = False
        self._title = ""
        self._started_at: datetime | None = None
        self._ended_at: datetime | None = None
        self._inprogress_path: Path | None = None
        self._archive_path: Path | None = None
        self._ledger = TranscriptLedgerStateV1()
        self._suggestions: tuple[PersistedSuggestionV1, ...] = ()
        self._sources: tuple[PersistedSourceRefV1, ...] = ()
        self._memory_snapshot = MeetingMemorySnapshotV1(ledger_generation=0)
        self._transcript_bytes = 0
        self._autosave = AutosaveScheduler(clock=clock, save=self._write_checkpoint)

    @property
    def autosave(self) -> AutosaveScheduler:
        return self._autosave

    @property
    def meeting_id(self) -> str:
        return self._meeting_id

    @property
    def series_id(self) -> str:
        return self._series_id

    @property
    def segment_number(self) -> int:
        return self._segment_number

    @property
    def previous_segment_id(self) -> str | None:
        return self._previous_segment_id

    @property
    def next_segment_id(self) -> str | None:
        return self._next_segment_id

    @property
    def ledger(self) -> TranscriptLedgerStateV1:
        return self._ledger

    @property
    def ledger_generation(self) -> int:
        return self._ledger.ledger_generation

    @property
    def inprogress_path(self) -> Path | None:
        return self._inprogress_path

    async def start(self, title: str) -> None:
        if self._started:
            raise RuntimeError("meeting store already started")
        started_at = self._clock.wall_now()
        if started_at.tzinfo is None or started_at.utcoffset() is None:
            raise ValueError("meeting wall clock must be timezone-aware")
        safe_title = _safe_title(title, started_at)
        inprogress, archive = self._allocate_paths(
            safe_title, started_at, self._meeting_id
        )
        self._title = safe_title
        self._started_at = started_at
        self._inprogress_path = inprogress
        self._archive_path = archive
        self._started = True
        await self._autosave.start()
        self._autosave.mark_dirty()

    async def continue_segment(self, *, meeting_id: str, reason: str) -> Path:
        self._ensure_started()
        next_id = _validate_meeting_id(meeting_id)
        if reason not in _CONTINUATION_REASONS:
            raise ValueError("unsupported continuation reason")
        async with self._operation_lock:
            self._ensure_started()
            if next_id in self._known_segment_ids:
                raise ValueError("continued meeting_id must be unique")
            return await self._continue_segment_locked(
                next_id,
                cast(ContinuationReason, reason),
            )

    async def requires_continuation(self, event: TranscriptEvent) -> bool:
        self._ensure_started()
        if event.type != "transcript_final":
            raise ValueError("only final transcript events may be persisted")
        async with self._operation_lock:
            return self._requires_continuation_locked(event)

    async def append_transcript(self, event: TranscriptEvent) -> bool:
        self._ensure_started()
        if event.type != "transcript_final":
            raise ValueError("only final transcript events may be persisted")
        async with self._operation_lock:
            return await self._append_transcript_locked(event)

    async def _append_transcript_locked(self, event: TranscriptEvent) -> bool:
        self._ensure_started()
        if event.type != "transcript_final":
            raise ValueError("only final transcript events may be persisted")
        if self._requires_continuation_locked(event):
            raise StorageCheckpointError("meeting_segment_limit")
        identity = (event.session_id, event.utterance_id, event.revision)
        async with self._state_lock:
            for existing in self._ledger.entries:
                if (existing.session_id, existing.utterance_id, existing.revision) != identity:
                    continue
                if _same_transcript_event(existing, event):
                    return False
                raise ValueError("transcript identity conflicts with persisted final")
            text = normalize_final_text(event.text)
            entry = TranscriptLedgerEntryV1(
                session_id=event.session_id,
                utterance_id=event.utterance_id,
                channel=event.channel,
                revision=event.revision,
                first_sequence=event.start_sequence,
                end_sequence=event.end_sequence,
                capture_start_monotonic_ns=event.capture_start_monotonic_ns,
                capture_end_monotonic_ns=event.capture_end_monotonic_ns,
                wall_time=self._clock.wall_now(),
                language=event.language,
                confidence=event.confidence,
                text=text,
                text_sha256=sha256_text(text),
            )
            generation = self._ledger.ledger_generation + 1
            ledger = TranscriptLedgerStateV1(
                ledger_generation=generation,
                last_final_revision_cursor=FinalRevisionCursor(
                    session_id=event.session_id,
                    utterance_id=event.utterance_id,
                    revision=event.revision,
                    end_sequence=event.end_sequence,
                ),
                completed_suggestion_cursor=self._ledger.completed_suggestion_cursor,
                entries=(*self._ledger.entries, entry),
            )
            self._ledger = ledger
            self._memory_snapshot = self._rebased_memory(ledger)
            self._transcript_bytes += len(text.encode("utf-8"))
        self._autosave.mark_dirty()
        return True

    async def append_suggestion(
        self,
        event: SuggestionEvent,
        *,
        source_refs: Sequence[SourceRef] = (),
    ) -> bool:
        origin_meeting_id = self._meeting_id
        async with self._operation_lock:
            self._ensure_started()
            if origin_meeting_id != self._meeting_id:
                return False
            return await self._append_suggestion_locked(
                event,
                source_refs=source_refs,
            )

    async def _append_suggestion_locked(
        self,
        event: SuggestionEvent,
        *,
        source_refs: Sequence[SourceRef] = (),
    ) -> bool:
        self._ensure_started()
        if event.type != "suggestion_final":
            raise ValueError("only final suggestion events may be persisted")
        identity = (event.session_id, event.utterance_id, event.revision)
        async with self._state_lock:
            matching_entry = next(
                (
                    entry
                    for entry in self._ledger.entries
                    if (entry.session_id, entry.utterance_id, entry.revision) == identity
                ),
                None,
            )
            if matching_entry is None or matching_entry.end_sequence != event.end_sequence:
                raise ValueError("suggestion trigger must identify an exact ledger final")
            replacement_index: int | None = None
            replaced_request_id: str | None = None
            for index, existing in enumerate(self._suggestions):
                existing_identity = (
                    existing.session_id,
                    existing.trigger_utterance_id,
                    existing.trigger_revision,
                )
                if existing_identity != identity:
                    continue
                if _same_suggestion_event(existing, event):
                    return False
                if existing.request_id == event.request_id:
                    raise ValueError("suggestion identity conflicts with persisted final")
                replacement_index = index
                replaced_request_id = existing.request_id
                break

            supplied_source_ids = tuple(source.source_id for source in source_refs)
            if supplied_source_ids != event.knowledge_source_ids:
                raise ValueError("source references must match suggestion knowledge source IDs")
            if len(supplied_source_ids) != len(set(supplied_source_ids)):
                raise ValueError("source references must have unique IDs")
            persisted = PersistedSuggestionV1(
                session_id=event.session_id,
                trigger_utterance_id=event.utterance_id,
                trigger_revision=event.revision,
                request_id=event.request_id,
                wall_time=self._clock.wall_now(),
                text=event.text,
                evidence_status=event.evidence_status,
                knowledge_source_ids=event.knowledge_source_ids,
                meeting_refs=event.meeting_refs,
                degraded=event.degraded,
                end_sequence=event.end_sequence,
                assembly_id=event.assembly_id,
                assembly_revision=event.assembly_revision,
                assembled_question=event.assembled_question,
            )
            persisted_sources = tuple(
                PersistedSourceRefV1.from_source_ref(
                    source, request_id=event.request_id
                )
                for source in source_refs
            )
            if replacement_index is None:
                suggestions = (*self._suggestions, persisted)
                sources = (*self._sources, *persisted_sources)
            else:
                updated = list(self._suggestions)
                updated[replacement_index] = persisted
                suggestions = tuple(updated)
                sources = (
                    *(
                        source
                        for source in self._sources
                        if source.request_id != replaced_request_id
                    ),
                    *persisted_sources,
                )
            generation = self._ledger.ledger_generation + 1
            ledger = TranscriptLedgerStateV1(
                ledger_generation=generation,
                last_final_revision_cursor=self._ledger.last_final_revision_cursor,
                completed_suggestion_cursor=SuggestionCursor(
                    session_id=event.session_id,
                    trigger_utterance_id=event.utterance_id,
                    trigger_revision=event.revision,
                    end_sequence=event.end_sequence,
                ),
                entries=self._ledger.entries,
            )
            self._ledger = ledger
            self._suggestions = suggestions
            self._sources = sources
            self._memory_snapshot = self._rebased_memory(ledger)
        self._autosave.mark_dirty()
        return True

    async def update_memory_snapshot(
        self,
        snapshot: MeetingMemorySnapshotV1,
        ledger_generation: int,
    ) -> bool:
        origin_meeting_id = self._meeting_id
        async with self._operation_lock:
            self._ensure_started()
            if origin_meeting_id != self._meeting_id:
                return False
            return await self._update_memory_snapshot_locked(
                snapshot,
                ledger_generation,
            )

    async def _update_memory_snapshot_locked(
        self,
        snapshot: MeetingMemorySnapshotV1,
        ledger_generation: int,
    ) -> bool:
        self._ensure_started()
        async with self._state_lock:
            if (
                ledger_generation != self._ledger.ledger_generation
                or snapshot.ledger_generation != self._ledger.ledger_generation
            ):
                return False
            validate_memory_snapshot(snapshot, self._ledger)
            self._memory_snapshot = snapshot
        self._autosave.mark_dirty()
        return True

    async def set_answer_language(self, language: str) -> None:
        async with self._operation_lock:
            await self._set_answer_language_locked(language)

    async def _set_answer_language_locked(self, language: str) -> None:
        self._ensure_started()
        if language not in {"auto", "zh", "en"}:
            raise ValueError("unsupported answer language")
        async with self._state_lock:
            if self._answer_language == language:
                return
            self._answer_language = language
        self._autosave.mark_dirty()

    async def checkpoint(self, force: bool = False) -> bool:
        async with self._operation_lock:
            return await self._checkpoint_locked(force)

    async def _checkpoint_locked(self, force: bool = False) -> bool:
        self._ensure_started()
        if not force and not self._autosave.dirty:
            return True
        return await self._autosave.force("forced_checkpoint" if force else "checkpoint")

    async def pause(self) -> bool:
        async with self._operation_lock:
            self._ensure_started()
            return await self._autosave.force("pause")

    async def finalize(self) -> Path:
        async with self._operation_lock:
            return await self._finalize_locked()

    async def _finalize_locked(self) -> Path:
        self._ensure_started()
        if self._finalized:
            if self._archive_path is None:
                raise RuntimeError("finalized meeting is missing archive path")
            return self._archive_path
        async with self._state_lock:
            if self._ended_at is None:
                self._ended_at = self._clock.wall_now()
                self._autosave.mark_dirty()
        try:
            saved = await asyncio.wait_for(
                self._autosave.force("finalize"),
                timeout=self._finalize_timeout_seconds,
            )
        except TimeoutError as error:
            raise StorageCheckpointError("storage_checkpoint_timeout") from error
        if not saved:
            raise StorageCheckpointError(
                self._autosave.last_error_code or "storage_write_failed"
            )
        inprogress = self._inprogress_path
        archive = self._archive_path
        if inprogress is None or archive is None:
            raise StorageCheckpointError("storage_archive_failed")
        try:
            await asyncio.to_thread(self._rename_and_fsync, inprogress, archive)
        except OSError as error:
            raise StorageCheckpointError("storage_archive_failed") from error
        self._inprogress_path = None
        self._finalized = True
        await self._autosave.stop(final_checkpoint=False)
        return archive

    async def stop(self, final_checkpoint: bool) -> None:
        async with self._operation_lock:
            await self._stop_locked(final_checkpoint)

    async def _stop_locked(self, final_checkpoint: bool) -> None:
        if final_checkpoint:
            self._ensure_not_poisoned()
        if not self._started or not self._autosave.running:
            return
        if final_checkpoint:
            saved = await self._autosave.force("normal_shutdown")
            await self._autosave.stop(final_checkpoint=False)
            if not saved:
                raise StorageCheckpointError(
                    self._autosave.last_error_code or "storage_write_failed"
                )
            return
        await self._autosave.stop(final_checkpoint=False)

    async def restore(self, meeting_id: str) -> RecoveredMeeting:
        target_id = _validate_meeting_id(meeting_id)
        meetings_root = (self._output_root / "meetings").resolve()
        if not meetings_root.exists():
            raise MeetingRecoveryError("meeting_not_found")
        candidates = sorted(
            meetings_root.rglob("*.md"),
            key=lambda path: (not path.name.endswith(".inprogress.md"), str(path)),
        )
        for candidate in candidates:
            if not self._safe_candidate(candidate, meetings_root):
                continue
            try:
                markdown = await asyncio.to_thread(candidate.read_text, encoding="utf-8")
            except UnicodeDecodeError as error:
                raise MeetingRecoveryError("transcript_state_unavailable") from error
            try:
                candidate_id = meeting_id_from_markdown(markdown)
            except MarkdownStateError:
                continue
            if candidate_id != target_id:
                continue
            try:
                recovered = parse_meeting_markdown(
                    candidate,
                    markdown,
                    expected_meeting_id=target_id,
                )
            except MarkdownStateError as error:
                raise MeetingRecoveryError(error.code) from error
            return await self._resolve_continuation_chain(
                recovered,
                candidates,
                meetings_root,
            )
        raise MeetingRecoveryError("meeting_not_found")

    async def _resolve_continuation_chain(
        self,
        recovered: RecoveredMeeting,
        candidates: Sequence[Path],
        meetings_root: Path,
    ) -> RecoveredMeeting:
        documents: list[tuple[Path, str]] = []
        for candidate in candidates:
            if not self._safe_candidate(candidate, meetings_root):
                continue
            try:
                markdown = await asyncio.to_thread(
                    candidate.read_text,
                    encoding="utf-8",
                )
            except (OSError, UnicodeDecodeError):
                continue
            documents.append((candidate, markdown))
        try:
            return resolve_continuation_chain(recovered, documents)
        except MarkdownStateError as error:
            raise MeetingRecoveryError(error.code) from error

    async def resume(self, recovered: RecoveredMeeting) -> None:
        if self._started:
            raise RuntimeError("meeting store already started")
        if recovered.meeting_id != self._meeting_id:
            raise MeetingRecoveryError("meeting_id_mismatch")
        original_path = recovered.path
        if original_path.is_symlink():
            raise MeetingRecoveryError("meeting_path_invalid")
        path = original_path.resolve(strict=True)
        output_root = self._output_root.resolve(strict=True)
        try:
            path.relative_to(output_root)
        except ValueError as error:
            raise MeetingRecoveryError("meeting_path_invalid") from error
        if not path.name.endswith(".inprogress.md"):
            raise MeetingRecoveryError("meeting_path_invalid")
        self._title = recovered.title
        self._series_id = _validate_meeting_id(recovered.series_id)
        self._segment_number = recovered.segment_number
        self._previous_segment_id = recovered.previous_segment_id
        self._next_segment_id = recovered.next_segment_id
        self._continuation_reason = recovered.continuation_reason
        self._known_segment_ids = set(recovered.known_segment_ids)
        self._started_at = recovered.started_at
        self._ended_at = recovered.ended_at
        self._answer_language = recovered.answer_language
        self._knowledge_index_version = recovered.knowledge_index_version
        self._asr_model = recovered.asr_model
        self._llm_model = recovered.llm_model
        self._inprogress_path = path
        self._archive_path = path.with_name(
            path.name.removesuffix(".inprogress.md") + ".md"
        )
        self._ledger = recovered.ledger
        self._suggestions = recovered.suggestions
        self._sources = recovered.sources
        self._memory_snapshot = recovered.memory_snapshot or MeetingMemorySnapshotV1(
            ledger_generation=recovered.ledger_generation
        )
        self._transcript_bytes = sum(
            len(entry.text.encode("utf-8")) for entry in recovered.ledger.entries
        )
        self._started = True
        await self._autosave.start()

    async def _continue_segment_locked(
        self,
        next_id: str,
        reason: ContinuationReason,
    ) -> Path:
        self._ensure_started()
        if self._finalized:
            raise StorageCheckpointError("storage_continuation_failed")
        if not self._autosave.running:
            raise StorageCheckpointError("storage_continuation_failed")
        if (
            self._autosave.dirty
            or self._inprogress_path is None
            or not self._inprogress_path.exists()
        ):
            if not await _settle_before_cancelling(
                self._autosave.force("continuation_prepare")
            ):
                raise StorageCheckpointError(
                    self._autosave.last_error_code or "storage_write_failed"
                )
        old = self._capture_segment_state()
        try:
            original_markdown = await _settle_before_cancelling(
                asyncio.to_thread(
                    old.inprogress_path.read_text,
                    encoding="utf-8",
                )
            )
            next_started_at = self._clock.wall_now()
            next_inprogress, next_archive = self._allocate_paths(
                old.title, next_started_at, next_id
            )
        except (OSError, UnicodeError) as error:
            raise StorageCheckpointError("storage_continuation_failed") from error

        try:
            async with self._state_lock:
                self._ended_at = next_started_at
                self._next_segment_id = next_id
                self._continuation_reason = reason
                self._autosave.mark_dirty()
            if not await _settle_before_cancelling(
                self._autosave.force("continuation_finalize")
            ):
                raise StorageCheckpointError(
                    self._autosave.last_error_code or "storage_write_failed"
                )

            await _settle_before_cancelling(
                self._autosave.stop(final_checkpoint=False)
            )
            try:
                await _settle_before_cancelling(
                    asyncio.to_thread(
                        self._rename_and_fsync,
                        old.inprogress_path,
                        old.archive_path,
                    )
                )
            except OSError as error:
                raise StorageCheckpointError("storage_archive_failed") from error

            async with self._state_lock:
                generation = old.ledger.ledger_generation
                self._meeting_id = next_id
                self._known_segment_ids.add(next_id)
                self._segment_number = old.segment_number + 1
                self._previous_segment_id = old.meeting_id
                self._next_segment_id = None
                self._continuation_reason = reason
                self._started_at = next_started_at
                self._ended_at = None
                self._inprogress_path = next_inprogress
                self._archive_path = next_archive
                self._ledger = TranscriptLedgerStateV1(
                    ledger_generation=generation
                )
                self._suggestions = ()
                self._sources = ()
                self._memory_snapshot = MeetingMemorySnapshotV1(
                    ledger_generation=generation
                )
                self._transcript_bytes = 0
                self._finalized = False
                self._autosave.mark_dirty()
            await _settle_before_cancelling(self._autosave.start())
            if not await _settle_before_cancelling(
                self._autosave.force("continuation_start")
            ):
                raise StorageCheckpointError(
                    self._autosave.last_error_code or "storage_write_failed"
                )
        except BaseException:
            try:
                await _finish_despite_cancellation(
                    self._rollback_continuation(
                        old,
                        original_markdown,
                        next_inprogress,
                    )
                )
            except BaseException as rollback_error:
                self._fatal_error_code = "storage_continuation_rollback_failed"
                with contextlib.suppress(BaseException):
                    await _finish_despite_cancellation(
                        self._autosave.stop(final_checkpoint=False)
                    )
                raise StorageCheckpointError(
                    "storage_continuation_rollback_failed",
                    retryable=False,
                ) from rollback_error
            raise
        return old.archive_path

    async def _rollback_continuation(
        self,
        old: _SegmentState,
        original_markdown: str,
        next_inprogress: Path,
    ) -> None:
        await _settle_before_cancelling(
            self._autosave.stop(final_checkpoint=False)
        )
        try:
            await _settle_before_cancelling(
                asyncio.to_thread(next_inprogress.unlink)
            )
        except FileNotFoundError:
            pass
        archive_exists = old.archive_path.exists()
        inprogress_exists = old.inprogress_path.exists()
        if archive_exists:
            if inprogress_exists:
                raise OSError("continuation rollback paths are ambiguous")
            await _settle_before_cancelling(
                asyncio.to_thread(
                    self._rename_and_fsync,
                    old.archive_path,
                    old.inprogress_path,
                )
            )
        elif not inprogress_exists:
            raise FileNotFoundError(old.inprogress_path)
        await _settle_before_cancelling(
            asyncio.to_thread(
                atomic_replace,
                old.inprogress_path,
                original_markdown,
            )
        )
        self._restore_segment_state(old)
        await _settle_before_cancelling(self._autosave.start())

    def _capture_segment_state(self) -> _SegmentState:
        started_at = self._started_at
        inprogress = self._inprogress_path
        archive = self._archive_path
        if started_at is None or inprogress is None or archive is None:
            raise StorageCheckpointError("storage_continuation_failed")
        return _SegmentState(
            meeting_id=self._meeting_id,
            series_id=self._series_id,
            segment_number=self._segment_number,
            previous_segment_id=self._previous_segment_id,
            next_segment_id=self._next_segment_id,
            continuation_reason=self._continuation_reason,
            title=self._title,
            started_at=started_at,
            ended_at=self._ended_at,
            inprogress_path=inprogress,
            archive_path=archive,
            ledger=self._ledger,
            suggestions=self._suggestions,
            sources=self._sources,
            memory_snapshot=self._memory_snapshot,
            transcript_bytes=self._transcript_bytes,
            known_segment_ids=tuple(sorted(self._known_segment_ids)),
        )

    def _restore_segment_state(self, state: _SegmentState) -> None:
        self._meeting_id = state.meeting_id
        self._series_id = state.series_id
        self._segment_number = state.segment_number
        self._previous_segment_id = state.previous_segment_id
        self._next_segment_id = state.next_segment_id
        self._continuation_reason = state.continuation_reason
        self._title = state.title
        self._started_at = state.started_at
        self._ended_at = state.ended_at
        self._inprogress_path = state.inprogress_path
        self._archive_path = state.archive_path
        self._ledger = state.ledger
        self._suggestions = state.suggestions
        self._sources = state.sources
        self._memory_snapshot = state.memory_snapshot
        self._transcript_bytes = state.transcript_bytes
        self._known_segment_ids = set(state.known_segment_ids)
        self._finalized = False

    async def _write_checkpoint(self) -> None:
        async with self._state_lock:
            self._ensure_started()
            path = self._inprogress_path
            started_at = self._started_at
            if path is None or started_at is None:
                raise StorageCheckpointError("storage_write_failed")
            snapshot = MeetingDocumentSnapshot(
                meeting_id=self._meeting_id,
                series_id=self._series_id,
                segment_number=self._segment_number,
                previous_segment_id=self._previous_segment_id,
                next_segment_id=self._next_segment_id,
                continuation_reason=self._continuation_reason,
                title=self._title,
                started_at=started_at,
                ended_at=self._ended_at,
                answer_language=self._answer_language,
                knowledge_index_version=self._knowledge_index_version,
                asr_model=self._asr_model,
                llm_model=self._llm_model,
                ledger=self._ledger,
                suggestions=self._suggestions,
                sources=self._sources,
                memory_snapshot=self._memory_snapshot,
            )
            markdown = render_meeting_markdown(snapshot)
        await self.atomic_writer(path, markdown)

    def _allocate_paths(
        self,
        title: str,
        started_at: datetime,
        meeting_id: str,
    ) -> tuple[Path, Path]:
        directory = self._output_root / "meetings" / f"{started_at:%Y-%m-%d}"
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as error:
            raise StorageCheckpointError("storage_continuation_failed") from error
        stem = f"{started_at:%H%M}-{title}"
        inprogress = directory / f"{stem}.inprogress.md"
        archive = directory / f"{stem}.md"
        if inprogress.exists() or archive.exists():
            short_id = _INVALID_FILENAME.sub("-", meeting_id[:8]).strip(" .-")
            short_id = short_id or "meeting"
            suffixed = f"{stem}-{short_id}"
            inprogress = directory / f"{suffixed}.inprogress.md"
            archive = directory / f"{suffixed}.md"
        if inprogress.exists() or archive.exists():
            digest = hashlib.sha256(meeting_id.encode("utf-8")).hexdigest()[:12]
            suffixed = f"{stem}-{digest}"
            inprogress = directory / f"{suffixed}.inprogress.md"
            archive = directory / f"{suffixed}.md"
        if inprogress.exists() or archive.exists():
            raise StorageCheckpointError("meeting_filename_unavailable")
        return inprogress, archive

    def _rebased_memory(
        self, ledger: TranscriptLedgerStateV1
    ) -> MeetingMemorySnapshotV1:
        candidate = MeetingMemorySnapshotV1(
            ledger_generation=ledger.ledger_generation,
            items=self._memory_snapshot.items,
        )
        try:
            validate_memory_snapshot(candidate, ledger)
        except ValueError:
            return MeetingMemorySnapshotV1(ledger_generation=ledger.ledger_generation)
        return candidate

    def _requires_continuation_locked(self, event: TranscriptEvent) -> bool:
        identity = (event.session_id, event.utterance_id, event.revision)
        if any(
            (entry.session_id, entry.utterance_id, entry.revision) == identity
            for entry in self._ledger.entries
        ):
            return False
        if not self._ledger.entries:
            return False
        encoded_size = len(normalize_final_text(event.text).encode("utf-8"))
        return (
            len(self._ledger.entries) + 1 > self._maximum_events
            or self._transcript_bytes + encoded_size
            > self._maximum_transcript_bytes
        )

    def _ensure_started(self) -> None:
        self._ensure_not_poisoned()
        if not self._started:
            raise RuntimeError("meeting store has not started")

    def _ensure_not_poisoned(self) -> None:
        if self._fatal_error_code is not None:
            raise StorageCheckpointError(
                self._fatal_error_code,
                retryable=False,
            )

    @staticmethod
    def _rename_and_fsync(source: Path, destination: Path) -> None:
        if destination.exists():
            raise FileExistsError("archive destination already exists")
        os.rename(source, destination)
        directory_fd = os.open(
            destination.parent,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
        )
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    @staticmethod
    def _safe_candidate(candidate: Path, root: Path) -> bool:
        if candidate.is_symlink():
            return False
        try:
            candidate.resolve().relative_to(root)
        except ValueError:
            return False
        return candidate.is_file()
