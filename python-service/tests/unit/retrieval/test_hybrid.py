from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
from dataclasses import dataclass
import json
import re

import pytest

from copilot_service.providers.protocols import EmbeddedQuery
from copilot_service.retrieval.hybrid import HybridRetriever
from copilot_service.vector.models import SparseVector, VectorHit


@dataclass(frozen=True)
class Snapshot:
    index_version: str
    active_revisions: dict[str, str]
    active_chunk_ids: frozenset[str] | None = None


class Lock:
    @asynccontextmanager
    async def read(self):
        yield


class FirstExitBlockingLock:
    def __init__(self) -> None:
        self.first_exit_entered = asyncio.Event()
        self.release_first_exit = asyncio.Event()
        self._reads = 0

    @asynccontextmanager
    async def read(self):
        self._reads += 1
        read_number = self._reads
        try:
            yield
        finally:
            if read_number == 1:
                self.first_exit_entered.set()
                await self.release_first_exit.wait()


class State:
    async def active_snapshot(self, index_version: str) -> Snapshot:
        return Snapshot(index_version=index_version, active_revisions={"doc": "r2"})


class Sparse:
    def encode_query(self, text: str) -> SparseVector:
        assert text == "delivery"
        return SparseVector(indices=(1,), values=(1.0,))


class FlexibleSparse:
    def encode_query(self, text: str) -> SparseVector:
        assert text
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


class DenseOnlyStore(Store):
    async def search_sparse(self, index_version, vector, limit):
        assert isinstance(vector, SparseVector)
        return []


class ScoreStore:
    def __init__(self, *, dense_score: float, sparse_score: float) -> None:
        self._dense_score = dense_score
        self._sparse_score = sparse_score

    async def search_dense(self, index_version, vector, limit):
        return [hit("d" * 64, self._dense_score)]

    async def search_sparse(self, index_version, vector, limit):
        return [hit("d" * 64, self._sparse_score)]


class QuerySpecificScoreStore:
    async def search_dense(self, index_version, vector, limit):
        score = 0.9 if tuple(vector) == (1.0, 0.0) else 0.86
        return [hit("d" * 64, score)]

    async def search_sparse(self, index_version, vector, limit):
        return [hit("d" * 64, 1.0)]


class LanePairStore:
    def __init__(
        self,
        *,
        dense: tuple[tuple[str, float], ...],
        sparse: tuple[tuple[str, float], ...],
    ) -> None:
        self._dense = dense
        self._sparse = sparse

    async def search_dense(self, index_version, vector, limit):
        return [hit(chunk_id, score) for chunk_id, score in self._dense]

    async def search_sparse(self, index_version, vector, limit):
        return [hit(chunk_id, score) for chunk_id, score in self._sparse]


class MutableState:
    def __init__(self) -> None:
        self.revision = "r2"
        self.active_chunk_ids: frozenset[str] | None = None

    async def active_snapshot(self, index_version: str) -> Snapshot:
        return Snapshot(
            index_version=index_version,
            active_revisions={"doc": self.revision},
            active_chunk_ids=self.active_chunk_ids,
        )


class CountingStore:
    def __init__(self, state: MutableState, *, empty_first: bool = False) -> None:
        self.state = state
        self.empty_first = empty_first
        self.dense_calls = 0
        self.sparse_calls = 0

    async def search_dense(self, index_version, vector, limit):
        self.dense_calls += 1
        if self.empty_first and self.dense_calls == 1:
            return []
        return [hit("e" * 64, 0.9, revision=self.state.revision)]

    async def search_sparse(self, index_version, vector, limit):
        self.sparse_calls += 1
        if self.empty_first and self.sparse_calls == 1:
            return []
        return [hit("e" * 64, 0.8, revision=self.state.revision)]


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
    assert [ref.source_id for ref in refs] == ["S1"]
    assert [ref.chunk_id for ref in refs] == ["a" * 64]


@pytest.mark.asyncio
async def test_hybrid_threshold_uses_raw_dense_evidence_score() -> None:
    retriever = HybridRetriever(
        vector_store=Store(),
        index_state=State(),
        index_lock=Lock(),
        sparse_encoder=Sparse(),
        index_version="v1",
        embedding_model_id="e5",
        dimension=2,
        evidence_threshold=0.8,
    )

    refs = await retriever.query(
        EmbeddedQuery(text="delivery", vector=(1.0, 0.0), provider_id="e5", dimension=2)
    )

    assert [ref.chunk_id for ref in refs] == ["a" * 64]
    assert refs[0].score == pytest.approx(0.9)


@pytest.mark.asyncio
async def test_hybrid_threshold_accepts_strong_dense_only_evidence() -> None:
    retriever = HybridRetriever(
        vector_store=DenseOnlyStore(),
        index_state=State(),
        index_lock=Lock(),
        sparse_encoder=Sparse(),
        index_version="v1",
        embedding_model_id="e5",
        dimension=2,
        evidence_threshold=0.8,
    )

    refs = await retriever.query(
        EmbeddedQuery(text="delivery", vector=(1.0, 0.0), provider_id="e5", dimension=2)
    )

    assert [ref.chunk_id for ref in refs] == ["a" * 64]


@pytest.mark.asyncio
async def test_retrieval_diagnostic_is_content_free_and_records_rejected_lane_scores() -> None:
    retriever = HybridRetriever(
        vector_store=ScoreStore(dense_score=0.78, sparse_score=0.8),
        index_state=State(),
        index_lock=Lock(),
        sparse_encoder=FlexibleSparse(),
        index_version="v1",
        embedding_model_id="e5",
        dimension=2,
        evidence_threshold=0.8,
    )

    refs = await retriever.query(
        EmbeddedQuery(
            text="private launch phrase",
            vector=(1.0, 0.0),
            provider_id="e5",
            dimension=2,
        )
    )

    diagnostic = retriever.latest_diagnostic
    assert refs == []
    assert diagnostic is not None
    assert re.fullmatch(r"[0-9a-f]{64}", diagnostic.query_sha256)
    assert re.fullmatch(r"[0-9a-f]{64}", diagnostic.snapshot_sha256)
    assert diagnostic.dense_top_score == pytest.approx(0.78)
    assert diagnostic.sparse_top_score == pytest.approx(0.8)
    assert diagnostic.gate_passed is False
    assert "private launch phrase" not in json.dumps(asdict(diagnostic))


@pytest.mark.asyncio
async def test_query_diagnostic_hash_is_stable_only_within_retriever_instance() -> None:
    def make_retriever() -> HybridRetriever:
        return HybridRetriever(
            vector_store=ScoreStore(dense_score=0.9, sparse_score=1.0),
            index_state=State(),
            index_lock=Lock(),
            sparse_encoder=FlexibleSparse(),
            index_version="v1",
            embedding_model_id="e5",
            dimension=2,
            evidence_threshold=0.8,
        )

    prepared = EmbeddedQuery(
        text="same private query",
        vector=(1.0, 0.0),
        provider_id="e5",
        dimension=2,
    )
    first_retriever = make_retriever()
    first = await first_retriever.query_with_diagnostic(prepared)
    repeated = await first_retriever.query_with_diagnostic(prepared)
    other = await make_retriever().query_with_diagnostic(prepared)

    assert first.diagnostic is not None
    assert repeated.diagnostic is not None
    assert other.diagnostic is not None
    assert re.fullmatch(r"[0-9a-f]{64}", first.diagnostic.query_sha256)
    assert first.diagnostic.query_sha256 == repeated.diagnostic.query_sha256
    assert first.diagnostic.query_sha256 != other.diagnostic.query_sha256


@pytest.mark.asyncio
async def test_concurrent_query_diagnostics_remain_paired_with_their_queries() -> None:
    lock = FirstExitBlockingLock()
    retriever = HybridRetriever(
        vector_store=QuerySpecificScoreStore(),
        index_state=State(),
        index_lock=lock,
        sparse_encoder=FlexibleSparse(),
        index_version="v1",
        embedding_model_id="e5",
        dimension=2,
        evidence_threshold=0.8,
    )
    first_query = EmbeddedQuery(
        text="first private query",
        vector=(1.0, 0.0),
        provider_id="e5",
        dimension=2,
    )
    second_query = EmbeddedQuery(
        text="second private query",
        vector=(0.0, 1.0),
        provider_id="e5",
        dimension=2,
    )

    first_task = asyncio.create_task(retriever.query_with_diagnostic(first_query))
    await lock.first_exit_entered.wait()
    second = await retriever.query_with_diagnostic(second_query)
    lock.release_first_exit.set()
    first = await first_task

    assert first.diagnostic is not None
    assert second.diagnostic is not None
    assert first.sources[0].score == pytest.approx(0.9)
    assert second.sources[0].score == pytest.approx(0.86)
    assert first.diagnostic.dense_top_score == pytest.approx(first.sources[0].score)
    assert second.diagnostic.dense_top_score == pytest.approx(second.sources[0].score)
    assert first.diagnostic.query_sha256 != second.diagnostic.query_sha256


@pytest.mark.asyncio
async def test_same_text_with_different_embedding_does_not_reuse_cached_result() -> None:
    retriever = HybridRetriever(
        vector_store=QuerySpecificScoreStore(),
        index_state=State(),
        index_lock=Lock(),
        sparse_encoder=FlexibleSparse(),
        index_version="v1",
        embedding_model_id="e5",
        dimension=2,
        evidence_threshold=0.8,
    )

    first = await retriever.query_with_diagnostic(
        EmbeddedQuery(
            text="same private query",
            vector=(1.0, 0.0),
            provider_id="e5",
            dimension=2,
        )
    )
    second = await retriever.query_with_diagnostic(
        EmbeddedQuery(
            text="same private query",
            vector=(0.0, 1.0),
            provider_id="e5",
            dimension=2,
        )
    )

    assert first.sources[0].score == pytest.approx(0.9)
    assert second.sources[0].score == pytest.approx(0.86)
    assert first.diagnostic is not None and second.diagnostic is not None
    assert first.diagnostic.dense_top_score == pytest.approx(0.9)
    assert second.diagnostic.dense_top_score == pytest.approx(0.86)


@pytest.mark.asyncio
async def test_diagnostic_scores_are_paired_from_first_passing_fused_candidate() -> None:
    retriever = HybridRetriever(
        vector_store=LanePairStore(
            dense=(("a" * 64, 0.95), ("b" * 64, 0.8)),
            sparse=(("b" * 64, 2.0), ("a" * 64, 0.1)),
        ),
        index_state=State(),
        index_lock=Lock(),
        sparse_encoder=FlexibleSparse(),
        index_version="v1",
        embedding_model_id="e5",
        dimension=2,
        evidence_threshold=0.8,
    )

    result = await retriever.query_with_diagnostic(
        EmbeddedQuery(
            text="paired passing query",
            vector=(1.0, 0.0),
            provider_id="e5",
            dimension=2,
        )
    )

    assert result.diagnostic is not None
    assert result.sources[0].chunk_id == "b" * 64
    assert result.diagnostic.dense_top_score == pytest.approx(0.8)
    assert result.diagnostic.sparse_top_score == pytest.approx(2.0)
    assert result.diagnostic.gate_passed is True


@pytest.mark.asyncio
async def test_rejected_diagnostic_skips_sparse_only_fused_candidate() -> None:
    retriever = HybridRetriever(
        vector_store=LanePairStore(
            dense=(("b" * 64, 0.78),),
            sparse=(("a" * 64, 100.0), ("b" * 64, 0.1)),
        ),
        index_state=State(),
        index_lock=Lock(),
        sparse_encoder=FlexibleSparse(),
        index_version="v1",
        embedding_model_id="e5",
        dimension=2,
        evidence_threshold=0.8,
    )

    result = await retriever.query_with_diagnostic(
        EmbeddedQuery(
            text="paired rejected query",
            vector=(1.0, 0.0),
            provider_id="e5",
            dimension=2,
        )
    )

    assert result.sources == ()
    assert result.diagnostic is not None
    assert result.diagnostic.dense_top_score == pytest.approx(0.78)
    assert result.diagnostic.sparse_top_score == pytest.approx(0.1)
    assert result.diagnostic.gate_passed is False


@pytest.mark.asyncio
async def test_diagnostic_scores_are_none_when_no_fused_candidate_exists() -> None:
    retriever = HybridRetriever(
        vector_store=LanePairStore(dense=(), sparse=()),
        index_state=State(),
        index_lock=Lock(),
        sparse_encoder=FlexibleSparse(),
        index_version="v1",
        embedding_model_id="e5",
        dimension=2,
        evidence_threshold=0.8,
    )

    result = await retriever.query_with_diagnostic(
        EmbeddedQuery(
            text="empty retrieval query",
            vector=(1.0, 0.0),
            provider_id="e5",
            dimension=2,
        )
    )

    assert result.sources == ()
    assert result.diagnostic is not None
    assert result.diagnostic.dense_top_score is None
    assert result.diagnostic.sparse_top_score is None
    assert result.diagnostic.gate_passed is False


@pytest.mark.asyncio
async def test_successful_exact_query_cache_is_bounded_to_active_snapshot() -> None:
    state = MutableState()
    store = CountingStore(state)
    retriever = HybridRetriever(
        vector_store=store,
        index_state=state,
        index_lock=Lock(),
        sparse_encoder=Sparse(),
        index_version="v1",
        embedding_model_id="e5",
        dimension=2,
        evidence_threshold=0.8,
    )

    first = await retriever.query(
        EmbeddedQuery(text="delivery", vector=(1.0, 0.0), provider_id="e5", dimension=2)
    )
    repeated = await retriever.query(
        EmbeddedQuery(text=" delivery ", vector=(1.0, 0.0), provider_id="e5", dimension=2)
    )
    assert repeated == first
    assert (store.dense_calls, store.sparse_calls) == (1, 1)

    state.revision = "r3"
    refreshed = await retriever.query(
        EmbeddedQuery(text="delivery", vector=(1.0, 0.0), provider_id="e5", dimension=2)
    )
    assert refreshed[0].document_revision == "r3"
    assert (store.dense_calls, store.sparse_calls) == (2, 2)


@pytest.mark.asyncio
async def test_cache_is_invalidated_when_active_chunk_snapshot_changes() -> None:
    state = MutableState()
    state.active_chunk_ids = frozenset({"e" * 64})
    store = CountingStore(state)
    retriever = HybridRetriever(
        vector_store=store,
        index_state=state,
        index_lock=Lock(),
        sparse_encoder=Sparse(),
        index_version="v1",
        embedding_model_id="e5",
        dimension=2,
        evidence_threshold=0.8,
    )
    prepared = EmbeddedQuery(
        text="delivery", vector=(1.0, 0.0), provider_id="e5", dimension=2
    )

    first_refs = await retriever.query(prepared)
    first = retriever.latest_diagnostic
    state.active_chunk_ids = frozenset({"f" * 64})
    second_refs = await retriever.query(prepared)
    second = retriever.latest_diagnostic

    assert first is not None and second is not None
    assert [ref.chunk_id for ref in first_refs] == ["e" * 64]
    assert second_refs == []
    assert first.snapshot_sha256 != second.snapshot_sha256
    assert (store.dense_calls, store.sparse_calls) == (2, 2)


@pytest.mark.asyncio
async def test_empty_query_result_is_not_cached() -> None:
    state = MutableState()
    store = CountingStore(state, empty_first=True)
    retriever = HybridRetriever(
        vector_store=store,
        index_state=state,
        index_lock=Lock(),
        sparse_encoder=Sparse(),
        index_version="v1",
        embedding_model_id="e5",
        dimension=2,
        evidence_threshold=0.8,
    )
    prepared = EmbeddedQuery(
        text="delivery", vector=(1.0, 0.0), provider_id="e5", dimension=2
    )

    assert await retriever.query(prepared) == []
    assert [ref.chunk_id for ref in await retriever.query(prepared)] == ["e" * 64]
    assert (store.dense_calls, store.sparse_calls) == (2, 2)


@pytest.mark.asyncio
async def test_hybrid_threshold_separates_strong_evidence_from_weak_consensus() -> None:
    prepared = EmbeddedQuery(
        text="delivery", vector=(1.0, 0.0), provider_id="e5", dimension=2
    )

    async def retrieve(dense_score: float, sparse_score: float):
        retriever = HybridRetriever(
            vector_store=ScoreStore(
                dense_score=dense_score,
                sparse_score=sparse_score,
            ),
            index_state=State(),
            index_lock=Lock(),
            sparse_encoder=Sparse(),
            index_version="v1",
            embedding_model_id="e5",
            dimension=2,
            evidence_threshold=0.8,
        )
        return await retriever.query(prepared)

    strong = await retrieve(0.85, 0.960906)
    weak = await retrieve(0.789, 0.960906)

    assert [ref.chunk_id for ref in strong] == ["d" * 64]
    assert weak == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "dense_score", "sparse_score", "expected"),
    (
        ("strong boundary", 0.85, 0.0, True),
        ("paired boundary", 0.8, 0.9, True),
        ("below dense boundary", 0.799999, 0.9, False),
        ("below sparse boundary", 0.8, 0.899999, False),
        ("calibrated zh evidence", 0.809512, 0.960906, True),
        ("calibrated en evidence", 0.866952, 1.921812, True),
        ("calibrated mixed evidence", 0.836035, 1.441359, True),
        ("calibrated zh no evidence", 0.796690, 0.0, False),
        ("calibrated en no evidence", 0.759449, 0.960906, False),
        ("calibrated mixed no evidence", 0.781639, 0.0, False),
        ("observed no evidence variation", 0.797502, 0.960906, False),
        ("交付日期", 0.805, 0.960906, True),
        ("delivery date", 0.795, 0.960906, False),
        ("delivery date", 0.805, 1.30, True),
        ("混合 mixed", 0.805, 1.441359, True),
        ("无关问题", 0.805, 0.0, False),
        ("unrelated question", 0.789, 0.960906, False),
        ("unrelated question", 0.805, 0.89, False),
        ("无关 mixed", 0.805, 0.0, False),
    ),
)
async def test_hybrid_gate_uses_calibrated_lane_consensus(
    text: str,
    dense_score: float,
    sparse_score: float,
    expected: bool,
) -> None:
    retriever = HybridRetriever(
        vector_store=ScoreStore(
            dense_score=dense_score,
            sparse_score=sparse_score,
        ),
        index_state=State(),
        index_lock=Lock(),
        sparse_encoder=FlexibleSparse(),
        index_version="v1",
        embedding_model_id="e5",
        dimension=2,
        evidence_threshold=0.8,
    )

    refs = await retriever.query(
        EmbeddedQuery(text=text, vector=(1.0, 0.0), provider_id="e5", dimension=2)
    )

    assert bool(refs) is expected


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
