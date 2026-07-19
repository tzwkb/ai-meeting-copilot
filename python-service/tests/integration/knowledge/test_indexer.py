from __future__ import annotations

import asyncio
import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import UUID

import pytest

from copilot_service.knowledge.index_state import IndexState
from copilot_service.knowledge.indexer import (
    KnowledgeIndexer,
    PrioritizedEmbeddingQueue,
    derive_index_version,
)
from copilot_service.knowledge.markdown_loader import MarkdownLoader
from copilot_service.knowledge.normalization import NormalizedDocumentV1
from copilot_service.knowledge.root_identity import (
    KnowledgeRootIdentityV1,
    canonical_path_sha256,
)
from copilot_service.knowledge.rwlock import AsyncRWLock
from copilot_service.knowledge.sparse import SparseCorpus, SparseEncoder
from copilot_service.knowledge.watcher import KnowledgeWatcher
from copilot_service.providers.protocols import EmbeddedQuery
from copilot_service.retrieval.hybrid import HybridRetriever
from copilot_service.vector.models import IndexSchema, SparseVector, VectorHit
from copilot_service.vector.qdrant_local import VersionedVectorStore


@dataclass(frozen=True, slots=True)
class FakeEmbeddingProfile:
    provider: str = "fake"
    model_id: str = "fake-model"
    revision: str = "1" * 40
    dense_dimension: int = 4
    document_normalization_schema_id: str = NormalizedDocumentV1.schema_id
    chunk_schema_id: str = "c" * 64
    sparse_encoder: str = "bilingual-lexical-v1"
    sparse_schema_version: int = 1


class FakeEmbedding:
    provider_id = "fake-model@" + "1" * 40
    model_id = "fake-model"
    revision = "1" * 40
    dimension = 4
    document_normalization_schema_id = NormalizedDocumentV1.schema_id
    chunk_schema_id = "c" * 64

    def __init__(self) -> None:
        self.fail_documents = False
        self.document_embedding_calls = 0

    def count_document_tokens(self, text: str) -> int:
        return max(1, len(text.split()))

    async def embed_documents(
        self, texts: Sequence[str]
    ) -> tuple[tuple[float, ...], ...]:
        self.document_embedding_calls += 1
        if self.fail_documents:
            raise RuntimeError("fixture embedding failure with secret content")
        return tuple(self._vector(text) for text in texts)

    async def embed_query(self, text: str) -> EmbeddedQuery:
        return EmbeddedQuery(text, self._vector(text), self.provider_id, self.dimension)

    async def aclose(self) -> None:
        pass

    @staticmethod
    def _vector(text: str) -> tuple[float, ...]:
        folded = text.casefold()
        raw = (
            1.0 if "delivery" in folded else 0.0,
            1.0 if "friday" in folded or "day" in folded else 0.0,
            1.0 if "thursday" in folded or "day" in folded else 0.0,
            0.25,
        )
        norm = math.sqrt(sum(value * value for value in raw))
        return tuple(value / norm for value in raw)


class MemoryBackend:
    def __init__(self) -> None:
        self.points: dict[str, dict[str, object]] = {}
        self.fail_upsert = False

    async def ensure_version(self, schema: IndexSchema) -> None:
        self.points.setdefault(schema.index_version, {})

    async def upsert(self, index_version: str, points: Sequence[object]) -> None:
        if self.fail_upsert:
            raise OSError(28, "fixture disk full with secret content")
        collection = self.points.setdefault(index_version, {})
        collection.update({str(point.chunk_id): point for point in points})

    async def delete(self, index_version: str, chunk_ids: Sequence[str]) -> None:
        collection = self.points.setdefault(index_version, {})
        for chunk_id in chunk_ids:
            collection.pop(chunk_id, None)

    async def retrieve(
        self, index_version: str, chunk_ids: Sequence[str]
    ) -> list[VectorHit]:
        collection = self.points.setdefault(index_version, {})
        return [
            VectorHit(chunk_id, 1.0, collection[chunk_id].payload())
            for chunk_id in chunk_ids
            if chunk_id in collection
        ]

    async def list_ids(self, index_version: str) -> set[str]:
        return set(self.points.setdefault(index_version, {}))

    async def search_dense(
        self, index_version: str, vector: Sequence[float], limit: int
    ) -> list[VectorHit]:
        collection = self.points.setdefault(index_version, {})
        scored = sorted(
            (
                sum(left * right for left, right in zip(vector, point.dense, strict=True)),
                chunk_id,
                point,
            )
            for chunk_id, point in collection.items()
        )
        return [
            VectorHit(chunk_id, score, point.payload())
            for score, chunk_id, point in reversed(scored[-limit:])
        ]

    async def search_sparse(
        self, index_version: str, vector: SparseVector, limit: int
    ) -> list[VectorHit]:
        query = dict(zip(vector.indices, vector.values, strict=True))
        collection = self.points.setdefault(index_version, {})
        scored = []
        for chunk_id, point in collection.items():
            score = sum(
                query.get(index, 0.0) * value
                for index, value in zip(
                    point.sparse.indices, point.sparse.values, strict=True
                )
            )
            if score > 0:
                scored.append((score, chunk_id, point))
        scored.sort()
        return [
            VectorHit(chunk_id, score, point.payload())
            for score, chunk_id, point in reversed(scored[-limit:])
        ]

    async def healthcheck(self) -> bool:
        return True

    async def aclose(self) -> None:
        pass


@dataclass(slots=True)
class IndexerStack:
    root: Path
    state: IndexState
    backend: MemoryBackend
    store: VersionedVectorStore
    embedding: FakeEmbedding
    sparse: SparseEncoder
    indexer: KnowledgeIndexer
    retriever: HybridRetriever


def build_stack(
    tmp_path: Path,
    *,
    stable_interval_seconds: float = 0.0,
    loader: MarkdownLoader | None = None,
) -> IndexerStack:
    root = tmp_path / "knowledge"
    root.mkdir()
    identity = KnowledgeRootIdentityV1(
        schema_version=1,
        root_uuid=UUID("11111111-1111-4111-8111-111111111111"),
        volume_uuid="fixture-volume",
        identity_kind="document_identifier",
        identity_proof_sha256="a" * 64,
        canonical_path_sha256=canonical_path_sha256(root),
    )
    profile = FakeEmbeddingProfile()
    embedding = FakeEmbedding()
    version = derive_index_version(
        root_uuid=identity.root_uuid,
        document_normalization_schema_id=profile.document_normalization_schema_id,
        chunk_schema_id=profile.chunk_schema_id,
        embedding_provider_id=embedding.provider_id,
        dimension=embedding.dimension,
        sparse_model_id=profile.sparse_encoder,
        sparse_schema_version=profile.sparse_schema_version,
    )
    state = IndexState(tmp_path / "index-state.sqlite3", root_uuid=identity.root_uuid)
    sparse = SparseEncoder(SparseCorpus(state.path, index_version=version))
    backend = MemoryBackend()
    lock = AsyncRWLock()
    store = VersionedVectorStore(backend=backend, index_state=state, index_lock=lock)
    indexer = KnowledgeIndexer(
        root=root,
        root_identity=identity,
        loader=loader or MarkdownLoader(meeting_output_directory=root / "meetings"),
        embedding_provider=embedding,
        embedding_profile=profile,
        sparse_encoder=sparse,
        index_state=state,
        index_lock=lock,
        vector_store=store,
        stable_interval_seconds=stable_interval_seconds,
    )
    retriever = HybridRetriever(
        vector_store=store,
        index_state=state,
        index_lock=lock,
        sparse_encoder=sparse,
        index_version=indexer.index_version,
        embedding_model_id=embedding.provider_id,
        dimension=embedding.dimension,
        evidence_threshold=0.0,
    )
    return IndexerStack(root, state, backend, store, embedding, sparse, indexer, retriever)


async def query(stack: IndexerStack, text: str):
    prepared = await stack.indexer.embed_query(text)
    return await stack.retriever.query(prepared)


@pytest.mark.asyncio
async def test_add_edit_delete_reaches_retriever(tmp_path: Path) -> None:
    stack = build_stack(tmp_path)
    note = stack.root / "plan.md"
    note.write_text("# Plan\nThursday delivery", encoding="utf-8")

    scanned = await stack.indexer.scan()
    assert scanned.activated
    assert stack.indexer.embedding_queue.provider is stack.embedding
    assert (await query(stack, "delivery day"))[0].relative_path == "plan.md"

    note.write_text("# Plan\nFriday delivery", encoding="utf-8")
    edited = await stack.indexer.apply_path(note)
    assert edited.action == "indexed"
    assert "Friday" in (await query(stack, "delivery day"))[0].content

    note.unlink()
    deleted = await stack.indexer.apply_path(note)
    assert deleted.action == "deleted"
    assert await query(stack, "delivery day") == []
    await stack.indexer.aclose()


@pytest.mark.asyncio
async def test_schema_change_builds_and_activates_isolated_version(tmp_path: Path) -> None:
    stack = build_stack(tmp_path)
    note = stack.root / "plan.md"
    note.write_text("# Plan\nThursday delivery", encoding="utf-8")
    await stack.indexer.scan()
    old_version = stack.indexer.index_version
    old_snapshot = await stack.state.active_snapshot(old_version)

    embedding = FakeEmbedding()
    embedding.chunk_schema_id = "d" * 64
    profile = replace(FakeEmbeddingProfile(), chunk_schema_id=embedding.chunk_schema_id)
    new_version = derive_index_version(
        root_uuid=stack.indexer.root_identity.root_uuid,
        document_normalization_schema_id=profile.document_normalization_schema_id,
        chunk_schema_id=profile.chunk_schema_id,
        embedding_provider_id=embedding.provider_id,
        dimension=embedding.dimension,
        sparse_model_id=profile.sparse_encoder,
        sparse_schema_version=profile.sparse_schema_version,
    )
    sparse = SparseEncoder(SparseCorpus(stack.state.path, index_version=new_version))
    replacement = KnowledgeIndexer(
        root=stack.root,
        root_identity=stack.indexer.root_identity,
        loader=MarkdownLoader(meeting_output_directory=stack.root / "meetings"),
        embedding_provider=embedding,
        embedding_profile=profile,
        sparse_encoder=sparse,
        index_state=stack.state,
        index_lock=stack.store.index_lock,
        vector_store=stack.store,
        stable_interval_seconds=0.0,
    )

    rebuilt = await replacement.scan()

    assert rebuilt.activated
    assert new_version != old_version
    assert await stack.store.active_index_version() == new_version
    assert await stack.state.active_snapshot(old_version) == old_snapshot
    assert (await stack.state.active_snapshot(new_version)).active_chunk_ids.isdisjoint(
        old_snapshot.active_chunk_ids
    )
    other_root_version = derive_index_version(
        root_uuid=UUID("22222222-2222-4222-8222-222222222222"),
        document_normalization_schema_id=profile.document_normalization_schema_id,
        chunk_schema_id=profile.chunk_schema_id,
        embedding_provider_id=embedding.provider_id,
        dimension=embedding.dimension,
        sparse_model_id=profile.sparse_encoder,
        sparse_schema_version=profile.sparse_schema_version,
    )
    other_normalization_version = derive_index_version(
        root_uuid=stack.indexer.root_identity.root_uuid,
        document_normalization_schema_id="normalized-document-v2",
        chunk_schema_id=profile.chunk_schema_id,
        embedding_provider_id=embedding.provider_id,
        dimension=embedding.dimension,
        sparse_model_id=profile.sparse_encoder,
        sparse_schema_version=profile.sparse_schema_version,
    )
    assert len({new_version, other_root_version, other_normalization_version}) == 3
    await replacement.aclose()
    await stack.indexer.aclose()


@pytest.mark.asyncio
async def test_real_watcher_add_edit_delete_without_direct_apply(tmp_path: Path) -> None:
    stack = build_stack(tmp_path, stable_interval_seconds=0.01)
    await stack.indexer.scan()
    watcher = KnowledgeWatcher(stack.root, debounce_ms=300, poll_interval_ms=25)
    stop = asyncio.Event()
    worker = asyncio.create_task(watcher.run(stack.indexer, stop_event=stop))
    await asyncio.wait_for(watcher.wait_ready(), timeout=2.0)

    async def wait_for_content(expected: str | None) -> None:
        async with asyncio.timeout(5.0):
            while True:
                results = await query(stack, "delivery day")
                if expected is None and not results:
                    return
                if expected is not None and results and expected in results[0].content:
                    return
                await asyncio.sleep(0.02)

    note = stack.root / "watched.md"
    note.write_text("# Plan\nThursday delivery", encoding="utf-8")
    await wait_for_content("Thursday")
    note.write_text("# Plan\nFriday delivery", encoding="utf-8")
    await wait_for_content("Friday")
    note.unlink()
    await wait_for_content(None)

    stop.set()
    await asyncio.wait_for(worker, timeout=2.0)
    await stack.indexer.aclose()


@pytest.mark.asyncio
async def test_meeting_pauses_bulk_scan_but_not_incremental_commit(tmp_path: Path) -> None:
    stack = build_stack(tmp_path)
    note = stack.root / "plan.md"
    note.write_text("# Plan\nThursday delivery", encoding="utf-8")
    await stack.indexer.scan()

    stack.indexer.meeting_started()
    bulk = asyncio.create_task(stack.indexer.scan())
    await asyncio.sleep(0)
    assert not bulk.done()

    note.write_text("# Plan\nFriday delivery", encoding="utf-8")
    result = await asyncio.wait_for(stack.indexer.apply_path(note), timeout=1.0)
    assert result.action == "indexed"
    assert "Friday" in (await query(stack, "delivery day"))[0].content

    stack.indexer.meeting_ended()
    await asyncio.wait_for(bulk, timeout=2.0)
    await stack.indexer.aclose()


class OrderedEmbedding(FakeEmbedding):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []
        self.first_started = asyncio.Event()
        self.release_first = asyncio.Event()

    async def embed_documents(
        self, texts: Sequence[str]
    ) -> tuple[tuple[float, ...], ...]:
        self.calls.append(f"document:{texts[0]}")
        if len(self.calls) == 1:
            self.first_started.set()
            await self.release_first.wait()
        return await super().embed_documents(texts)

    async def embed_query(self, text: str) -> EmbeddedQuery:
        self.calls.append(f"query:{text}")
        return await super().embed_query(text)


@pytest.mark.asyncio
async def test_live_query_has_priority_over_queued_document_embedding() -> None:
    provider = OrderedEmbedding()
    queue = PrioritizedEmbeddingQueue(provider, max_pending=3, batch_size=1)
    first = asyncio.create_task(queue.embed_documents(("a", "b")))
    await provider.first_started.wait()
    second = asyncio.create_task(queue.embed_documents(("c",)))
    live = asyncio.create_task(queue.embed_query("urgent"))
    await asyncio.sleep(0)
    provider.release_first.set()
    await asyncio.gather(first, second, live)
    assert provider.calls[0] == "document:a"
    assert provider.calls[1] == "query:urgent"
    await queue.aclose()


@pytest.mark.asyncio
async def test_embedding_queue_depth_includes_provider_work_in_flight() -> None:
    provider = OrderedEmbedding()
    queue = PrioritizedEmbeddingQueue(provider, max_pending=1, batch_size=1)
    embedding = asyncio.create_task(queue.embed_documents(("blocked",)))
    await provider.first_started.wait()
    try:
        assert queue.depth == 1
    finally:
        provider.release_first.set()
        await embedding
        await queue.aclose()
    assert queue.depth == 0


@pytest.mark.asyncio
async def test_cancelled_embedding_caller_cannot_start_parallel_provider_work() -> None:
    provider = OrderedEmbedding()
    queue = PrioritizedEmbeddingQueue(provider, max_pending=1, batch_size=1)
    first = asyncio.create_task(queue.embed_documents(("first",)))
    await provider.first_started.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    second = asyncio.create_task(queue.embed_documents(("second",)))
    await asyncio.sleep(0)
    try:
        assert provider.calls == ["document:first"]
        assert queue.depth == 2
    finally:
        provider.release_first.set()
        await second
        await queue.aclose()
    assert provider.calls == ["document:first", "document:second"]


@pytest.mark.asyncio
async def test_close_releases_blocked_producer_without_post_close_enqueue() -> None:
    provider = OrderedEmbedding()
    queue = PrioritizedEmbeddingQueue(provider, max_pending=1, batch_size=1)
    first = asyncio.create_task(queue.embed_documents(("in-flight",)))
    await provider.first_started.wait()
    queued = asyncio.create_task(queue.embed_documents(("queued",)))
    while queue.depth < 2:
        await asyncio.sleep(0)
    blocked = asyncio.create_task(queue.embed_documents(("blocked-put",)))
    await asyncio.sleep(0)
    tasks = (first, queued, blocked)
    try:
        assert not blocked.done()

        await asyncio.wait_for(queue.aclose(), timeout=0.25)
        results = await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=0.25,
        )

        assert all(task.done() for task in tasks)
        assert all(
            isinstance(result, (asyncio.CancelledError, RuntimeError))
            for result in results
        )
        await asyncio.sleep(0)
        assert queue.depth == 0
        with pytest.raises(RuntimeError, match="embedding queue is closed"):
            await queue.embed_query("after-close")
    finally:
        provider.release_first.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_caller_cancellation_removes_blocked_put_waiter() -> None:
    provider = OrderedEmbedding()
    queue = PrioritizedEmbeddingQueue(provider, max_pending=1, batch_size=1)
    first = asyncio.create_task(queue.embed_documents(("in-flight",)))
    await provider.first_started.wait()
    queued = asyncio.create_task(queue.embed_documents(("queued",)))
    while queue.depth < 2:
        await asyncio.sleep(0)
    blocked = asyncio.create_task(queue.embed_documents(("blocked-put",)))
    await asyncio.sleep(0)
    try:
        blocked.cancel()
        with pytest.raises(asyncio.CancelledError):
            await blocked

        provider.release_first.set()
        await asyncio.gather(first, queued)
        await asyncio.wait_for(queue.aclose(), timeout=0.25)
        assert queue.depth == 0
    finally:
        provider.release_first.set()
        for task in (first, queued, blocked):
            if not task.done():
                task.cancel()
        await asyncio.gather(first, queued, blocked, return_exceptions=True)


@pytest.mark.asyncio
async def test_second_unchanged_scan_performs_no_document_embedding(tmp_path: Path) -> None:
    stack = build_stack(tmp_path)
    note = stack.root / "plan.md"
    note.write_text("# Plan\nThursday delivery", encoding="utf-8")
    try:
        await stack.indexer.scan()
        first_call_count = stack.embedding.document_embedding_calls
        first_snapshot = await stack.state.active_snapshot(stack.indexer.index_version)

        await stack.indexer.scan()

        assert first_call_count > 0
        assert stack.embedding.document_embedding_calls == first_call_count
        assert await stack.state.active_snapshot(stack.indexer.index_version) == first_snapshot
    finally:
        await stack.indexer.aclose()
