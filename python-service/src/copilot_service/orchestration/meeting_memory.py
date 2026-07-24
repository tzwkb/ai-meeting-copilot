from __future__ import annotations

import asyncio
import math
import re
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

import numpy as np
from numpy.typing import NDArray

from copilot_service.domain.cancellation import CancellationToken
from copilot_service.domain.meeting_memory import (
    MeetingMemorySnapshotV1,
    TranscriptLedgerStateV1,
    validate_memory_snapshot,
)
from copilot_service.domain.models import TranscriptEvent
from copilot_service.generation.models import MeetingRecall, RecentTurn
from copilot_service.orchestration.conversation import ConversationWindow
from copilot_service.orchestration.memory_compactor import (
    ExtractiveMemoryCompactor,
    MemoryCompactor,
)
from copilot_service.providers.protocols import EmbeddedQuery, EmbeddingProvider


_QUERY_TERM = re.compile(r"[A-Za-z0-9_]{2,}|[\u3400-\u9fff]{2,}")


class RecoveredMeetingLike(Protocol):
    ledger: TranscriptLedgerStateV1
    memory_snapshot: MeetingMemorySnapshotV1 | None
    segment_number: int


class MeetingSegmentLimitReached(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class MeetingRecallSet:
    recent_turns: tuple[RecentTurn, ...]
    recalls: tuple[MeetingRecall, ...]
    memory_snapshot: MeetingMemorySnapshotV1 | None


@dataclass(frozen=True, slots=True)
class MeetingAppendReservation:
    session_id: UUID
    utterance_id: str
    revision: int
    segment_number: int


ContinuationHandler = Callable[[str], Awaitable[None]]


class MeetingMemory:
    def __init__(
        self,
        embedding_provider: EmbeddingProvider,
        *,
        compactor: MemoryCompactor | None = None,
        continuation_handler: ContinuationHandler | None = None,
        maximum_events: int = 10_000,
        maximum_transcript_bytes: int = 16 * 1024 * 1024,
        embedding_queue_capacity: int = 256,
    ) -> None:
        if (
            maximum_events <= 0
            or maximum_transcript_bytes <= 0
            or embedding_queue_capacity <= 0
        ):
            raise ValueError("meeting memory bounds must be positive")
        self._embedding_provider = embedding_provider
        self._compactor = compactor or ExtractiveMemoryCompactor()
        self._continuation_handler = continuation_handler
        self._maximum_events = maximum_events
        self._maximum_transcript_bytes = maximum_transcript_bytes
        self._connection = _memory_connection()
        self._events: list[TranscriptEvent] = []
        self._identities: set[tuple[UUID, str, int]] = set()
        self._rows: dict[int, TranscriptEvent] = {}
        self._vectors: dict[int, NDArray[np.float32]] = {}
        self._next_row_id = 1
        self._transcript_bytes = 0
        self._ledger_generation = 0
        self._segment_number = 1
        self._window = ConversationWindow()
        self._embedding_epoch = 0
        self._embedding_queue: asyncio.Queue[
            tuple[int, int, str] | None
        ] = asyncio.Queue(
            maxsize=embedding_queue_capacity
        )
        self._embedding_task: asyncio.Task[None] | None = None
        self._embedding_in_flight = 0
        self._snapshot: MeetingMemorySnapshotV1 | None = None
        self._uncompacted: list[TranscriptEvent] = []
        self._compaction_lock = asyncio.Lock()
        self._compaction_token: CancellationToken | None = None
        self._closed = False

    @property
    def ledger_generation(self) -> int:
        return self._ledger_generation

    @property
    def segment_number(self) -> int:
        return self._segment_number

    @property
    def event_count(self) -> int:
        return len(self._events)

    @property
    def transcript_bytes(self) -> int:
        return self._transcript_bytes

    @property
    def current_embedding_queue_depth(self) -> int:
        return self._embedding_queue.qsize() + self._embedding_in_flight

    async def append_final(
        self,
        event: TranscriptEvent,
        *,
        reservation: MeetingAppendReservation | None = None,
    ) -> None:
        self._require_open()
        if event.type != "transcript_final":
            raise ValueError("meeting memory accepts final transcripts only")
        identity = (event.session_id, event.utterance_id, event.revision)
        if identity in self._identities:
            return
        selected = reservation or await self.prepare_append(event)
        if (
            (selected.session_id, selected.utterance_id, selected.revision) != identity
            or selected.segment_number != self._segment_number
        ):
            raise ValueError("meeting memory reservation is stale or mismatched")
        self._insert_final(event)

    async def prepare_append(
        self,
        event: TranscriptEvent,
        *,
        force_continuation: bool = False,
    ) -> MeetingAppendReservation:
        self._require_open()
        if event.type != "transcript_final":
            raise ValueError("meeting memory accepts final transcripts only")
        identity = (event.session_id, event.utterance_id, event.revision)
        if identity not in self._identities:
            encoded_size = len(event.text.encode("utf-8"))
            exceeds_bound = (
                len(self._events) + 1 > self._maximum_events
                or self._transcript_bytes + encoded_size
                > self._maximum_transcript_bytes
            )
            if force_continuation or (self._events and exceeds_bound):
                await self._continue_segment("meeting_memory_limit")
        return MeetingAppendReservation(
            session_id=event.session_id,
            utterance_id=event.utterance_id,
            revision=event.revision,
            segment_number=self._segment_number,
        )

    def _insert_final(self, event: TranscriptEvent) -> None:
        identity = (event.session_id, event.utterance_id, event.revision)
        encoded_size = len(event.text.encode("utf-8"))
        if self._compaction_token is not None:
            self._compaction_token.cancel()
        row_id = self._next_row_id
        self._next_row_id += 1
        self._connection.execute(
            "INSERT INTO meeting_fts(rowid, text) VALUES(?, ?)", (row_id, event.text)
        )
        self._rows[row_id] = event
        self._events.append(event)
        self._identities.add(identity)
        self._transcript_bytes += encoded_size
        self._ledger_generation += 1
        self._window.append(event)
        self._uncompacted.append(event)
        self._ensure_embedding_worker()
        try:
            self._embedding_queue.put_nowait(
                (self._embedding_epoch, row_id, event.text)
            )
        except asyncio.QueueFull:
            pass

    async def recall(
        self, query: EmbeddedQuery, token_budget: int
    ) -> MeetingRecallSet:
        self._require_open()
        if token_budget <= 0:
            raise ValueError("meeting recall token budget must be positive")
        if (
            query.provider_id != self._embedding_provider.provider_id
            or query.dimension != self._embedding_provider.dimension
        ):
            raise ValueError("meeting recall query does not match the embedding provider")
        recent = self._window.turns(self._embedding_provider.count_document_tokens)
        recent_ids = {(turn.session_id, turn.utterance_id) for turn in recent}
        lexical = self._lexical_ranks(query.text, recent_ids)
        dense = self._dense_ranks(query, recent_ids)
        scores: dict[int, float] = {}
        for ranks in (lexical, dense):
            for rank, row_id in enumerate(ranks, start=1):
                scores[row_id] = scores.get(row_id, 0.0) + 1.0 / (60 + rank)
        ordered = sorted(
            scores,
            key=lambda row_id: (
                -scores[row_id],
                -self._rows[row_id].capture_end_monotonic_ns,
                row_id,
            ),
        )
        recalls: list[MeetingRecall] = []
        consumed = 0
        for row_id in ordered:
            event = self._rows[row_id]
            cost = self._embedding_provider.count_document_tokens(event.text)
            if cost < 0:
                raise ValueError("meeting recall token count must be non-negative")
            if consumed + cost > token_budget:
                continue
            consumed += cost
            recalls.append(
                MeetingRecall(
                    ref_id=f"M{len(recalls) + 1}",  # type: ignore[arg-type]
                    session_id=event.session_id,
                    utterance_id=event.utterance_id,
                    capture_end_monotonic_ns=event.capture_end_monotonic_ns,
                    channel=event.channel,
                    text=event.text,
                )
            )
            if len(recalls) == 4:
                break
        return MeetingRecallSet(recent, tuple(recalls), self._snapshot)

    async def compact_if_idle(self) -> MeetingMemorySnapshotV1 | None:
        self._require_open()
        if not self._uncompacted:
            return self._snapshot
        async with self._compaction_lock:
            if not self._uncompacted:
                return self._snapshot
            token = CancellationToken()
            self._compaction_token = token
            pending = tuple(self._uncompacted)
            starting_generation = self._ledger_generation
            try:
                candidate = await self._compactor.compact(
                    self._snapshot, pending, token
                )
            except asyncio.CancelledError:
                return self._snapshot
            finally:
                if self._compaction_token is token:
                    self._compaction_token = None
            if token.cancelled or self._ledger_generation != starting_generation:
                return self._snapshot
            self._snapshot = MeetingMemorySnapshotV1(
                ledger_generation=self._ledger_generation,
                items=candidate.items,
            )
            del self._uncompacted[: len(pending)]
            return self._snapshot

    def rebase_generation(self, ledger_generation: int) -> None:
        self._require_open()
        if ledger_generation < self._ledger_generation:
            raise ValueError("meeting memory generation cannot move backward")
        self._ledger_generation = ledger_generation
        if self._snapshot is not None:
            self._snapshot = MeetingMemorySnapshotV1(
                ledger_generation=ledger_generation,
                items=self._snapshot.items,
            )

    async def restore(self, recovered: RecoveredMeetingLike) -> None:
        self._require_open()
        if not isinstance(recovered.ledger, TranscriptLedgerStateV1):
            raise TypeError("meeting recovery requires typed transcript state")
        await self.clear()
        for entry in recovered.ledger.entries:
            self._insert_final(
                TranscriptEvent(
                    protocol_version=1,
                    type="transcript_final",
                    session_id=entry.session_id,
                    utterance_id=entry.utterance_id,
                    revision=entry.revision,
                    request_id=None,
                    service_emitted_monotonic_ns=entry.capture_end_monotonic_ns,
                    channel=entry.channel,
                    start_sequence=entry.first_sequence,
                    end_sequence=entry.end_sequence,
                    capture_start_monotonic_ns=entry.capture_start_monotonic_ns,
                    capture_end_monotonic_ns=entry.capture_end_monotonic_ns,
                    text=entry.text,
                    language=entry.language,
                    confidence=(
                        entry.confidence if entry.confidence is not None else 1.0
                    ),
                )
            )
        self._ledger_generation = recovered.ledger.ledger_generation
        self._segment_number = recovered.segment_number
        if recovered.memory_snapshot is not None:
            validate_memory_snapshot(recovered.memory_snapshot, recovered.ledger)
            self._snapshot = recovered.memory_snapshot
            self._uncompacted.clear()

    async def clear(self) -> None:
        if self._compaction_token is not None:
            self._compaction_token.cancel()
        self._embedding_epoch += 1
        self._connection.execute("DELETE FROM meeting_fts")
        self._events.clear()
        self._identities.clear()
        self._rows.clear()
        self._vectors.clear()
        self._next_row_id = 1
        self._transcript_bytes = 0
        self._ledger_generation = 0
        self._window.clear()
        self._snapshot = None
        self._uncompacted.clear()
        while True:
            try:
                self._embedding_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            else:
                self._embedding_queue.task_done()

    async def wait_for_embeddings(self) -> None:
        self._require_open()
        await self._embedding_queue.join()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._compaction_token is not None:
            self._compaction_token.cancel()
        if self._embedding_task is not None:
            await self._embedding_queue.put(None)
            await self._embedding_task
        self._connection.close()

    def _ensure_embedding_worker(self) -> None:
        if self._embedding_task is None:
            self._embedding_task = asyncio.create_task(
                self._run_embedding_worker(), name="meeting-memory-embeddings"
            )

    async def _run_embedding_worker(self) -> None:
        while True:
            item = await self._embedding_queue.get()
            in_flight = item is not None
            if in_flight:
                self._embedding_in_flight += 1
            try:
                if item is None:
                    return
                epoch, row_id, text = item
                vectors = await self._embedding_provider.embed_documents((text,))
                if len(vectors) != 1 or len(vectors[0]) != self._embedding_provider.dimension:
                    continue
                vector = np.asarray(vectors[0], dtype=np.float32)
                if (
                    epoch == self._embedding_epoch
                    and np.isfinite(vector).all()
                    and row_id in self._rows
                ):
                    self._vectors[row_id] = vector
            except Exception:
                pass
            finally:
                if in_flight:
                    self._embedding_in_flight -= 1
                self._embedding_queue.task_done()

    def _lexical_ranks(
        self, text: str, excluded: set[tuple[UUID, str]]
    ) -> tuple[int, ...]:
        terms = tuple(dict.fromkeys(_QUERY_TERM.findall(text)))[:16]
        if not terms:
            return ()
        expression = " OR ".join(f'"{term.replace(chr(34), chr(34) * 2)}"' for term in terms)
        try:
            rows = self._connection.execute(
                "SELECT rowid FROM meeting_fts WHERE meeting_fts MATCH ? ORDER BY bm25(meeting_fts) LIMIT 32",
                (expression,),
            ).fetchall()
        except sqlite3.OperationalError:
            return ()
        return tuple(
            int(row[0])
            for row in rows
            if (
                self._rows[int(row[0])].session_id,
                self._rows[int(row[0])].utterance_id,
            )
            not in excluded
        )

    def _dense_ranks(
        self, query: EmbeddedQuery, excluded: set[tuple[UUID, str]]
    ) -> tuple[int, ...]:
        query_vector = np.asarray(query.vector, dtype=np.float32)
        query_norm = float(np.linalg.norm(query_vector))
        if not math.isfinite(query_norm) or query_norm <= 1e-12:
            return ()
        scored: list[tuple[float, int]] = []
        for row_id, vector in self._vectors.items():
            event = self._rows.get(row_id)
            if event is None or (event.session_id, event.utterance_id) in excluded:
                continue
            denominator = query_norm * float(np.linalg.norm(vector))
            if denominator <= 1e-12:
                continue
            score = float(np.dot(query_vector, vector)) / denominator
            if math.isfinite(score):
                scored.append((score, row_id))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return tuple(row_id for _score, row_id in scored[:32])

    async def _continue_segment(self, reason: str) -> None:
        if self._continuation_handler is None:
            raise MeetingSegmentLimitReached(reason)
        await self._continuation_handler(reason)
        await self.clear()
        self._segment_number += 1

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("meeting memory is closed")


def _memory_connection() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute("PRAGMA temp_store=MEMORY")
    connection.execute("PRAGMA journal_mode=MEMORY")
    connection.execute(
        "CREATE VIRTUAL TABLE meeting_fts USING fts5(text, tokenize='unicode61')"
    )
    return connection


__all__ = [
    "MeetingMemory",
    "MeetingAppendReservation",
    "MeetingRecallSet",
    "MeetingSegmentLimitReached",
    "RecoveredMeetingLike",
]
