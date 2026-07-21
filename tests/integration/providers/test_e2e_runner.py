from __future__ import annotations

import copy
import importlib.util
from pathlib import Path
from types import ModuleType

import pytest


SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "validation" / "run-e2e.py"
PROVIDER_IDS = {
    "asr": "fake-selected-asr",
    "embedding": "fake-selected-embedding",
    "vector_store": "qdrant-client-local",
    "llm": "scripted-streaming-fake",
}
MODEL_IDS = {
    "asr": "fake-selected-asr-model",
    "embedding": "fake-selected-bilingual-model",
    "llm": "scripted-streaming-model",
}


def load_runner() -> ModuleType:
    spec = importlib.util.spec_from_file_location("run_e2e", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def request_record() -> dict[str, object]:
    return {
        "correlation_id": "turn-001",
        "last_valid_remote_sample_nanos": 1_000_000,
        "first_complete_speakable_sentence_nanos": 2_000_000,
        "timing_origin": "swift_native",
        "stage_durations_ms": {
            "query_embedding": 1.0,
            "qdrant": 1.0,
            "meeting_memory_45m": 1.0,
            "meeting_memory_2h": 1.0,
            "context_assembly": 1.0,
            "ipc_recovery": 1.0,
            "model_readiness": 1.0,
            "incremental_update": 1.0,
        },
        "provider_ids": dict(PROVIDER_IDS),
        "model_ids": dict(MODEL_IDS),
        "counts": {
            "query_embedding_calls": 1,
            "retrieval_generations": 1,
            "citation_integrity_checks": 1,
            "stale_ui_updates": 0,
            "external_source_count": 1,
            "evidence_detail_count": 1,
            "rendered_evidence_detail_count": 1,
        },
        "fake": True,
        "status": "complete",
        "degraded": False,
        "fabricated_citation_count": 0,
        "scanner_finding_count": 0,
    }


def hard_gates() -> dict[str, float]:
    return {
        "full_path_p50_max_ms": 10_000.0,
        "full_path_p95_max_ms": 10_000.0,
        "query_embedding_p95_max_ms": 10_000.0,
        "qdrant_p95_max_ms": 10_000.0,
        "meeting_memory_p95_max_ms": 10_000.0,
        "context_assembly_p95_max_ms": 10_000.0,
        "deadline_success_min_percent": 0.0,
        "ipc_recovery_p95_max_ms": 10_000.0,
        "model_readiness_p95_max_ms": 10_000.0,
        "rss_slope_max_mib_min": 10_000.0,
        "soak_duration_min_seconds": 7_200.0,
        "soak_sample_interval_seconds": 30.0,
        "soak_sample_tolerance_fraction": 0.1,
        "soak_smoke_tolerance_min_seconds": 0.05,
        "incremental_update_p95_max_ms": 10_000.0,
    }


def test_e2e_config_validates_the_release_soak_hard_gates() -> None:
    runner = load_runner()

    assert runner._validate_hard_gates(hard_gates())["soak_duration_min_seconds"] == 7_200.0


def test_e2e_config_rejects_an_overwide_smoke_tolerance() -> None:
    runner = load_runner()
    gates = hard_gates()
    gates["soak_smoke_tolerance_min_seconds"] = 1_000.0

    with pytest.raises(runner.E2EValidationError, match="hard_gates_invalid"):
        runner._validate_hard_gates(gates)


def build_gate(runner: ModuleType, request: dict[str, object]) -> dict[str, object]:
    return runner.build_gate(
        [{"correlation_id": "native", "status": "complete"}],
        runs=1,
        request_records=[request],
        hard_gates=hard_gates(),
        provider_ids=PROVIDER_IDS,
        model_ids=MODEL_IDS,
    )


def test_gate_accepts_only_a_complete_clean_request_with_exact_runtime_identity() -> None:
    runner = load_runner()

    gate = build_gate(runner, request_record())

    assert gate["status"] == "passed_deterministic"
    assert gate["reasons"] == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("status", "failed"),
        ("degraded", True),
        ("fabricated_citation_count", 1),
        ("scanner_finding_count", 1),
        ("provider_ids", {**PROVIDER_IDS, "llm": "wrong-provider"}),
        ("provider_ids", {**PROVIDER_IDS, "unexpected": "extra-provider"}),
        ("model_ids", {**MODEL_IDS, "llm": "wrong-model"}),
    ],
)
def test_gate_rejects_any_request_that_is_not_release_clean(
    field: str,
    value: object,
) -> None:
    runner = load_runner()
    request = copy.deepcopy(request_record())
    request[field] = value

    gate = build_gate(runner, request)

    assert gate["status"] == "failed"
    assert "deterministic_request_correctness_failed" in gate["reasons"]
