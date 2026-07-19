from types import MappingProxyType

from copilot_service.bench.retrieval import (
    _CandidateRun,
    _Question,
    _hybrid_rank,
    _score,
)


def test_evidence_scoring_applies_threshold_calibrated_from_no_evidence() -> None:
    questions = (
        _Question("evidence", "evidence", "english", False, ()),
        _Question("no-evidence", "no-evidence", "english", True, ()),
    )
    run = _CandidateRun(
        name="e5-hybrid",
        model_key="e5",
        dimension=384,
        chunk_schema_id="chunk-v1",
        rankings=MappingProxyType(
            {
                "evidence": (("chunk", 0.02),),
                "no-evidence": (("chunk", 0.02),),
            }
        ),
        query_times_ms=(1.0, 1.0),
        retrieval_times_ms=(1.0, 1.0),
        mapped_gold=MappingProxyType(
            {
                "evidence": frozenset({"chunk"}),
                "no-evidence": frozenset(),
            }
        ),
        unmapped_gold_count=0,
        model_size_bytes=1,
        rss_mb=1.0,
    )

    scored = _score(run, questions)

    quality = scored.report["quality_metrics"]
    assert quality["english_recall_at_5_percent"] == 0.0
    assert quality["citation_accuracy_percent"] == 0.0
    assert quality["no_evidence_warning_percent"] == 100.0
    assert scored.failing_ids == ("evidence",)


def test_hybrid_calibration_separates_raw_score_strength_at_equal_lane_ranks() -> None:
    questions = (
        _Question("evidence", "evidence", "english", False, ()),
        _Question("no-evidence", "no-evidence", "english", True, ()),
    )
    evidence = _hybrid_rank((("relevant", 0.801775),), (("relevant", 0.960906),))
    no_evidence = _hybrid_rank((("noise", 0.793797),), (("noise", 0.960906),))
    run = _CandidateRun(
        name="e5-hybrid",
        model_key="e5",
        dimension=384,
        chunk_schema_id="chunk-v1",
        rankings=MappingProxyType(
            {
                "evidence": evidence,
                "no-evidence": no_evidence,
            }
        ),
        query_times_ms=(1.0, 1.0),
        retrieval_times_ms=(1.0, 1.0),
        mapped_gold=MappingProxyType(
            {
                "evidence": frozenset({"relevant"}),
                "no-evidence": frozenset(),
            }
        ),
        unmapped_gold_count=0,
        model_size_bytes=1,
        rss_mb=1.0,
    )

    scored = _score(run, questions)

    assert scored.evidence_threshold == 0.8
    assert no_evidence[0][1] < scored.evidence_threshold <= evidence[0][1]
    assert scored.report["quality_metrics"] == {
        "chinese_recall_at_5_percent": 0.0,
        "english_recall_at_5_percent": 100.0,
        "mixed_recall_at_5_percent": 0.0,
        "citation_accuracy_percent": 100.0,
        "no_evidence_warning_percent": 100.0,
        "unmapped_gold_count": 0.0,
    }
    assert scored.failing_ids == ()
