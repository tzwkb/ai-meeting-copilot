from collections.abc import Iterable
import math

from copilot_service.bench.models import (
    AsrCandidate,
    GateDecision,
    RetrievalCandidate,
    VectorStoreCandidate,
)


def choose_asr(candidates: list[AsrCandidate]) -> GateDecision:
    passing = [
        value
        for value in candidates
        if _finite_nonnegative(
            value.cer_percent,
            value.wer_percent,
            value.term_recall_percent,
            value.first_usable_partial_p95_ms,
            value.final_p95_ms,
            value.early_cut_percent,
            value.rss_slope_mb_min,
        )
        and value.cer_percent <= 15.0
        and value.wer_percent <= 18.0
        and value.term_recall_percent >= 90.0
        and value.final_p95_ms <= 250.0
        and value.early_cut_percent <= 1.0
        and value.rss_slope_mb_min <= 1.0
    ]
    if not passing:
        return GateDecision("blocked_local_asr", None, ("no candidate passed every hard gate",))
    best_terms = max(item.term_recall_percent for item in passing)
    eligible = [item for item in passing if best_terms - item.term_recall_percent <= 2.0]
    winner = min(
        eligible,
        key=lambda item: (
            item.first_usable_partial_p95_ms,
            item.final_p95_ms,
            item.cer_percent + item.wer_percent,
        ),
    )
    return GateDecision("selected", winner.name, ())


def _retrieval_passes(candidate: RetrievalCandidate) -> bool:
    return (
        _finite_nonnegative(
            candidate.chinese_recall_at_5_percent,
            candidate.english_recall_at_5_percent,
            candidate.mixed_recall_at_5_percent,
            candidate.citation_accuracy_percent,
            candidate.no_evidence_warning_percent,
            candidate.query_embedding_p95_ms,
        )
        and candidate.chinese_recall_at_5_percent >= 85.0
        and candidate.english_recall_at_5_percent >= 85.0
        and candidate.mixed_recall_at_5_percent >= 85.0
        and candidate.citation_accuracy_percent >= 90.0
        and candidate.no_evidence_warning_percent == 100.0
        and candidate.query_embedding_p95_ms <= 120.0
    )


def choose_retrieval(candidates: list[RetrievalCandidate]) -> GateDecision:
    passing = [candidate for candidate in candidates if _retrieval_passes(candidate)]
    if not passing:
        return GateDecision("blocked_retrieval", None, ("no candidate passed every hard gate",))

    all_by_name = {candidate.name: candidate for candidate in candidates}
    e5_reference = all_by_name.get("e5-hybrid")
    bge_candidates = [candidate for candidate in passing if candidate.name.startswith("bge-m3")]
    eligible = [candidate for candidate in passing if not candidate.name.startswith("bge-m3")]
    if e5_reference is not None and bge_candidates:
        bge = max(bge_candidates, key=lambda item: item.macro_recall_at_5_percent)
        no_regression = all(
            bge_value >= e5_value - 2.0
            for bge_value, e5_value in zip(
                _language_recalls(bge), _language_recalls(e5_reference), strict=True
            )
        )
        if (
            bge.macro_recall_at_5_percent
            - e5_reference.macro_recall_at_5_percent
            >= 3.0
            and no_regression
        ):
            eligible.extend(bge_candidates)

    if not eligible:
        return GateDecision(
            "blocked_retrieval",
            None,
            ("BGE-M3 did not clear the approved E5 replacement margin",),
        )
    winner = max(
        eligible,
        key=lambda item: (
            item.macro_recall_at_5_percent,
            item.citation_accuracy_percent,
            -item.query_embedding_p95_ms,
        ),
    )
    return GateDecision("selected", winner.name, ())


def _language_recalls(candidate: RetrievalCandidate) -> Iterable[float]:
    return (
        candidate.chinese_recall_at_5_percent,
        candidate.english_recall_at_5_percent,
        candidate.mixed_recall_at_5_percent,
    )


def choose_vector_store(candidates: list[VectorStoreCandidate]) -> GateDecision:
    passing = {
        candidate.kind: candidate
        for candidate in candidates
        if candidate.kind != "qdrant-server"
        and _finite_nonnegative(candidate.query_p95_ms, candidate.rss_mb)
        and candidate.update_visibility_failures >= 0
        and candidate.query_errors >= 0
        and candidate.query_p95_ms <= 80.0
        and candidate.update_visibility_failures == 0
        and candidate.query_errors == 0
        and candidate.rss_mb <= 4096.0
    }
    for kind in ("qdrant-client-local", "qdrant-edge-py"):
        if winner := passing.get(kind):
            return GateDecision("selected", winner.name, ())
    return GateDecision(
        "blocked_vector_store", None, ("neither in-process candidate passed every hard gate",)
    )


def _finite_nonnegative(*values: float) -> bool:
    return all(math.isfinite(value) and value >= 0.0 for value in values)
