from __future__ import annotations

import hashlib
from collections.abc import Sequence

from copilot_service.knowledge.index_state import IndexState
from copilot_service.vector.models import RevisionCommit, SparseVector, VectorHit, VectorPoint
from copilot_service.vector.qdrant_local import QdrantLocalStore, VersionedVectorStore


def _points(document: str, revision: str, contents: Sequence[str]) -> tuple[VectorPoint, ...]:
    result: list[VectorPoint] = []
    for index, content in enumerate(contents):
        chunk_id = hashlib.sha256(
            f"{document}:{revision}:{index}".encode("utf-8")
        ).hexdigest()
        result.append(
            VectorPoint(
                chunk_id=chunk_id,
                root_uuid="11111111-1111-4111-8111-111111111111",
                document_normalization_schema_id="normalized-document-v1",
                document_id=document,
                document_revision=revision,
                chunk_schema_id="chunk-schema",
                relative_path=f"{document}.md",
                title=document,
                heading_path=(),
                chunk_index=index,
                source_start_char=0,
                source_end_char=len(content),
                content=content,
                content_hash=hashlib.sha256(content.encode("utf-8")).hexdigest(),
                modified_at="2026-07-17T00:00:00Z",
                document_tags=(),
                embedding_model_id="test",
                index_version="v1",
                dense=(1.0, 0.0),
                sparse=SparseVector((index + 1,), (1.0,)),
            )
        )
    return tuple(result)


async def seed_revision(
    vector_store: VersionedVectorStore,
    index_state: IndexState,
    document: str,
    revision: str,
    contents: Sequence[str],
) -> None:
    assert vector_store.index_state.path == index_state.path
    points = _points(document, revision, contents)
    commit = RevisionCommit(document, revision, "v1", tuple(point.chunk_id for point in points))
    await vector_store.commit_document("v1", commit, points)


async def crashable_commit(
    vector_store: VersionedVectorStore,
    index_state: IndexState,
    document: str,
    revision: str,
    contents: Sequence[str],
    *,
    crash_after: str,
) -> None:
    snapshot = await index_state.active_snapshot("v1")
    deleted_ids = tuple(
        snapshot.active_chunk_ids
        if snapshot.active_revisions.get(document) is not None
        else ()
    )
    points = _points(document, revision, contents)
    commit = RevisionCommit(document, revision, "v1", tuple(point.chunk_id for point in points))
    try:
        await vector_store.commit_document(
            "v1",
            commit,
            points,
            deleted_ids,
            crash_after=crash_after,
        )
    except RuntimeError as error:
        assert "injected crash" in str(error)


async def reconcile(
    vector_store: VersionedVectorStore, index_state: IndexState
) -> object:
    backend_path = vector_store.backend._path
    await vector_store.backend.aclose()
    vector_store.backend = QdrantLocalStore(backend_path)
    vector_store.index_state = IndexState(index_state.path, root_uuid=index_state.root_uuid)
    return await vector_store.reconcile()


async def query_all(
    vector_store: VersionedVectorStore,
    index_state: IndexState,
    document: str,
) -> list[VectorHit]:
    async with vector_store.index_lock.read():
        snapshot = await index_state.active_snapshot("v1")
        chunk_ids = await vector_store.list_ids("v1")
        hits = await vector_store.retrieve("v1", sorted(chunk_ids))
        return [
            hit
            for hit in hits
            if hit.payload.get("document_id") == document
            and snapshot.active_revisions.get(document)
            == hit.payload.get("document_revision")
            and hit.chunk_id in snapshot.active_chunk_ids
        ]
