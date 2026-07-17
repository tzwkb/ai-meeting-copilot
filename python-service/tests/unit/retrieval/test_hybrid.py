from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass

import pytest

from copilot_service.providers.protocols import EmbeddedQuery
from copilot_service.retrieval.hybrid import HybridRetriever
from copilot_service.vector.models import SparseVector, VectorHit


@dataclass(frozen=True)
class Snapshot:
    index_version: str
    active_revisions: dict[str, str]


class Lock:
    @asynccontextmanager
    async def read(self):
        yield


class State:
    async def active_snapshot(self, index_version: str) -> Snapshot:
        return Snapshot(index_version=index_version, active_revisions={"doc": "r2"})


class Sparse:
    def encode_query(self, text: str) -> SparseVector:
        assert text == "delivery"
        return SparseVector(indices=(1,), values=(1.0,))


def hit(chunk_id: str, score: float, revision: str = "r2") -> VectorHit:
    return VectorHit(
        chunk_id=chunk_id,
        score=score,
        payload={
            "index_version": "v1",
            "document_id": "doc",
            "document_revision": revision,
            "relative_path": "plan.md",
            "title": "Plan",
            "heading_path": ["Delivery"],
            "source_start_char": 0,
            "source_end_char": 8,
            "content": "Thursday",
            "content_hash": "a" * 64,
            "modified_at": "2026-07-17T00:00:00Z",
        },
    )


class Store:
    async def search_dense(self, index_version, vector, limit):
        assert (index_version, tuple(vector), limit) == ("v1", (1.0, 0.0), 20)
        return [hit("a" * 64, 0.9), hit("b" * 64, 0.8, revision="old")]

    async def search_sparse(self, index_version, vector, limit):
        assert isinstance(vector, SparseVector)
        return [hit("a" * 64, 0.7), hit("c" * 64, 0.6)]


@pytest.mark.asyncio
async def test_hybrid_retrieval_filters_inactive_and_assigns_source_ids() -> None:
    retriever = HybridRetriever(
        vector_store=Store(),
        index_state=State(),
        index_lock=Lock(),
        sparse_encoder=Sparse(),
        index_version="v1",
        embedding_model_id="e5",
        dimension=2,
        evidence_threshold=0.01,
    )
    refs = await retriever.query(
        EmbeddedQuery(text="delivery", vector=(1.0, 0.0), provider_id="e5", dimension=2)
    )
    assert [ref.source_id for ref in refs] == ["S1", "S2"]
    assert [ref.chunk_id for ref in refs] == ["a" * 64, "c" * 64]


@pytest.mark.asyncio
async def test_hybrid_retrieval_rejects_wrong_prepared_provider() -> None:
    retriever = HybridRetriever(
        vector_store=Store(),
        index_state=State(),
        index_lock=Lock(),
        sparse_encoder=Sparse(),
        index_version="v1",
        embedding_model_id="e5",
        dimension=2,
        evidence_threshold=0,
    )
    with pytest.raises(ValueError, match="provider"):
        await retriever.query(
            EmbeddedQuery(text="delivery", vector=(1.0, 0.0), provider_id="bge", dimension=2)
        )
