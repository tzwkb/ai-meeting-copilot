from __future__ import annotations

import asyncio
import hashlib
import random
from dataclasses import replace

import pytest

from copilot_service.knowledge.index_state import IndexState
from copilot_service.knowledge.rwlock import AsyncRWLock
from copilot_service.vector.models import IndexSchema, RevisionCommit, VectorHit
from copilot_service.vector.qdrant_local import VersionedVectorStore
from tests.integration.vector.helpers import _points


class MemoryBackend:
    def __init__(self) -> None:
        self.points = {}

    async def ensure_version(self, _schema: IndexSchema) -> None:
        pass

    async def upsert(self, _version, points) -> None:
        await asyncio.sleep(0)
        self.points.update({point.chunk_id: point for point in points})

    async def delete(self, _version, chunk_ids) -> None:
        await asyncio.sleep(0)
        for chunk_id in chunk_ids:
            self.points.pop(chunk_id, None)

    async def retrieve(self, _version, chunk_ids):
        await asyncio.sleep(0)
        return [
            VectorHit(chunk_id=value, score=1.0, payload=self.points[value].payload())
            for value in chunk_ids
            if value in self.points
        ]

    async def list_ids(self, _version) -> set[str]:
        await asyncio.sleep(0)
        return set(self.points)

    async def search_dense(self, _version, _vector, _limit):
        return []

    async def search_sparse(self, _version, _vector, _limit):
        return []

    async def healthcheck(self) -> bool:
        return True

    async def aclose(self) -> None:
        pass


class GatedReplacementBackend(MemoryBackend):
    def __init__(self) -> None:
        super().__init__()
        self.block_replacement = False
        self.replaced = asyncio.Event()
        self.release = asyncio.Event()

    async def upsert(self, version, points) -> None:
        self.points.update({point.chunk_id: point for point in points})
        if self.block_replacement:
            self.replaced.set()
            await self.release.wait()


async def assert_one_complete_revision(store: VersionedVectorStore) -> None:
    async with store.index_lock.read():
        snapshot = await store.index_state.active_snapshot("v1")
        all_ids = await store.list_ids("v1")
        hits = await store.retrieve("v1", sorted(all_ids))
        active = [
            hit
            for hit in hits
            if snapshot.active_revisions.get(str(hit.payload.get("document_id")))
            == hit.payload.get("document_revision")
            and hit.chunk_id in snapshot.active_chunk_ids
        ]
        revisions = {str(hit.payload["document_revision"]) for hit in active}
        assert len(revisions) <= 1
        assert {hit.chunk_id for hit in active} == set(snapshot.active_chunk_ids)


@pytest.mark.asyncio
async def test_reader_cannot_observe_same_chunk_id_between_upsert_and_activation(
    tmp_path,
) -> None:
    state = IndexState(tmp_path / "index-state.sqlite3")
    backend = GatedReplacementBackend()
    store = VersionedVectorStore(
        backend=backend,
        index_state=state,
        index_lock=AsyncRWLock(),
    )
    await store.create_version(IndexSchema("v1", 2, "test", "chunk-schema"))
    original = _points("doc", "r1", ["old"])[0]
    await store.commit_document(
        "v1",
        RevisionCommit("doc", "r1", "v1", (original.chunk_id,)),
        (original,),
    )
    replacement = replace(
        original,
        document_revision="r2",
        content="new",
        content_hash=hashlib.sha256(b"new").hexdigest(),
    )
    backend.block_replacement = True
    commit_task = asyncio.create_task(
        store.commit_document(
            "v1",
            RevisionCommit("doc", "r2", "v1", (replacement.chunk_id,)),
            (replacement,),
        )
    )
    await backend.replaced.wait()

    reader_task = asyncio.create_task(assert_one_complete_revision(store))
    await asyncio.sleep(0)
    assert not reader_task.done()

    backend.release.set()
    await commit_task
    await reader_task
    await store.aclose()


@pytest.mark.asyncio
async def test_ten_thousand_randomized_query_edit_delete_and_crash_events(tmp_path) -> None:
    randomizer = random.Random(1729)
    state = IndexState(tmp_path / "index-state.sqlite3")
    store = VersionedVectorStore(
        backend=MemoryBackend(),
        index_state=state,
        index_lock=AsyncRWLock(),
    )
    await store.create_version(IndexSchema("v1", 2, "test", "chunk-schema"))
    crash_labels = (
        None,
        None,
        "before_stage",
        "after_stage",
        "after_upsert",
        "after_activation",
        "during_old_delete",
    )
    observed_events = 0
    for generation in range(100):
        snapshot = await state.active_snapshot("v1")
        old_ids = tuple(snapshot.active_chunk_ids)
        revision = f"r{generation + 1}"
        contents = (
            []
            if randomizer.randrange(8) == 0
            else [f"{revision}-{index}" for index in range(1 + randomizer.randrange(3))]
        )
        points = _points("doc", revision, contents)
        commit = RevisionCommit(
            "doc", revision, "v1", tuple(point.chunk_id for point in points)
        )
        crash_after = randomizer.choice(crash_labels)

        async def commit_once() -> None:
            try:
                await store.commit_document(
                    "v1",
                    commit,
                    points,
                    old_ids,
                    crash_after=crash_after,
                )
            except RuntimeError as error:
                assert "injected crash" in str(error)

        operations = [asyncio.create_task(assert_one_complete_revision(store)) for _ in range(99)]
        operations.insert(randomizer.randrange(len(operations) + 1), asyncio.create_task(commit_once()))
        await asyncio.gather(*operations)
        observed_events += 100
        await store.reconcile()
    assert observed_events == 10_000
    await store.aclose()
