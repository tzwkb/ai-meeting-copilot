import sqlite3
from uuid import UUID

import pytest

from copilot_service.knowledge.index_state import IndexState
from copilot_service.vector.models import RevisionCommit


def commit(document: str, revision: str, *chunks: str) -> RevisionCommit:
    return RevisionCommit(
        document_id=document,
        revision=revision,
        index_version="v1",
        chunk_ids=tuple(chunks),
    )


@pytest.mark.asyncio
async def test_stage_does_not_change_df_until_atomic_activation(tmp_path) -> None:
    path = tmp_path / "index-state.sqlite3"
    state = IndexState(path, root_uuid=UUID("11111111-1111-1111-1111-111111111111"))
    await state.ensure_terms({1: "alpha", 2: "beta"})
    first = commit("doc", "r1", "a" * 64)
    second = commit("doc", "r2", "b" * 64)
    await state.stage_revision(first, {1: 2})
    assert (await state.sparse_snapshot()).document_frequencies[1] == 0
    assert await state.activate_revision("doc", first) is None
    assert (await state.sparse_snapshot()).document_frequencies[1] == 1
    await state.stage_revision(second, {2: 1})
    assert (await state.sparse_snapshot()).document_frequencies[1] == 1
    assert await state.activate_revision("doc", second) == "r1"
    sparse = await state.sparse_snapshot()
    assert sparse.document_frequencies == {1: 0, 2: 1}
    active = await state.active_snapshot("v1")
    assert active.active_revisions == {"doc": "r2"}
    assert active.active_chunk_ids == frozenset({"b" * 64})
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0].casefold() == "wal"
        assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 0
        connection.execute("PRAGMA foreign_keys=ON")
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_staged_revision_identity_cannot_be_rebound(tmp_path) -> None:
    state = IndexState(tmp_path / "index-state.sqlite3")
    await state.ensure_terms({1: "alpha", 2: "beta"})
    first = commit("doc", "r1", "a" * 64)
    await state.stage_revision(first, {1: 1})
    await state.stage_revision(first, {1: 1})
    with pytest.raises(ValueError, match="cannot be rebound"):
        await state.stage_revision(first, {2: 1})
    changed_chunks = commit("doc", "r1", "b" * 64)
    with pytest.raises(ValueError, match="cannot be rebound"):
        await state.stage_revision(changed_chunks, {1: 1})


@pytest.mark.asyncio
async def test_persistent_term_token_cannot_be_rebound_to_another_id(tmp_path) -> None:
    state = IndexState(tmp_path / "index-state.sqlite3")
    await state.ensure_terms({1: "alpha"})
    with pytest.raises(ValueError, match="another ID"):
        await state.ensure_terms({2: "alpha"})
    await state.ensure_terms({3: "gamma"})
    with pytest.raises(ValueError, match="monotonically"):
        await state.ensure_terms({2: "beta"})


@pytest.mark.asyncio
async def test_root_uuid_conflict_is_rejected_without_mutation(tmp_path) -> None:
    path = tmp_path / "index-state.sqlite3"
    IndexState(path, root_uuid=UUID("11111111-1111-1111-1111-111111111111"))
    with pytest.raises(ValueError, match="root_identity_conflict"):
        IndexState(path, root_uuid=UUID("22222222-2222-2222-2222-222222222222"))


@pytest.mark.asyncio
async def test_index_version_pointer_switch_is_single_and_atomic(tmp_path) -> None:
    state = IndexState(tmp_path / "index-state.sqlite3")
    first = commit("doc-a", "r1", "a" * 64)
    second = RevisionCommit("doc-b", "r1", "v2", ("b" * 64,))
    await state.stage_revision(first, {})
    await state.stage_revision(second, {})
    assert await state.active_index_version() is None
    assert await state.activate_index_version("v1") is None
    assert await state.active_index_version() == "v1"
    assert await state.activate_index_version("v2") == "v1"
    assert await state.active_index_version() == "v2"
    with pytest.raises(ValueError, match="staged"):
        await state.activate_index_version("missing")
    assert await state.active_index_version() == "v2"


class Store:
    def __init__(self) -> None:
        self.ids = {"a" * 64, "b" * 64}
        self.deleted: list[str] = []

    async def list_ids(self, index_version: str) -> set[str]:
        assert index_version == "v1"
        return set(self.ids)

    async def delete(self, index_version: str, chunk_ids) -> None:
        assert index_version == "v1"
        self.deleted.extend(chunk_ids)
        self.ids.difference_update(chunk_ids)


@pytest.mark.asyncio
async def test_reconcile_keeps_only_active_chunks_and_removes_inactive_revisions(tmp_path) -> None:
    state = IndexState(tmp_path / "index-state.sqlite3")
    active = commit("doc", "r1", "a" * 64)
    inactive = commit("doc", "r2", "b" * 64)
    await state.stage_revision(active, {})
    await state.activate_revision("doc", active)
    await state.stage_revision(inactive, {})
    store = Store()
    report = await state.reconcile(store)
    assert report.deleted_points == 1
    assert report.deleted_revisions == 1
    assert store.deleted == ["b" * 64]
    assert await state.integrity_check() == "ok"


@pytest.mark.asyncio
async def test_reconcile_restores_last_complete_old_revision_when_active_is_missing(
    tmp_path,
) -> None:
    state = IndexState(tmp_path / "index-state.sqlite3")
    old = commit("doc", "r1", "a" * 64)
    broken = commit("doc", "r2", "b" * 64, "c" * 64)
    await state.stage_revision(old, {})
    await state.activate_revision("doc", old)
    await state.stage_revision(broken, {})
    await state.activate_revision("doc", broken)
    store = Store()
    store.ids = {"a" * 64, "b" * 64}
    report = await state.reconcile(store)
    snapshot = await state.active_snapshot("v1")
    assert report.missing_active_points == 1
    assert report.repaired_documents == 1
    assert report.blocked_documents == 0
    assert report.complete
    assert snapshot.active_revisions == {"doc": "r1"}
    assert snapshot.active_chunk_ids == frozenset({"a" * 64})


@pytest.mark.asyncio
async def test_reconcile_blocks_document_instead_of_exposing_partial_active_revision(
    tmp_path,
) -> None:
    state = IndexState(tmp_path / "index-state.sqlite3")
    broken = commit("doc", "r1", "a" * 64, "b" * 64)
    await state.stage_revision(broken, {})
    await state.activate_revision("doc", broken)
    store = Store()
    store.ids = {"a" * 64}
    report = await state.reconcile(store)
    snapshot = await state.active_snapshot("v1")
    assert report.missing_active_points == 1
    assert report.repaired_documents == 0
    assert report.blocked_documents == 1
    assert not report.complete
    assert snapshot.active_revisions == {}
    assert snapshot.active_chunk_ids == frozenset()
