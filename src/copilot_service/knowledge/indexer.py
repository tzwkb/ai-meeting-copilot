from __future__ import annotations

import asyncio
import errno
import hashlib
import inspect
import json
import os
import sqlite3
import time
import unicodedata
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Protocol
from uuid import UUID

from copilot_service.knowledge.chunker import DocumentChunk, chunk_document
from copilot_service.knowledge.ids import document_id
from copilot_service.knowledge.index_state import IndexState
from copilot_service.knowledge.markdown_loader import (
    MarkdownLoader,
    ParsedDocument,
    UnsafeDocument,
)
from copilot_service.knowledge.normalization import NormalizedDocumentV1
from copilot_service.knowledge.root_identity import (
    CanonicalRelativePath,
    KnowledgeRootIdentityV1,
    canonical_path_sha256,
)
from copilot_service.providers.protocols import (
    EmbeddedQuery,
    EmbeddingProvider,
)
from copilot_service.vector.models import (
    IndexSchema,
    RevisionCommit,
    SparseVector,
    VectorPoint,
    VectorStore,
)


IndexAction = Literal["indexed", "deleted", "unchanged", "skipped", "error"]
IndexPhase = Literal["idle", "scanning", "paused", "ready", "error", "closed"]
ErrorSink = Callable[["IndexErrorEvent"], Awaitable[None] | None]


class EmbeddingProfile(Protocol):
    @property
    def provider(self) -> str: ...

    @property
    def model_id(self) -> str: ...

    @property
    def revision(self) -> str: ...

    @property
    def dense_dimension(self) -> int: ...

    @property
    def document_normalization_schema_id(self) -> str: ...

    @property
    def chunk_schema_id(self) -> str: ...

    @property
    def sparse_encoder(self) -> str: ...

    @property
    def sparse_schema_version(self) -> int: ...


class SparseDocumentEncoder(Protocol):
    model_id: str
    schema_version: int

    @property
    def index_version(self) -> str: ...

    def term_counts(self, text: str) -> Mapping[int, int]: ...

    def encode_documents(self, texts: Sequence[str]) -> Sequence[SparseVector]: ...

    def encode_query(self, text: str) -> SparseVector: ...


@dataclass(frozen=True, slots=True)
class IndexErrorEvent:
    code: str
    path_sha256: str
    index_version: str
    attempts: int
    occurred_monotonic_ns: int


@dataclass(frozen=True, slots=True)
class IndexPathResult:
    relative_path: str
    action: IndexAction
    document_id: str | None = None
    revision: str | None = None
    indexed_chunks: int = 0
    error: IndexErrorEvent | None = None


@dataclass(frozen=True, slots=True)
class IndexScanResult:
    index_version: str
    discovered_files: int
    indexed_files: int
    deleted_files: int
    skipped_files: int
    failed_files: int
    activated: bool


@dataclass(frozen=True, slots=True)
class IndexStatus:
    phase: IndexPhase
    index_version: str
    scanned_files: int
    indexed_files: int
    deleted_files: int
    failed_files: int
    embedding_queue_depth: int
    bulk_paused: bool
    last_error: IndexErrorEvent | None


@dataclass(frozen=True, slots=True)
class _FileObservation:
    exists: bool
    size: int = 0
    modified_at_ns: int = 0
    changed_at_ns: int = 0
    device: int = 0
    inode: int = 0
    mode: int = 0


@dataclass(slots=True)
class _EmbeddingJob:
    kind: Literal["query", "documents"]
    texts: tuple[str, ...]
    future: asyncio.Future[object]


class _UnstableRead(RuntimeError):
    def __init__(self, attempts: int) -> None:
        self.attempts = attempts
        super().__init__("file did not remain stable while reading")


def derive_index_version(
    *,
    root_uuid: UUID,
    document_normalization_schema_id: str,
    chunk_schema_id: str,
    embedding_provider_id: str,
    dimension: int,
    sparse_model_id: str,
    sparse_schema_version: int,
) -> str:
    if not isinstance(root_uuid, UUID):
        raise ValueError("root UUID is required")
    strings = (
        document_normalization_schema_id,
        chunk_schema_id,
        embedding_provider_id,
        sparse_model_id,
    )
    if any(not value for value in strings):
        raise ValueError("index identity fields must be non-empty")
    if dimension <= 0 or sparse_schema_version <= 0:
        raise ValueError("index identity versions and dimensions must be positive")
    canonical = json.dumps(
        [
            1,
            str(root_uuid),
            document_normalization_schema_id,
            chunk_schema_id,
            embedding_provider_id,
            dimension,
            sparse_model_id,
            sparse_schema_version,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"knowledge-v1-{digest}"


class PrioritizedEmbeddingQueue:
    def __init__(
        self,
        provider: EmbeddingProvider,
        *,
        max_pending: int = 4,
        batch_size: int = 32,
        workers: int = 1,
    ) -> None:
        if max_pending <= 0 or batch_size <= 0 or workers <= 0:
            raise ValueError("embedding queue bounds must be positive")
        self.provider = provider
        self.batch_size = batch_size
        self._worker_count = workers
        self._queue: asyncio.PriorityQueue[tuple[int, int, _EmbeddingJob]] = (
            asyncio.PriorityQueue(maxsize=max_pending)
        )
        self._workers: list[asyncio.Task[None]] = []
        self._put_waiters: dict[asyncio.Task[None], asyncio.Future[None]] = {}
        self._close_lock = asyncio.Lock()
        self._sequence = 0
        self._in_flight = 0
        self._closed = False

    @property
    def depth(self) -> int:
        return self._queue.qsize() + self._in_flight

    @property
    def provider_id(self) -> str:
        return self.provider.provider_id

    @property
    def model_id(self) -> str:
        return self.provider.model_id

    @property
    def revision(self) -> str:
        return self.provider.revision

    @property
    def dimension(self) -> int:
        return self.provider.dimension

    @property
    def document_normalization_schema_id(self) -> str:
        return self.provider.document_normalization_schema_id

    @property
    def chunk_schema_id(self) -> str:
        return self.provider.chunk_schema_id

    def count_document_tokens(self, text: str) -> int:
        return self.provider.count_document_tokens(text)

    async def embed_documents(
        self, texts: Sequence[str]
    ) -> tuple[tuple[float, ...], ...]:
        immutable = tuple(texts)
        result: list[tuple[float, ...]] = []
        for start in range(0, len(immutable), self.batch_size):
            batch = immutable[start : start + self.batch_size]
            value = await self._submit(10, "documents", batch)
            if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
                raise ValueError("embedding provider returned an invalid document batch")
            rows = tuple(tuple(float(item) for item in row) for row in value)
            if len(rows) != len(batch):
                raise ValueError("embedding provider returned an incomplete document batch")
            if any(len(row) != self.provider.dimension for row in rows):
                raise ValueError("embedding provider returned the wrong dimension")
            result.extend(rows)
        return tuple(result)

    async def embed_query(self, text: str) -> EmbeddedQuery:
        value = await self._submit(0, "query", (text,))
        if not isinstance(value, EmbeddedQuery):
            raise ValueError("embedding provider returned an invalid prepared query")
        return value

    async def _submit(
        self,
        priority: int,
        kind: Literal["query", "documents"],
        texts: tuple[str, ...],
    ) -> object:
        if self._closed:
            raise RuntimeError("embedding queue is closed")
        self._start_workers()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[object] = loop.create_future()
        sequence = self._sequence
        self._sequence += 1
        queued = (priority, sequence, _EmbeddingJob(kind, texts, future))
        try:
            self._queue.put_nowait(queued)
        except asyncio.QueueFull:
            put_task = asyncio.create_task(
                self._queue.put(queued),
                name=f"embedding-priority-put-{sequence}",
            )
            put_settled: asyncio.Future[None] = loop.create_future()
            self._put_waiters[put_task] = put_settled
            try:
                await put_task
            except asyncio.CancelledError:
                future.cancel()
                if self._closed:
                    raise RuntimeError("embedding queue is closed") from None
                raise
            finally:
                self._put_waiters.pop(put_task, None)
                if not put_settled.done():
                    put_settled.set_result(None)
        return await future

    def _start_workers(self) -> None:
        if self._workers:
            return
        self._workers = [
            asyncio.create_task(self._worker(), name=f"embedding-priority-{index}")
            for index in range(self._worker_count)
        ]

    async def _worker(self) -> None:
        while True:
            _, _, job = await self._queue.get()
            self._in_flight += 1
            try:
                if job.kind == "query":
                    result: object = await self.provider.embed_query(job.texts[0])
                else:
                    result = await self.provider.embed_documents(job.texts)
                if not job.future.done():
                    job.future.set_result(result)
            except asyncio.CancelledError:
                if not job.future.done():
                    job.future.cancel()
                raise
            except BaseException as error:
                if not job.future.done():
                    job.future.set_exception(error)
            finally:
                self._in_flight -= 1
                self._queue.task_done()

    async def aclose(self) -> None:
        async with self._close_lock:
            if self._closed:
                return
            self._closed = True
            put_waiters = tuple(self._put_waiters.items())
            for put_task, _settled in put_waiters:
                put_task.cancel()
            if put_waiters:
                await asyncio.gather(
                    *(put_task for put_task, _settled in put_waiters),
                    return_exceptions=True,
                )
                await asyncio.gather(
                    *(settled for _put_task, settled in put_waiters)
                )
            for worker in self._workers:
                worker.cancel()
            if self._workers:
                await asyncio.gather(*self._workers, return_exceptions=True)
            self._workers.clear()
            while not self._queue.empty():
                _, _, job = self._queue.get_nowait()
                if not job.future.done():
                    job.future.set_exception(RuntimeError("embedding queue is closed"))
                self._queue.task_done()


class KnowledgeIndexer:
    def __init__(
        self,
        *,
        root: Path,
        root_identity: KnowledgeRootIdentityV1,
        loader: MarkdownLoader,
        embedding_provider: EmbeddingProvider,
        embedding_profile: EmbeddingProfile,
        sparse_encoder: SparseDocumentEncoder,
        index_state: IndexState,
        index_lock: Any,
        vector_store: VectorStore,
        error_sink: ErrorSink | None = None,
        stable_interval_seconds: float = 0.05,
        stable_read_retries: int = 3,
        embedding_queue_max_pending: int = 4,
        embedding_batch_size: int = 32,
    ) -> None:
        if stable_interval_seconds < 0 or stable_read_retries != 3:
            raise ValueError("stable reads require a non-negative interval and three retries")
        self.root = root.resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("knowledge root must be a directory")
        if canonical_path_sha256(self.root) != root_identity.canonical_path_sha256:
            raise ValueError("root_identity_conflict: canonical path hash mismatch")
        if index_state.root_uuid != root_identity.root_uuid:
            raise ValueError("root_identity_conflict: index state root UUID mismatch")
        self._validate_profile(embedding_provider, embedding_profile, sparse_encoder)
        self.root_identity = root_identity
        self._loader = loader
        self._embedding_provider = embedding_provider
        self._embedding_profile = embedding_profile
        self._sparse_encoder = sparse_encoder
        self._index_state = index_state
        self._index_lock = index_lock
        self._vector_store = vector_store
        self._error_sink = error_sink
        self._stable_interval_seconds = stable_interval_seconds
        self._stable_read_retries = stable_read_retries
        self.index_version = derive_index_version(
            root_uuid=root_identity.root_uuid,
            document_normalization_schema_id=(
                embedding_profile.document_normalization_schema_id
            ),
            chunk_schema_id=embedding_profile.chunk_schema_id,
            embedding_provider_id=embedding_provider.provider_id,
            dimension=embedding_provider.dimension,
            sparse_model_id=sparse_encoder.model_id,
            sparse_schema_version=sparse_encoder.schema_version,
        )
        if sparse_encoder.index_version != self.index_version:
            raise ValueError("sparse encoder index version does not match derived version")
        self._embedding_queue = PrioritizedEmbeddingQueue(
            embedding_provider,
            max_pending=embedding_queue_max_pending,
            batch_size=embedding_batch_size,
        )
        self._initialize_lock = asyncio.Lock()
        self._scan_lock = asyncio.Lock()
        self._apply_lock = asyncio.Lock()
        self._bulk_allowed = asyncio.Event()
        self._bulk_allowed.set()
        self._initialized = False
        self._ready = False
        self._closed = False
        self._phase: IndexPhase = "idle"
        self._scanned_files = 0
        self._indexed_files = 0
        self._deleted_files = 0
        self._failed_files = 0
        self._last_error: IndexErrorEvent | None = None

    @staticmethod
    def _validate_profile(
        provider: EmbeddingProvider,
        profile: EmbeddingProfile,
        sparse_encoder: SparseDocumentEncoder,
    ) -> None:
        expected = (
            (provider.model_id, profile.model_id, "embedding model"),
            (provider.revision, profile.revision, "embedding revision"),
            (
                provider.document_normalization_schema_id,
                profile.document_normalization_schema_id,
                "document normalization schema",
            ),
            (provider.chunk_schema_id, profile.chunk_schema_id, "chunk schema"),
            (sparse_encoder.model_id, profile.sparse_encoder, "sparse model"),
        )
        for actual, selected, label in expected:
            if actual != selected:
                raise ValueError(f"{label} does not match finalized runtime profile")
        if provider.dimension != profile.dense_dimension:
            raise ValueError("embedding dimension does not match finalized runtime profile")
        if sparse_encoder.schema_version != profile.sparse_schema_version:
            raise ValueError("sparse schema does not match finalized runtime profile")
        if profile.document_normalization_schema_id != NormalizedDocumentV1.schema_id:
            raise ValueError("selected document normalization schema is unsupported")

    @property
    def status(self) -> IndexStatus:
        return IndexStatus(
            phase=self._phase,
            index_version=self.index_version,
            scanned_files=self._scanned_files,
            indexed_files=self._indexed_files,
            deleted_files=self._deleted_files,
            failed_files=self._failed_files,
            embedding_queue_depth=self._embedding_queue.depth,
            bulk_paused=not self._bulk_allowed.is_set(),
            last_error=self._last_error,
        )

    @property
    def embedding_queue(self) -> PrioritizedEmbeddingQueue:
        return self._embedding_queue

    @property
    def ready(self) -> bool:
        return self._ready

    def meeting_started(self) -> None:
        self._bulk_allowed.clear()
        if self._phase == "scanning":
            self._phase = "paused"

    def meeting_ended(self) -> None:
        self._bulk_allowed.set()
        if self._phase == "paused":
            self._phase = "scanning"

    async def embed_query(self, text: str) -> EmbeddedQuery:
        return await self._embedding_queue.embed_query(text)

    def document_id(self, path: Path) -> str:
        relative = self._relative_path(path)
        return document_id(self.root_identity, relative)

    async def scan(self) -> IndexScanResult:
        self._require_open()
        async with self._scan_lock:
            await self._ensure_initialized()
            active_before = await self._vector_store.active_index_version()
            existing = await self._index_state.active_snapshot(self.index_version)
            paths = await asyncio.to_thread(
                lambda: sorted(self.root.rglob("*.md"), key=lambda item: item.as_posix())
            )
            self._phase = "scanning" if self._bulk_allowed.is_set() else "paused"
            indexed = 0
            deleted = 0
            skipped = 0
            failed = 0
            seen_documents: set[str] = set()
            for path in paths:
                await self._wait_for_bulk()
                try:
                    seen_documents.add(self.document_id(path))
                except ValueError:
                    pass
                result = await self._apply_path(path)
                self._scanned_files += 1
                if result.action in {"indexed", "unchanged"}:
                    indexed += 1
                elif result.action == "deleted":
                    deleted += 1
                elif result.action == "skipped":
                    skipped += 1
                else:
                    failed += 1
            for stale_document in sorted(
                set(existing.active_revisions) - seen_documents
            ):
                await self._wait_for_bulk()
                result = await self._delete_document(stale_document, relative_path="")
                if result.action == "deleted":
                    deleted += 1
                elif result.action == "error":
                    failed += 1
            activated = active_before == self.index_version
            if failed == 0 and not activated:
                await self._vector_store.activate(self.index_version)
                activated = True
            self._ready = activated
            self._phase = "ready" if activated and failed == 0 else "error"
            return IndexScanResult(
                index_version=self.index_version,
                discovered_files=len(paths),
                indexed_files=indexed,
                deleted_files=deleted,
                skipped_files=skipped,
                failed_files=failed,
                activated=activated,
            )

    async def apply_path(
        self, path: Path, *, crash_after: str | None = None
    ) -> IndexPathResult:
        self._require_open()
        await self._ensure_initialized()
        if await self._vector_store.active_index_version() != self.index_version:
            rebuilt = await self.scan()
            if not rebuilt.activated:
                relative = self._safe_relative_value(path)
                return await self._failure(
                    code="rebuild_failed",
                    relative_path=relative,
                    attempts=1,
                )
        return await self._apply_path(path, crash_after=crash_after)

    async def _apply_path(
        self, path: Path, *, crash_after: str | None = None
    ) -> IndexPathResult:
        async with self._apply_lock:
            relative_value = self._safe_relative_value(path)
            try:
                relative = self._relative_path(path)
            except ValueError:
                return await self._failure(
                    code="path_invalid", relative_path=relative_value, attempts=1
                )
            absolute = self.root.joinpath(*PurePosixPath(relative.value).parts)
            if absolute.is_symlink():
                return await self._failure(
                    code="unsafe_document", relative_path=relative.value, attempts=1
                )
            if not self._loader.supports(absolute, root=self.root):
                excluded_document = document_id(self.root_identity, relative)
                previous = await self._index_state.active_revision(
                    self.index_version, excluded_document
                )
                if absolute.suffix.casefold() == ".md" and previous is not None:
                    return await self._delete_document(
                        excluded_document,
                        relative_path=relative.value,
                        crash_after=crash_after,
                    )
                return IndexPathResult(relative.value, "skipped")
            try:
                loaded, attempts = await self._stable_load(absolute)
            except _UnstableRead as error:
                return await self._failure(
                    code="unstable_read",
                    relative_path=relative.value,
                    attempts=error.attempts,
                )
            except UnsafeDocument:
                return await self._failure(
                    code="unsafe_document", relative_path=relative.value, attempts=1
                )
            except OSError as error:
                return await self._failure(
                    code="storage_full" if error.errno == errno.ENOSPC else "read_failed",
                    relative_path=relative.value,
                    attempts=1,
                )
            doc_id = document_id(self.root_identity, relative)
            if loaded is None:
                return await self._delete_document(
                    doc_id,
                    relative_path=relative.value,
                    crash_after=crash_after,
                )
            if (
                loaded.normalized.schema_id
                != self._embedding_profile.document_normalization_schema_id
            ):
                return await self._failure(
                    code="normalization_schema_mismatch",
                    relative_path=relative.value,
                    attempts=attempts,
                )
            previous = await self._index_state.active_revision(
                self.index_version,
                doc_id,
            )
            if (
                previous is not None
                and previous.revision == loaded.normalized.revision
                and previous.chunk_ids
            ):
                try:
                    existing = await self._vector_store.retrieve(
                        self.index_version, (previous.chunk_ids[0],)
                    )
                except Exception:
                    existing = ()
                if existing:
                    self._phase = "ready"
                    return IndexPathResult(
                        relative_path=relative.value,
                        action="unchanged",
                        document_id=doc_id,
                        revision=previous.revision,
                        indexed_chunks=len(previous.chunk_ids),
                    )
            try:
                chunks = await asyncio.to_thread(
                    chunk_document, loaded, self._embedding_provider
                )
            except Exception:
                return await self._failure(
                    code="chunking_failed",
                    relative_path=relative.value,
                    attempts=attempts,
                )
            try:
                dense = await self._embedding_queue.embed_documents(
                    tuple(chunk.embedding_text for chunk in chunks)
                )
            except Exception:
                return await self._failure(
                    code="embedding_failed",
                    relative_path=relative.value,
                    attempts=attempts,
                )
            try:
                sparse = await asyncio.to_thread(
                    self._sparse_encoder.encode_documents,
                    tuple(chunk.text for chunk in chunks),
                )
                term_counts = await asyncio.to_thread(
                    self._sparse_encoder.term_counts, loaded.normalized.text
                )
            except OSError as error:
                return await self._failure(
                    code="storage_full" if error.errno == errno.ENOSPC else "sparse_failed",
                    relative_path=relative.value,
                    attempts=attempts,
                )
            except Exception as error:
                return await self._failure(
                    code="storage_full" if _is_storage_full(error) else "sparse_failed",
                    relative_path=relative.value,
                    attempts=attempts,
                )
            if len(dense) != len(chunks) or len(sparse) != len(chunks):
                return await self._failure(
                    code="embedding_batch_incomplete",
                    relative_path=relative.value,
                    attempts=attempts,
                )
            points = tuple(
                self._point(chunk, dense[index], sparse[index])
                for index, chunk in enumerate(chunks)
            )
            commit = RevisionCommit(
                document_id=doc_id,
                revision=loaded.normalized.revision,
                index_version=self.index_version,
                chunk_ids=tuple(point.chunk_id for point in points),
            )
            current_ids = set(commit.chunk_ids)
            deleted_ids = tuple(
                chunk_id
                for chunk_id in (() if previous is None else previous.chunk_ids)
                if chunk_id not in current_ids
            )
            try:
                await self._vector_store.commit_document(
                    self.index_version,
                    commit,
                    points,
                    deleted_ids,
                    term_counts=term_counts,
                    crash_after=crash_after,
                )
            except Exception as error:
                if crash_after is not None:
                    raise
                return await self._failure(
                    code="storage_full" if _is_storage_full(error) else "commit_failed",
                    relative_path=relative.value,
                    attempts=attempts,
                )
            action: IndexAction = "unchanged" if previous == commit else "indexed"
            if action == "indexed":
                self._indexed_files += 1
            self._phase = "ready"
            return IndexPathResult(
                relative_path=relative.value,
                action=action,
                document_id=doc_id,
                revision=commit.revision,
                indexed_chunks=len(points),
            )

    async def _delete_document(
        self,
        document: str,
        *,
        relative_path: str,
        crash_after: str | None = None,
    ) -> IndexPathResult:
        previous = await self._index_state.active_revision(self.index_version, document)
        if previous is None:
            return IndexPathResult(
                relative_path=relative_path,
                action="deleted",
                document_id=document,
                indexed_chunks=0,
            )
        revision = hashlib.sha256(
            json.dumps(
                ["deleted-document-v1", document], separators=(",", ":")
            ).encode("utf-8")
        ).hexdigest()
        commit = RevisionCommit(document, revision, self.index_version, ())
        try:
            await self._vector_store.commit_document(
                self.index_version,
                commit,
                (),
                previous.chunk_ids,
                term_counts={},
                crash_after=crash_after,
            )
        except Exception as error:
            if crash_after is not None:
                raise
            return await self._failure(
                code="storage_full" if _is_storage_full(error) else "commit_failed",
                relative_path=relative_path,
                attempts=1,
            )
        self._deleted_files += 1
        self._phase = "ready"
        return IndexPathResult(
            relative_path=relative_path,
            action="deleted",
            document_id=document,
            revision=revision,
            indexed_chunks=0,
        )

    def _point(
        self,
        chunk: DocumentChunk,
        dense: Sequence[float],
        sparse: SparseVector,
    ) -> VectorPoint:
        return VectorPoint(
            chunk_id=chunk.chunk_id,
            root_uuid=str(chunk.root_uuid),
            document_normalization_schema_id=chunk.document_normalization_schema_id,
            document_id=chunk.document_id,
            document_revision=chunk.document_revision,
            chunk_schema_id=chunk.chunk_schema_id,
            relative_path=chunk.relative_path,
            title=chunk.title,
            heading_path=chunk.heading_path,
            chunk_index=chunk.chunk_index,
            source_start_char=chunk.source_start_char,
            source_end_char=chunk.source_end_char,
            content=chunk.text,
            content_hash=chunk.content_hash,
            modified_at=chunk.modified_at,
            document_tags=chunk.tags,
            embedding_model_id=self._embedding_provider.provider_id,
            index_version=self.index_version,
            dense=tuple(float(value) for value in dense),
            sparse=sparse,
        )

    async def _stable_load(self, path: Path) -> tuple[ParsedDocument | None, int]:
        attempts = self._stable_read_retries + 1
        for attempt in range(1, attempts + 1):
            first = await asyncio.to_thread(_observe, path)
            await asyncio.sleep(self._stable_interval_seconds)
            second = await asyncio.to_thread(_observe, path)
            if first != second:
                continue
            if not second.exists:
                return None, attempt
            try:
                document = await asyncio.to_thread(
                    self._loader.load,
                    path,
                    root=self.root,
                    root_identity=self.root_identity,
                )
            except UnsafeDocument:
                after_error = await asyncio.to_thread(_observe, path)
                if after_error != second:
                    continue
                raise
            after = await asyncio.to_thread(_observe, path)
            if after == second:
                return document, attempt
        raise _UnstableRead(attempts)

    async def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        async with self._initialize_lock:
            if self._initialized:
                return
            await self._vector_store.reconcile()
            await self._vector_store.create_version(
                IndexSchema(
                    index_version=self.index_version,
                    dimension=self._embedding_provider.dimension,
                    embedding_model_id=self._embedding_provider.provider_id,
                    chunk_schema_id=self._embedding_provider.chunk_schema_id,
                )
            )
            self._initialized = True

    async def _wait_for_bulk(self) -> None:
        if not self._bulk_allowed.is_set():
            self._phase = "paused"
        await self._bulk_allowed.wait()
        if self._phase == "paused":
            self._phase = "scanning"

    async def _failure(
        self, *, code: str, relative_path: str, attempts: int
    ) -> IndexPathResult:
        event = IndexErrorEvent(
            code=code,
            path_sha256=hashlib.sha256(relative_path.encode("utf-8")).hexdigest(),
            index_version=self.index_version,
            attempts=attempts,
            occurred_monotonic_ns=time.monotonic_ns(),
        )
        self._failed_files += 1
        self._last_error = event
        self._phase = "error"
        if self._error_sink is not None:
            pending = self._error_sink(event)
            if inspect.isawaitable(pending):
                await pending
        return IndexPathResult(relative_path, "error", error=event)

    def _relative_path(self, path: Path) -> CanonicalRelativePath:
        absolute = path if path.is_absolute() else self.root / path
        try:
            raw = absolute.absolute().relative_to(self.root.absolute())
        except ValueError as error:
            raise ValueError("path is outside knowledge root") from error
        components = tuple(unicodedata.normalize("NFC", part) for part in raw.parts)
        if not components:
            raise ValueError("path cannot name knowledge root")
        return CanonicalRelativePath(PurePosixPath(*components).as_posix())

    def _safe_relative_value(self, path: Path) -> str:
        try:
            return self._relative_path(path).value
        except ValueError:
            return hashlib.sha256(os.fsencode(path)).hexdigest()

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("knowledge indexer is closed")

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._ready = False
        self._phase = "closed"
        await self._embedding_queue.aclose()


def _observe(path: Path) -> _FileObservation:
    try:
        metadata = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return _FileObservation(False)
    return _FileObservation(
        exists=True,
        size=metadata.st_size,
        modified_at_ns=metadata.st_mtime_ns,
        changed_at_ns=metadata.st_ctime_ns,
        device=metadata.st_dev,
        inode=metadata.st_ino,
        mode=metadata.st_mode,
    )


def _is_storage_full(error: BaseException) -> bool:
    return (isinstance(error, OSError) and error.errno == errno.ENOSPC) or (
        isinstance(error, sqlite3.Error)
        and getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL
    )


__all__ = [
    "IndexErrorEvent",
    "IndexPathResult",
    "IndexScanResult",
    "IndexStatus",
    "KnowledgeIndexer",
    "PrioritizedEmbeddingQueue",
    "derive_index_version",
]
