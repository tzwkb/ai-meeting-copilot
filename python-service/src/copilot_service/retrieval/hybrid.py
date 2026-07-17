from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from copilot_service.providers.protocols import EmbeddedQuery
from copilot_service.retrieval.rrf import reciprocal_rank_fusion
from copilot_service.vector.models import SourceRef, SparseVector, VectorBackend, VectorHit


class HybridRetriever:
    def __init__(
        self,
        *,
        vector_store: VectorBackend,
        index_state: Any,
        index_lock: Any,
        sparse_encoder: Any,
        index_version: str,
        embedding_model_id: str,
        dimension: int,
        evidence_threshold: float,
        mode: str = "hybrid",
    ) -> None:
        if dimension <= 0:
            raise ValueError("retrieval dimension must be positive")
        if not 0 <= evidence_threshold <= 1:
            raise ValueError("evidence threshold must be between zero and one")
        if mode not in {"dense", "hybrid"}:
            raise ValueError("retrieval mode must be dense or hybrid")
        self._vector_store = vector_store
        self._index_state = index_state
        self._index_lock = index_lock
        self._sparse_encoder = sparse_encoder
        self._index_version = index_version
        self._embedding_model_id = embedding_model_id
        self._dimension = dimension
        self._evidence_threshold = evidence_threshold
        self._mode = mode

    async def query(self, prepared: EmbeddedQuery) -> list[SourceRef]:
        if prepared.provider_id != self._embedding_model_id:
            raise ValueError("prepared query provider does not match active index")
        if prepared.dimension != self._dimension or len(prepared.vector) != self._dimension:
            raise ValueError("prepared query dimension does not match active index")
        async with self._index_lock.read():
            snapshot = await self._index_state.active_snapshot(self._index_version)
            candidate_limit = 20 if _reconciliation_complete(self._vector_store) else 50
            dense_hits = await self._vector_store.search_dense(
                self._index_version, prepared.vector, candidate_limit
            )
            dense = [hit for hit in dense_hits if _is_active(snapshot, hit)]
            if self._mode == "dense":
                selected_dense = [
                    hit for hit in dense if hit.score >= self._evidence_threshold
                ][:5]
                return [
                    _source_ref(hit, hit.score, rank)
                    for rank, hit in enumerate(selected_dense, 1)
                ]
            lexical = self._sparse_encoder.encode_query(prepared.text)
            sparse = _coerce_sparse(lexical)
            sparse_hits = await self._vector_store.search_sparse(
                self._index_version, sparse, candidate_limit
            )
            lexical_hits = [hit for hit in sparse_hits if _is_active(snapshot, hit)]
            by_id = _best_hits((*dense, *lexical_hits))
            fused = reciprocal_rank_fusion(
                [[hit.chunk_id for hit in dense], [hit.chunk_id for hit in lexical_hits]],
                k=60,
            )
            selected = [
                (by_id[chunk_id], score)
                for chunk_id, score in fused
                if chunk_id in by_id and score >= self._evidence_threshold
            ][:5]
            return [_source_ref(hit, score, rank) for rank, (hit, score) in enumerate(selected, 1)]


def _coerce_sparse(value: object) -> SparseVector:
    if isinstance(value, SparseVector):
        return value
    indices = tuple(int(item) for item in getattr(value, "indices"))
    values = tuple(float(item) for item in getattr(value, "values"))
    return SparseVector(indices=indices, values=values)


def _best_hits(hits: Sequence[VectorHit]) -> dict[str, VectorHit]:
    result: dict[str, VectorHit] = {}
    for hit in hits:
        current = result.get(hit.chunk_id)
        if current is None or hit.score > current.score:
            result[hit.chunk_id] = hit
    return result


def _active_revisions(snapshot: object) -> Mapping[str, str]:
    if isinstance(snapshot, Mapping):
        active = snapshot.get("active_revisions", snapshot)
    else:
        active = getattr(snapshot, "active_revisions", {})
    if not isinstance(active, Mapping):
        raise TypeError("active snapshot must expose active_revisions")
    return {str(key): str(value) for key, value in active.items()}


def _is_active(snapshot: object, hit: VectorHit) -> bool:
    payload = hit.payload
    if payload.get("index_version") is None:
        return False
    if str(payload["index_version"]) != str(
        getattr(snapshot, "index_version", payload["index_version"])
    ):
        return False
    document_id = str(payload.get("document_id", ""))
    revision = str(payload.get("document_revision", ""))
    if _active_revisions(snapshot).get(document_id) != revision:
        return False
    active_chunk_ids = getattr(snapshot, "active_chunk_ids", None)
    if active_chunk_ids is None and isinstance(snapshot, Mapping):
        active_chunk_ids = snapshot.get("active_chunk_ids")
    return active_chunk_ids is None or hit.chunk_id in active_chunk_ids


def _reconciliation_complete(vector_store: object) -> bool:
    value = getattr(vector_store, "reconciled", True)
    return bool(value() if callable(value) else value)


def _source_ref(hit: VectorHit, score: float, rank: int) -> SourceRef:
    payload = hit.payload
    headings = payload.get("heading_path", [])
    if not isinstance(headings, Sequence) or isinstance(headings, (str, bytes)):
        headings = []
    return SourceRef(
        source_id=f"S{rank}",
        chunk_id=hit.chunk_id,
        document_id=str(payload["document_id"]),
        document_revision=str(payload["document_revision"]),
        relative_path=str(payload["relative_path"]),
        title=str(payload.get("title", "")),
        heading_path=tuple(str(item) for item in headings),
        source_start_char=_payload_nonnegative_int(payload, "source_start_char"),
        source_end_char=_payload_nonnegative_int(payload, "source_end_char"),
        content=str(payload["content"]),
        content_hash=str(payload["content_hash"]),
        modified_at=str(payload["modified_at"]),
        score=score,
    )


def _payload_nonnegative_int(payload: Mapping[str, object], key: str) -> int:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"retrieval payload {key} must be a non-negative integer")
    return value
