from __future__ import annotations

import hashlib
import importlib.util

import pytest

from copilot_service.vector.models import IndexSchema, SparseVector, VectorPoint
from copilot_service.vector.qdrant_edge import QdrantEdgeStore


class RecordingBinding:
    def __init__(self) -> None:
        self.closed = False
        self.schemas: list[IndexSchema] = []

    def ensure_version(self, schema):
        self.schemas.append(schema)

    def upsert(self, index_version, points):
        pass

    def delete(self, index_version, chunk_ids):
        pass

    def search_dense(self, index_version, vector, limit):
        return []

    def search_sparse(self, index_version, vector, limit):
        return []

    def retrieve(self, index_version, chunk_ids):
        return []

    def list_ids(self, index_version):
        return set()

    def healthcheck(self):
        return True

    def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_edge_store_keeps_binding_off_event_loop(tmp_path) -> None:
    binding = RecordingBinding()
    store = QdrantEdgeStore(tmp_path / "edge", binding=binding)
    schema = IndexSchema(index_version="v1", dimension=2, embedding_model_id="e5", chunk_schema_id="s")
    await store.ensure_version(schema)
    assert binding.schemas == [schema]
    assert await store.search_sparse("v1", SparseVector((1,), (1.0,)), 5) == []
    assert await store.healthcheck()
    await store.aclose()
    assert binding.closed


def point(content: str) -> VectorPoint:
    digest = hashlib.sha256(content.encode()).hexdigest()
    return VectorPoint(
        chunk_id=digest,
        root_uuid="11111111-1111-4111-8111-111111111111",
        document_normalization_schema_id="normalized-document-v1",
        document_id="document",
        document_revision="r1",
        chunk_schema_id="schema",
        relative_path="plan.md",
        title="Plan",
        heading_path=(),
        chunk_index=0,
        source_start_char=0,
        source_end_char=len(content),
        content=content,
        content_hash=digest,
        modified_at="2026-07-17T00:00:00Z",
        document_tags=(),
        embedding_model_id="test",
        index_version="v1",
        dense=(1.0, 0.0),
        sparse=SparseVector((7,), (1.0,)),
    )


@pytest.mark.integration
@pytest.mark.requires_edge
@pytest.mark.asyncio
async def test_real_edge_binding_persists_dense_and_sparse_points(tmp_path) -> None:
    if importlib.util.find_spec("qdrant_edge") is None:
        pytest.skip("qdrant-edge-py is not installed; Edge candidate remains blocked")
    path = tmp_path / "edge"
    schema = IndexSchema("v1", 2, "test", "schema")
    first = point("Thursday")
    store = QdrantEdgeStore(path)
    await store.ensure_version(schema)
    await store.upsert("v1", (first,))
    assert (await store.search_dense("v1", first.dense, 1))[0].chunk_id == first.chunk_id
    assert (await store.search_sparse("v1", first.sparse, 1))[0].chunk_id == first.chunk_id
    await store.aclose()

    reopened = QdrantEdgeStore(path)
    await reopened.ensure_version(schema)
    assert await reopened.list_ids("v1") == {first.chunk_id}
    await reopened.aclose()
