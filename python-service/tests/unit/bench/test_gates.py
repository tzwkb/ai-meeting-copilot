from copilot_service.bench.gates import choose_asr, choose_retrieval, choose_vector_store
import math
from pathlib import Path

import yaml  # type: ignore[import-untyped]

from copilot_service.bench.models import AsrCandidate, RetrievalCandidate, VectorStoreCandidate


def test_asr_gate_rejects_fast_but_inaccurate_candidate() -> None:
    fast_bad = AsrCandidate("fast", 12.0, 12.0, 82.0, 70.0, 110.0, 0.0, 0.1)
    accurate = AsrCandidate("accurate", 14.0, 17.0, 92.0, 140.0, 230.0, 0.5, 0.2)
    decision = choose_asr([fast_bad, accurate])
    assert decision.status == "selected"
    assert decision.winner == "accurate"


def test_asr_gate_blocks_when_no_candidate_passes() -> None:
    bad = AsrCandidate("bad", 21.0, 27.0, 70.0, 90.0, 400.0, 3.0, 2.0)
    decision = choose_asr([bad])
    assert decision.status == "blocked_local_asr"
    assert decision.winner is None


def test_asr_prefers_earlier_partial_within_two_term_points() -> None:
    highest_terms = AsrCandidate("high-terms", 12.0, 14.0, 94.0, 210.0, 180.0, 0.0, 0.1)
    earlier = AsrCandidate("earlier", 12.0, 14.0, 92.0, 90.0, 210.0, 0.0, 0.1)
    assert choose_asr([highest_terms, earlier]).winner == "earlier"


def test_retrieval_gate_requires_every_language_and_safety_metric() -> None:
    failing = RetrievalCandidate("e5-hybrid", 90.0, 84.9, 91.0, 94.0, 100.0, 80.0)
    decision = choose_retrieval([failing])
    assert decision.status == "blocked_retrieval"
    assert decision.winner is None


def test_bge_wins_only_for_three_point_macro_gain_without_language_regression() -> None:
    e5 = RetrievalCandidate("e5-hybrid", 90.0, 88.0, 88.0, 92.0, 100.0, 90.0)
    bge = RetrievalCandidate("bge-m3", 88.0, 93.0, 94.0, 93.0, 100.0, 100.0)
    assert choose_retrieval([e5, bge]).winner == "bge-m3"

    regressed = RetrievalCandidate("bge-m3", 87.0, 95.0, 95.0, 93.0, 100.0, 100.0)
    assert choose_retrieval([e5, regressed]).winner == "e5-hybrid"


def test_bge_cannot_bypass_margin_when_e5_hybrid_misses_a_hard_gate() -> None:
    failing_e5 = RetrievalCandidate(
        "e5-hybrid", 84.9, 92.0, 92.0, 94.0, 100.0, 80.0
    )
    e5_dense = RetrievalCandidate(
        "e5-dense", 86.0, 90.0, 90.0, 94.0, 100.0, 80.0
    )
    bge = RetrievalCandidate("bge-m3", 87.0, 92.0, 92.0, 94.0, 100.0, 90.0)
    assert choose_retrieval([failing_e5, e5_dense, bge]).winner == "e5-dense"


def test_bge_dense_candidate_uses_the_same_replacement_gate() -> None:
    e5 = RetrievalCandidate("e5-hybrid", 90.0, 90.0, 90.0, 94.0, 100.0, 80.0)
    bge_dense = RetrievalCandidate(
        "bge-m3-dense", 91.0, 91.0, 91.0, 95.0, 100.0, 70.0
    )
    assert choose_retrieval([e5, bge_dense]).winner == "e5-hybrid"


def test_vector_store_prefers_local_then_edge_and_never_server() -> None:
    local = VectorStoreCandidate("local", "qdrant-client-local", 75.0, 0, 0, 3000.0)
    edge = VectorStoreCandidate("edge", "qdrant-edge-py", 60.0, 0, 0, 2000.0)
    server = VectorStoreCandidate("server", "qdrant-server", 20.0, 0, 0, 1000.0)
    assert choose_vector_store([server, edge, local]).winner == "local"


def test_vector_store_falls_back_to_edge_or_blocks() -> None:
    bad_local = VectorStoreCandidate("local", "qdrant-client-local", 81.0, 0, 0, 3000.0)
    edge = VectorStoreCandidate("edge", "qdrant-edge-py", 80.0, 0, 0, 4096.0)
    assert choose_vector_store([bad_local, edge]).winner == "edge"

    bad_edge = VectorStoreCandidate("edge", "qdrant-edge-py", 80.0, 1, 0, 4096.0)
    decision = choose_vector_store([bad_local, bad_edge])
    assert decision.status == "blocked_vector_store"
    assert decision.winner is None


def test_gates_reject_negative_nan_and_infinite_metrics() -> None:
    invalid_asr = AsrCandidate("nan", 10.0, 10.0, 92.0, math.nan, 200.0, 0.0, 0.0)
    invalid_retrieval = RetrievalCandidate(
        "e5-hybrid", 90.0, 90.0, 90.0, 95.0, 100.0, math.inf
    )
    invalid_vector = VectorStoreCandidate(
        "local", "qdrant-client-local", -1.0, 0, 0, 1000.0
    )
    assert choose_asr([invalid_asr]).status == "blocked_local_asr"
    assert choose_retrieval([invalid_retrieval]).status == "blocked_retrieval"
    assert choose_vector_store([invalid_vector]).status == "blocked_vector_store"


def test_committed_benchmark_configs_lock_exact_gate_values() -> None:
    root = Path(__file__).parents[4] / "benchmarks/config"
    asr = yaml.safe_load((root / "asr.yaml").read_text())
    retrieval = yaml.safe_load((root / "retrieval.yaml").read_text())
    vector = yaml.safe_load((root / "vector-store.yaml").read_text())
    assert asr["hard_gates"] == {
        "cer_max_percent": 15.0,
        "wer_max_percent": 18.0,
        "term_recall_min_percent": 90.0,
        "final_p95_max_ms": 250.0,
        "early_cut_max_percent": 1.0,
        "rss_slope_max_mb_min": 1.0,
    }
    assert retrieval["hard_gates"] == {
        "recall_at_5_min_percent_per_language": 85.0,
        "citation_accuracy_min_percent": 90.0,
        "no_evidence_warning_percent": 100.0,
        "query_embedding_p95_max_ms": 120.0,
    }
    assert vector["hard_gates"] == {
        "query_p95_max_ms": 80.0,
        "update_visibility_failures": 0,
        "query_errors": 0,
        "rss_max_mb": 4096.0,
    }
