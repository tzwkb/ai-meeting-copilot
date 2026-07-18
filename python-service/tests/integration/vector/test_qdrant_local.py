from __future__ import annotations

import hashlib

import pytest

from copilot_service.bench.vector_store import (
    SyntheticVectorWorkload,
    VectorBenchmarkConfig,
    benchmark_candidate,
)
from copilot_service.vector.models import IndexSchema, SparseVector, VectorPoint
from copilot_service.vector.qdrant_local import QdrantLocalStore


def point(chunk: str, dense: tuple[float, ...]) -> VectorPoint:
    return VectorPoint(
        chunk_id=hashlib.sha256(chunk.encode()).hexdigest(),
        root_uuid="11111111-1111-1111-1111-111111111111",
        document_normalization_schema_id="normalized-document-v1",
        document_id="doc",
        document_revision="r1",
        chunk_schema_id="schema",
        relative_path="plan.md",
        title="Plan",
        heading_path=("Delivery",),
        chunk_index=0,
        source_start_char=0,
        source_end_char=len(chunk),
        content=chunk,
        content_hash=hashlib.sha256(chunk.encode()).hexdigest(),
        modified_at="2026-07-17T00:00:00Z",
        document_tags=(),
        embedding_model_id="test",
        index_version="v1",
        dense=dense,
        sparse=SparseVector(indices=(1,), values=(1.0,)),
    )


@pytest.mark.asyncio
async def test_local_store_persists_named_dense_and_sparse_vectors(tmp_path) -> None:
    path = tmp_path / "qdrant"
    store = QdrantLocalStore(path)
    await store.ensure_version(
        IndexSchema(index_version="v1", dimension=2, embedding_model_id="test", chunk_schema_id="s")
    )
    first = point("Thursday", (1.0, 0.0))
    second = point("Friday", (0.0, 1.0))
    await store.upsert("v1", [first, second])
    assert (await store.search_dense("v1", (1.0, 0.0), 1))[0].chunk_id == first.chunk_id
    assert (await store.search_sparse("v1", first.sparse, 2))[0].chunk_id in {
        first.chunk_id,
        second.chunk_id,
    }
    await store.aclose()

    reopened = QdrantLocalStore(path)
    assert await reopened.list_ids("v1") == {first.chunk_id, second.chunk_id}
    await reopened.delete("v1", [first.chunk_id])
    assert await reopened.list_ids("v1") == {second.chunk_id}
    await reopened.aclose()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_local_store_serializes_concurrent_queries_and_updates(tmp_path) -> None:
    measurement = await benchmark_candidate(
        name="qdrant-client-local",
        store=QdrantLocalStore(tmp_path / "qdrant-stress"),
        workload=SyntheticVectorWorkload(
            IndexSchema("stressv1", 384, "test-embedding", "chunk-schema"),
            document_count=500,
            payload_text_bytes=1024**2,
        ),
        config=VectorBenchmarkConfig(
            query_count=1_000,
            update_cycle_count=100,
            worker_count=8,
        ),
    )

    assert {
        "query_errors": measurement.query_errors,
        "update_visibility_failures": measurement.update_visibility_failures,
    } == {"query_errors": 0, "update_visibility_failures": 0}
    assert measurement.gate_value.query_p95_ms <= 80.0
