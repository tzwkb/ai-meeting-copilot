from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest


SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "validation" / "run-real-endpoint.py"


def load_runner() -> ModuleType:
    spec = importlib.util.spec_from_file_location("run_real_endpoint", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def valid_config() -> dict[str, object]:
    return {
        "schema_version": 1,
        "native_driver": "native-driver",
        "service_root": "python-service",
        "fixture_manifest": "authorized-ids-only.json",
        "provider_id": "provider-reference",
        "keychain_service": "AI Meeting Copilot Tests",
        "endpoint_base_url": "https://endpoint.example.com/v1",
        "model_id": "deepseek-v4-flash",
        "distribution": {
            "zh": 34,
            "en": 33,
            "mixed": 33,
            "no_evidence": 10,
        },
        "warmup_count": 5,
        "hard_gates": {
            "complete_suggestion_success_min_percent": 95.0,
            "full_path_p50_max_ms": 1000.0,
            "full_path_p95_max_ms": 2000.0,
            "fabricated_citations_max": 0,
            "scanner_findings_max": 0,
        },
    }


def valid_report() -> dict[str, object]:
    requests = [
        {
            "correlation_id": f"turn-{index:03d}",
            "last_valid_remote_sample_nanos": index * 1_000_000_000,
            "first_complete_speakable_sentence_nanos": index * 1_000_000_000
            + 500_000_000,
            "timing_origin": "swift_native",
            "stage_durations_ms": {
                "asr": 100.0,
                "retrieval": 50.0,
                "generation": 300.0,
            },
            "provider_ids": {
                "asr": "selected-asr",
                "embedding": "selected-embedding",
                "llm": "provider-reference",
            },
            "model_ids": {
                "asr": "selected-asr-model",
                "embedding": "selected-embedding-model",
                "llm": "selected-llm-model",
            },
            "counts": {
                "citation_integrity_checks": 1,
                "query_embedding_calls": 1,
                "retrieval_generations": 1,
                "stale_ui_updates": 0,
                "external_source_count": int(index >= 10),
                "evidence_detail_count": int(index >= 10),
                "rendered_evidence_detail_count": int(index >= 10),
                "language_zh": int(index < 34),
                "language_en": int(34 <= index < 67),
                "language_mixed": int(index >= 67),
                "no_evidence_turn": int(index < 10),
            },
            "fake": False,
            "status": "complete",
            "degraded": False,
            "fabricated_citation_count": 0,
            "scanner_finding_count": 0,
        }
        for index in range(100)
    ]
    return {
        "scenarios": ["real-endpoint"],
        "warmupRepetitions": 5,
        "measuredRepetitions": 1,
        "measurements": [
            {"readyMilliseconds": 100.0, "recoveryMilliseconds": 200.0}
        ],
        "readyP95Milliseconds": None,
        "recoveryP95Milliseconds": None,
        "providerID": "provider-reference",
        "fake": False,
        "timingOrigin": "swift_native",
        "turnCount": 100,
        "requests": requests,
    }


def test_driver_command_uses_references_and_never_accepts_a_secret(tmp_path: Path) -> None:
    runner = load_runner()
    config = runner.RealEndpointConfig.from_mapping(valid_config(), tmp_path)

    command = runner.build_driver_command(config, turns=100, report=tmp_path / "native.json")

    assert command == [
        str(tmp_path / "native-driver"),
        "--service-root",
        str(tmp_path / "python-service"),
        "--scenario",
        "real-endpoint",
        "--repetitions",
        "1",
        "--fixture-manifest",
        str(tmp_path / "authorized-ids-only.json"),
        "--provider-id",
        "provider-reference",
        "--keychain-service",
        "AI Meeting Copilot Tests",
        "--turns",
        "100",
        "--report",
        str(tmp_path / "native.json"),
    ]
    assert all("secret" not in argument.casefold() for argument in command)


@pytest.mark.parametrize(
    "mutation",
    [
        {"scenarios": ["full-stack-fixture"]},
        {"providerID": None},
        {"fake": True},
        {"timingOrigin": None},
    ],
)
def test_real_report_rejects_wrong_or_missing_release_identity(
    mutation: dict[str, object],
) -> None:
    runner = load_runner()
    report = {**valid_report(), **mutation}

    with pytest.raises(runner.RealEndpointValidationError):
        runner.validate_driver_report(report, provider_id="provider-reference", turns=100)


def test_current_task17_report_is_rejected_as_missing_task19_timing_contract() -> None:
    runner = load_runner()
    task17_report = {
        "scenarios": ["real-endpoint"],
        "warmupRepetitions": 5,
        "measuredRepetitions": 1,
        "measurements": [{"readyMilliseconds": 10.0, "recoveryMilliseconds": 20.0}],
        "readyP95Milliseconds": None,
        "recoveryP95Milliseconds": None,
    }

    with pytest.raises(runner.RealEndpointValidationError, match="provider|timing|fake"):
        runner.validate_driver_report(
            task17_report, provider_id="provider-reference", turns=100
        )


def test_gate_uses_only_swift_native_total_and_passes_at_thresholds() -> None:
    runner = load_runner()
    report = runner.validate_driver_report(
        valid_report(), provider_id="provider-reference", turns=100
    )

    gate = runner.evaluate_gate(
        report,
        runner.HardGates.from_mapping(valid_config()["hard_gates"]),
        valid_config()["distribution"],
    )

    assert gate["status"] == "passed"
    assert gate["fake"] is False
    assert gate["timing_origin"] == "swift_native"
    assert gate["complete_suggestion_success_percent"] == 100.0
    assert gate["full_path_p50_ms"] == 500.0
    assert gate["full_path_p95_ms"] == 500.0
    assert gate["observed_distribution"] == valid_config()["distribution"]


def test_gate_rejects_missing_per_request_citation_audit() -> None:
    runner = load_runner()
    report = runner.validate_driver_report(
        valid_report(), provider_id="provider-reference", turns=100
    )
    report["requests"][0]["counts"]["citation_integrity_checks"] = 0

    gate = runner.evaluate_gate(
        report,
        runner.HardGates.from_mapping(valid_config()["hard_gates"]),
        valid_config()["distribution"],
    )

    assert gate["status"] == "failed"
    assert "citation_integrity_audit_missing" in gate["reasons"]


def test_missing_endpoint_or_keychain_writes_content_free_blocked_gate(
    tmp_path: Path,
) -> None:
    runner = load_runner()
    output = tmp_path / "gate.json"

    runner.write_blocked_gate(output, ["endpoint_missing", "keychain_item_missing"])

    value = json.loads(output.read_text(encoding="utf-8"))
    assert value == {
        "fake": False,
        "reasons": ["endpoint_missing", "keychain_item_missing"],
        "schema_version": 1,
        "status": "blocked_real_endpoint",
    }
    assert "secret" not in output.read_text(encoding="utf-8").casefold()
