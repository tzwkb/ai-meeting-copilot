from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
import unicodedata
from collections import OrderedDict
from collections.abc import Hashable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from copilot_service.providers.protocols import EmbeddedQuery
from copilot_service.retrieval.diagnostics import (
    DiagnosticRetrievalResult,
    RetrievalDiagnostic,
)
from copilot_service.retrieval.rrf import reciprocal_rank_fusion
from copilot_service.vector.models import SourceRef, SparseVector, VectorBackend, VectorHit


Item = TypeVar("Item", bound=Hashable)
_QUERY_CACHE_LIMIT = 128


@dataclass(frozen=True, slots=True)
class HybridRankedItem(Generic[Item]):
    item: Item
    fusion_score: float
    dense_score: float | None
    sparse_score: float | None


@dataclass(frozen=True, slots=True)
class _CachedRetrieval:
    refs: tuple[SourceRef, ...]
    diagnostic: RetrievalDiagnostic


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
        self._cache_snapshot_sha256: str | None = None
        self._query_cache: OrderedDict[
            tuple[str, tuple[float, ...]], _CachedRetrieval
        ] = OrderedDict()
        self._diagnostic_hmac_key = secrets.token_bytes(32)
        self._diagnostic_sequence = 0
        self._latest_diagnostic: RetrievalDiagnostic | None = None

    @property
    def latest_diagnostic(self) -> RetrievalDiagnostic | None:
        return self._latest_diagnostic

    async def query_with_diagnostic(
        self, prepared: EmbeddedQuery
    ) -> DiagnosticRetrievalResult:
        return await self._query_result(prepared)

    async def query(self, prepared: EmbeddedQuery) -> list[SourceRef]:
        return list((await self._query_result(prepared)).sources)

    async def _query_result(
        self, prepared: EmbeddedQuery
    ) -> DiagnosticRetrievalResult:
        if prepared.provider_id != self._embedding_model_id:
            raise ValueError("prepared query provider does not match active index")
        if prepared.dimension != self._dimension or len(prepared.vector) != self._dimension:
            raise ValueError("prepared query dimension does not match active index")
        async with self._index_lock.read():
            snapshot = await self._index_state.active_snapshot(self._index_version)
            snapshot_sha256 = _snapshot_sha256(snapshot, self._index_version)
            if snapshot_sha256 != self._cache_snapshot_sha256:
                self._query_cache.clear()
                self._cache_snapshot_sha256 = snapshot_sha256
            normalized_query = _normalize_query(prepared.text)
            query_key = (normalized_query, tuple(prepared.vector))
            query_sha256 = hmac.new(
                self._diagnostic_hmac_key,
                normalized_query.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            cached = self._query_cache.get(query_key)
            if cached is not None:
                self._query_cache.move_to_end(query_key)
                diagnostic = self._record_diagnostic(
                    query_sha256=query_sha256,
                    snapshot_sha256=snapshot_sha256,
                    dense_top_score=cached.diagnostic.dense_top_score,
                    sparse_top_score=cached.diagnostic.sparse_top_score,
                    gate_passed=cached.diagnostic.gate_passed,
                )
                return DiagnosticRetrievalResult(cached.refs, diagnostic)
            dense_candidate_limit = 50
            sparse_candidate_limit = (
                20 if _reconciliation_complete(self._vector_store) else 50
            )
            dense_hits = await self._vector_store.search_dense(
                self._index_version, prepared.vector, dense_candidate_limit
            )
            dense = [hit for hit in dense_hits if _is_active(snapshot, hit)]
            dense_by_id = _best_hits(dense)
            if self._mode == "dense":
                selected_dense = [
                    hit for hit in dense if hit.score >= self._evidence_threshold
                ][:5]
                expanded = await self._expand_adjacent_children(
                    [(hit, hit.score) for hit in selected_dense],
                    dense_by_id,
                )
                return self._cache_success(
                    query_key,
                    [
                        _source_ref(hit, score, rank)
                        for rank, (hit, score) in enumerate(expanded, 1)
                    ],
                    query_sha256=query_sha256,
                    snapshot_sha256=snapshot_sha256,
                    dense_top_score=_top_finite_score(dense),
                    sparse_top_score=None,
                )
            lexical = self._sparse_encoder.encode_query(prepared.text)
            sparse = _coerce_sparse(lexical)
            sparse_hits = await self._vector_store.search_sparse(
                self._index_version, sparse, sparse_candidate_limit
            )
            lexical_hits = [hit for hit in sparse_hits if _is_active(snapshot, hit)]
            by_id = _best_hits((*dense, *lexical_hits))
            fused = score_aware_hybrid_fusion(
                [(hit.chunk_id, hit.score) for hit in dense],
                [(hit.chunk_id, hit.score) for hit in lexical_hits],
                k=60,
            )
            selected = [
                (by_id[ranked.item], ranked.dense_score, ranked.sparse_score)
                for ranked in fused
                if ranked.item in by_id
                and ranked.dense_score is not None
                and _passes_hybrid_evidence_gate(
                    ranked,
                    baseline=self._evidence_threshold,
                )
            ][:5]
            diagnostic_dense_score: float | None
            diagnostic_sparse_score: float | None
            if selected:
                diagnostic_dense_score = selected[0][1]
                diagnostic_sparse_score = selected[0][2]
            else:
                rejected = next(
                    (
                        ranked
                        for ranked in fused
                        if ranked.item in by_id and ranked.dense_score is not None
                    ),
                    None,
                )
                diagnostic_dense_score = (
                    rejected.dense_score if rejected is not None else None
                )
                diagnostic_sparse_score = (
                    rejected.sparse_score if rejected is not None else None
                )
            expanded = await self._expand_adjacent_children(
                [(hit, score) for hit, score, _sparse_score in selected],
                dense_by_id,
            )
            return self._cache_success(
                query_key,
                [
                    _source_ref(hit, score, rank)
                    for rank, (hit, score) in enumerate(expanded, 1)
                ],
                query_sha256=query_sha256,
                snapshot_sha256=snapshot_sha256,
                dense_top_score=diagnostic_dense_score,
                sparse_top_score=diagnostic_sparse_score,
            )

    async def _expand_adjacent_children(
        self,
        selected: Sequence[tuple[VectorHit, float]],
        dense_by_id: Mapping[str, VectorHit],
    ) -> list[tuple[VectorHit, float]]:
        expanded: list[tuple[VectorHit, float]] = []
        emitted: set[str] = set()
        revisions: dict[str, object] = {}
        for hit, score in selected:
            if hit.chunk_id not in emitted:
                expanded.append((hit, score))
                emitted.add(hit.chunk_id)
            if len(expanded) >= 5:
                break
            document_id = str(hit.payload.get("document_id", ""))
            if not document_id:
                continue
            if document_id not in revisions:
                revisions[document_id] = await self._index_state.active_revision(
                    self._index_version,
                    document_id,
                )
            revision = revisions[document_id]
            chunk_ids = tuple(getattr(revision, "chunk_ids", ()))
            if str(getattr(revision, "revision", "")) != str(
                hit.payload.get("document_revision", "")
            ):
                continue
            try:
                position = chunk_ids.index(hit.chunk_id)
            except ValueError:
                continue
            if position + 1 >= len(chunk_ids):
                continue
            neighbor = dense_by_id.get(chunk_ids[position + 1])
            if (
                neighbor is None
                or neighbor.chunk_id in emitted
                or not _is_adjacent_child(hit, neighbor)
            ):
                continue
            expanded.append((neighbor, neighbor.score))
            emitted.add(neighbor.chunk_id)
        return expanded[:5]

    def _cache_success(
        self,
        key: tuple[str, tuple[float, ...]],
        refs: list[SourceRef],
        *,
        query_sha256: str,
        snapshot_sha256: str,
        dense_top_score: float | None,
        sparse_top_score: float | None,
    ) -> DiagnosticRetrievalResult:
        diagnostic = self._record_diagnostic(
            query_sha256=query_sha256,
            snapshot_sha256=snapshot_sha256,
            dense_top_score=dense_top_score,
            sparse_top_score=sparse_top_score,
            gate_passed=bool(refs),
        )
        if not refs:
            return DiagnosticRetrievalResult((), diagnostic)
        cached_refs = tuple(refs)
        self._query_cache[key] = _CachedRetrieval(cached_refs, diagnostic)
        self._query_cache.move_to_end(key)
        while len(self._query_cache) > _QUERY_CACHE_LIMIT:
            self._query_cache.popitem(last=False)
        return DiagnosticRetrievalResult(cached_refs, diagnostic)

    def _record_diagnostic(
        self,
        *,
        query_sha256: str,
        snapshot_sha256: str,
        dense_top_score: float | None,
        sparse_top_score: float | None,
        gate_passed: bool,
    ) -> RetrievalDiagnostic:
        self._diagnostic_sequence += 1
        diagnostic = RetrievalDiagnostic(
            sequence=self._diagnostic_sequence,
            query_sha256=query_sha256,
            snapshot_sha256=snapshot_sha256,
            dense_top_score=dense_top_score,
            sparse_top_score=sparse_top_score,
            gate_passed=gate_passed,
        )
        self._latest_diagnostic = diagnostic
        return diagnostic


def score_aware_hybrid_fusion(
    dense: Sequence[tuple[Item, float]],
    sparse: Sequence[tuple[Item, float]],
    *,
    k: int = 60,
) -> list[HybridRankedItem[Item]]:
    dense_scores = _best_lane_scores(dense)
    sparse_scores = _best_lane_scores(sparse)
    fused = reciprocal_rank_fusion(
        [[item for item, _score in dense], [item for item, _score in sparse]],
        k=k,
    )
    maximum_rrf = 2.0 / (k + 1)
    scored: list[HybridRankedItem[Item]] = []
    for item, rrf_score in fused:
        dense_confidence = _dense_confidence(dense_scores.get(item))
        sparse_confidence = _sparse_confidence(sparse_scores.get(item))
        if dense_confidence is not None and sparse_confidence is not None:
            raw_confidence = math.sqrt(dense_confidence * sparse_confidence)
        else:
            raw_confidence = dense_confidence or sparse_confidence or 0.0
        rank_consensus = min(1.0, rrf_score / maximum_rrf)
        scored.append(
            HybridRankedItem(
                item=item,
                fusion_score=rank_consensus * raw_confidence,
                dense_score=dense_scores.get(item),
                sparse_score=sparse_scores.get(item),
            )
        )
    return sorted(scored, key=lambda ranked: -ranked.fusion_score)


def _best_lane_scores(values: Sequence[tuple[Item, float]]) -> dict[Item, float]:
    result: dict[Item, float] = {}
    for item, score in values:
        if not math.isfinite(score):
            raise ValueError("hybrid lane score must be finite")
        result[item] = max(result.get(item, -math.inf), score)
    return result


def _passes_hybrid_evidence_gate(
    ranked: HybridRankedItem[Item],
    *,
    baseline: float,
) -> bool:
    dense = ranked.dense_score
    if dense is None:
        return False
    if dense + 1e-12 >= min(1.0, baseline + 0.05):
        return True
    sparse = ranked.sparse_score
    if sparse is None or dense + 1e-12 < baseline:
        return False
    return sparse >= 0.9


def _dense_confidence(score: float | None) -> float | None:
    if score is None:
        return None
    return min(1.0, max(0.0, (score + 1.0) / 2.0))


def _sparse_confidence(score: float | None) -> float | None:
    if score is None:
        return None
    positive = max(0.0, score)
    return positive / (1.0 + positive)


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


def _is_adjacent_child(parent: VectorHit, child: VectorHit) -> bool:
    if (
        child.payload.get("document_id") != parent.payload.get("document_id")
        or child.payload.get("document_revision")
        != parent.payload.get("document_revision")
    ):
        return False
    parent_path = _heading_path(parent.payload)
    child_path = _heading_path(child.payload)
    return len(child_path) > len(parent_path) and child_path[: len(parent_path)] == parent_path


def _heading_path(payload: Mapping[str, object]) -> tuple[str, ...]:
    headings = payload.get("heading_path", ())
    if not isinstance(headings, Sequence) or isinstance(headings, (str, bytes)):
        return ()
    return tuple(str(item) for item in headings)


def _active_revisions(snapshot: object) -> Mapping[str, str]:
    if isinstance(snapshot, Mapping):
        active = snapshot.get("active_revisions", snapshot)
    else:
        active = getattr(snapshot, "active_revisions", {})
    if not isinstance(active, Mapping):
        raise TypeError("active snapshot must expose active_revisions")
    return {str(key): str(value) for key, value in active.items()}


def _snapshot_sha256(snapshot: object, index_version: str) -> str:
    active_chunk_ids = getattr(snapshot, "active_chunk_ids", None)
    if active_chunk_ids is None and isinstance(snapshot, Mapping):
        active_chunk_ids = snapshot.get("active_chunk_ids")
    payload = {
        "index_version": index_version,
        "active_revisions": sorted(_active_revisions(snapshot).items()),
        "active_chunk_ids": (
            sorted(str(item) for item in active_chunk_ids)
            if active_chunk_ids is not None
            else None
        ),
    }
    encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _top_finite_score(hits: Sequence[VectorHit]) -> float | None:
    finite = [hit.score for hit in hits if math.isfinite(hit.score)]
    return max(finite, default=None)


def _normalize_query(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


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
