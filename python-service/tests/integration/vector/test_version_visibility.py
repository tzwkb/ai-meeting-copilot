from __future__ import annotations

import pytest

from tests.integration.vector.helpers import (
    crashable_commit,
    query_all,
    reconcile,
    seed_revision,
)


@pytest.mark.parametrize(
    "crash_after",
    [
        "before_stage",
        "after_stage",
        "after_upsert",
        "after_activation",
        "during_old_delete",
    ],
)
@pytest.mark.asyncio
async def test_query_sees_complete_old_or_complete_new_revision(
    vector_store, index_state, crash_after
) -> None:
    await seed_revision(vector_store, index_state, "doc", "r1", ["old-a", "old-b"])
    await crashable_commit(
        vector_store,
        index_state,
        "doc",
        "r2",
        ["new-a"],
        crash_after=crash_after,
    )
    await reconcile(vector_store, index_state)
    hits = await query_all(vector_store, index_state, "doc")
    assert {hit.payload["content"] for hit in hits} in (
        {"old-a", "old-b"},
        {"new-a"},
    )


@pytest.mark.asyncio
async def test_reconcile_restores_last_complete_revision_when_new_active_points_are_missing(
    vector_store, index_state
) -> None:
    await seed_revision(vector_store, index_state, "doc", "r1", ["old-a", "old-b"])
    await crashable_commit(
        vector_store,
        index_state,
        "doc",
        "r2",
        ["new-a"],
        crash_after="after_activation",
    )
    snapshot = await index_state.active_snapshot("v1")
    await vector_store.delete("v1", tuple(snapshot.active_chunk_ids))
    report = await reconcile(vector_store, index_state)
    assert getattr(report, "complete") is True
    assert getattr(report, "repaired_documents") == 1
    repaired = await index_state.active_snapshot("v1")
    assert repaired.active_revisions == {"doc": "r1"}
    assert {hit.payload["content"] for hit in await query_all(vector_store, index_state, "doc")} == {
        "old-a",
        "old-b",
    }
