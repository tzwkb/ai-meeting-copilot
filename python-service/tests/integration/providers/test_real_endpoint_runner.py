from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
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
        "runtime_mode": "source_debug",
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
        "launchMode": "source_debug",
        "runtimeValidationStatus": "provisional_unvalidated",
        "releaseEligible": False,
        "turnCount": 100,
        "requests": requests,
    }


def test_driver_command_uses_references_and_never_accepts_a_secret(tmp_path: Path) -> None:
    runner = load_runner()
    config = runner.RealEndpointConfig.from_mapping(valid_config(), tmp_path)

    command = runner.build_driver_command(config, turns=100, report=tmp_path / "native.json")

    assert command == [
        str(tmp_path / "native-driver"),
        "--runtime-mode",
        "source-debug",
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
        "--failure-report",
        str(tmp_path / "native.failure.json"),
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
        runner.validate_driver_report(
            report,
            provider_id="provider-reference",
            turns=100,
            expected_launch_mode="source_debug",
        )


@pytest.mark.parametrize(
    ("runtime_mode", "service_root", "accepted"),
    [
        ("source_debug", "python-service", True),
        ("source_debug", None, False),
        ("bundled_release", None, True),
        ("bundled_release", "python-service", False),
    ],
)
def test_config_runtime_mode_service_root_matrix(
    tmp_path: Path,
    runtime_mode: str,
    service_root: str | None,
    accepted: bool,
) -> None:
    runner = load_runner()
    value = {**valid_config(), "runtime_mode": runtime_mode, "service_root": service_root}

    if accepted:
        config = runner.RealEndpointConfig.from_mapping(value, tmp_path)
        assert config.runtime_mode == runtime_mode
    else:
        with pytest.raises(runner.RealEndpointValidationError):
            runner.RealEndpointConfig.from_mapping(value, tmp_path)


def test_bundled_release_fails_closed_before_keychain_or_fixture_access(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    value = {**valid_config(), "runtime_mode": "bundled_release", "service_root": None}
    config = runner.RealEndpointConfig.from_mapping(value, tmp_path)
    monkeypatch.setattr(
        runner,
        "_keychain_item_exists",
        lambda provider_id, service: pytest.fail("Keychain must not be inspected"),
    )

    assert config.blocking_reasons(100) == ["bundled_release_harness_unavailable"]


@pytest.mark.parametrize(
    ("launch_mode", "runtime_status", "release_eligible"),
    [
        ("source_debug", "final_validated", False),
        ("source_debug", "provisional_unvalidated", True),
        ("bundled_release", "provisional_unvalidated", True),
        ("bundled_release", "final_validated", False),
    ],
)
def test_real_report_rejects_mode_status_eligibility_cross_pairs(
    launch_mode: str,
    runtime_status: str,
    release_eligible: bool,
) -> None:
    runner = load_runner()
    report = {
        **valid_report(),
        "launchMode": launch_mode,
        "runtimeValidationStatus": runtime_status,
        "releaseEligible": release_eligible,
    }

    with pytest.raises(runner.RealEndpointValidationError):
        runner.validate_driver_report(
            report,
            provider_id="provider-reference",
            turns=100,
            expected_launch_mode="source_debug",
        )


@pytest.mark.parametrize(
    ("expected_launch_mode", "reported_launch_mode", "accepted"),
    [
        ("source_debug", "source_debug", True),
        ("source_debug", "bundled_release", False),
        ("bundled_release", "source_debug", False),
        ("bundled_release", "bundled_release", True),
    ],
)
def test_driver_report_is_bound_to_configured_runtime_mode(
    expected_launch_mode: str,
    reported_launch_mode: str,
    accepted: bool,
) -> None:
    runner = load_runner()
    report = valid_report()
    if reported_launch_mode == "bundled_release":
        report.update(
            launchMode="bundled_release",
            runtimeValidationStatus="final_validated",
            releaseEligible=True,
        )

    if accepted:
        validated = runner.validate_driver_report(
            report,
            provider_id="provider-reference",
            turns=100,
            expected_launch_mode=expected_launch_mode,
        )
        assert validated["launch_mode"] == expected_launch_mode
    else:
        with pytest.raises(
            runner.RealEndpointValidationError,
            match="^integration_report_runtime_mode_mismatch$",
        ):
            runner.validate_driver_report(
                report,
                provider_id="provider-reference",
                turns=100,
                expected_launch_mode=expected_launch_mode,
            )


def test_real_report_requires_runtime_identity_fields() -> None:
    runner = load_runner()
    report = valid_report()
    for key in ("launchMode", "runtimeValidationStatus", "releaseEligible"):
        report.pop(key)

    with pytest.raises(runner.RealEndpointValidationError, match="field_missing"):
        runner.validate_driver_report(
            report,
            provider_id="provider-reference",
            turns=100,
            expected_launch_mode="source_debug",
        )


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
            task17_report,
            provider_id="provider-reference",
            turns=100,
            expected_launch_mode="source_debug",
        )


def test_gate_uses_only_swift_native_total_and_passes_at_thresholds() -> None:
    runner = load_runner()
    report = runner.validate_driver_report(
        valid_report(),
        provider_id="provider-reference",
        turns=100,
        expected_launch_mode="source_debug",
    )

    gate = runner.evaluate_gate(
        report,
        runner.HardGates.from_mapping(valid_config()["hard_gates"]),
        valid_config()["distribution"],
    )

    assert gate["status"] == "passed_provisional_real_endpoint"
    assert gate["launch_mode"] == "source_debug"
    assert gate["runtime_validation_status"] == "provisional_unvalidated"
    assert gate["release_eligible"] is False
    assert runner.release_promotion_eligible(gate) is False
    assert gate["fake"] is False
    assert gate["timing_origin"] == "swift_native"
    assert gate["complete_suggestion_success_percent"] == 100.0
    assert gate["full_path_p50_ms"] == 500.0
    assert gate["full_path_p95_ms"] == 500.0
    assert gate["observed_distribution"] == valid_config()["distribution"]


def test_only_bundled_final_report_can_pass_release_gate() -> None:
    runner = load_runner()
    report = valid_report()
    report.update(
        launchMode="bundled_release",
        runtimeValidationStatus="final_validated",
        releaseEligible=True,
    )
    validated = runner.validate_driver_report(
        report,
        provider_id="provider-reference",
        turns=100,
        expected_launch_mode="bundled_release",
    )

    gate = runner.evaluate_gate(
        validated,
        runner.HardGates.from_mapping(valid_config()["hard_gates"]),
        valid_config()["distribution"],
    )

    assert gate["status"] == "passed_release_real_endpoint"
    assert gate["release_eligible"] is True
    assert runner.release_promotion_eligible(gate) is True


@pytest.mark.parametrize(
    ("launch_mode", "runtime_status", "release_eligible", "expected_status"),
    [
        (
            "source_debug",
            "provisional_unvalidated",
            False,
            "passed_provisional_real_endpoint",
        ),
        ("source_debug", "provisional_unvalidated", True, None),
        ("source_debug", "final_validated", False, None),
        ("source_debug", "final_validated", True, None),
        ("bundled_release", "provisional_unvalidated", False, None),
        ("bundled_release", "provisional_unvalidated", True, None),
        ("bundled_release", "final_validated", False, None),
        (
            "bundled_release",
            "final_validated",
            True,
            "passed_release_real_endpoint",
        ),
    ],
)
def test_gate_derives_status_only_from_complete_valid_runtime_identity(
    launch_mode: str,
    runtime_status: str,
    release_eligible: bool,
    expected_status: str | None,
) -> None:
    runner = load_runner()
    report = runner.validate_integration_report(
        valid_report(),
        scenario="real-endpoint",
        fake=False,
        expected_requests=100,
        provider_id="provider-reference",
    )
    report.update(
        launch_mode=launch_mode,
        runtime_validation_status=runtime_status,
        release_eligible=release_eligible,
    )

    gate = runner.evaluate_gate(
        report,
        runner.HardGates.from_mapping(valid_config()["hard_gates"]),
        valid_config()["distribution"],
    )

    if expected_status is not None:
        assert gate["status"] == expected_status
        assert "integration_report_runtime_identity_invalid" not in gate["reasons"]
    else:
        assert gate["status"] == "failed_real_endpoint"
        assert gate["reasons"] == ["integration_report_runtime_identity_invalid"]
        assert runner.release_promotion_eligible(gate) is False


def test_gate_rejects_missing_per_request_citation_audit() -> None:
    runner = load_runner()
    report = runner.validate_driver_report(
        valid_report(),
        provider_id="provider-reference",
        turns=100,
        expected_launch_mode="source_debug",
    )
    report["requests"][0]["counts"]["citation_integrity_checks"] = 0

    gate = runner.evaluate_gate(
        report,
        runner.HardGates.from_mapping(valid_config()["hard_gates"]),
        valid_config()["distribution"],
    )

    assert gate["status"] == "failed_real_endpoint"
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
        "launch_mode": "unknown",
        "reasons": ["endpoint_missing", "keychain_item_missing"],
        "release_eligible": False,
        "runtime_validation_status": "not_started",
        "schema_version": 1,
        "status": "blocked_real_endpoint",
    }
    assert "secret" not in output.read_text(encoding="utf-8").casefold()


def test_native_preflight_failure_propagates_only_allowlisted_fixed_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    config = runner.RealEndpointConfig.from_mapping(valid_config(), tmp_path)
    assert config.native_driver is not None
    assert config.fixture_manifest is not None
    config.native_driver.write_bytes(b"driver")
    config.fixture_manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config, "blocking_reasons", lambda turns: [])
    monkeypatch.setattr(runner, "_load_config", lambda path: config)

    def failed_driver(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        failure_path = Path(command[command.index("--failure-report") + 1])
        failure_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "status": "failed",
                    "error_code": "real_endpoint_runtime_unavailable",
                }
            ),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 2)

    monkeypatch.setattr(runner.subprocess, "run", failed_driver)
    output = tmp_path / "output"

    assert runner.main(["--config", str(tmp_path / "config.yaml"), "--output", str(output)]) == 2

    gate_path = output / "gate.json"
    native_report = output / "native.json"
    serialized = gate_path.read_text(encoding="utf-8")
    gate = json.loads(serialized)
    assert gate["reasons"] == ["real_endpoint_runtime_unavailable"]
    assert not native_report.exists()
    assert "stderr" not in serialized.casefold()
    assert "credential" not in serialized.casefold()
    assert str(tmp_path) not in serialized


def test_native_failure_result_rejects_extra_or_non_allowlisted_content(tmp_path: Path) -> None:
    runner = load_runner()
    failure = tmp_path / "failure.json"
    failure.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "status": "failed",
                "error_code": "real_endpoint_runtime_unavailable",
                "stderr": "credential=/private/path",
            }
        ),
        encoding="utf-8",
    )

    assert runner.read_native_failure_code(failure) == "native_driver_failed"


@pytest.mark.parametrize(
    "error_code",
    ["credential_store_unavailable", "credential_store_invalid_result"],
)
def test_native_failure_result_accepts_fixed_credential_store_codes(
    tmp_path: Path,
    error_code: str,
) -> None:
    runner = load_runner()
    failure = tmp_path / "failure.json"
    failure.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "status": "failed",
                "error_code": error_code,
            }
        ),
        encoding="utf-8",
    )

    assert runner.read_native_failure_code(failure) == error_code


def test_main_rejects_cross_mode_report_with_fixed_content_free_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    config = runner.RealEndpointConfig.from_mapping(valid_config(), tmp_path)
    assert config.native_driver is not None
    assert config.fixture_manifest is not None
    config.native_driver.write_bytes(b"driver")
    config.fixture_manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config, "blocking_reasons", lambda turns: [])
    monkeypatch.setattr(runner, "_load_config", lambda path: config)
    monkeypatch.setattr(
        runner,
        "run_sensitive_scanner",
        lambda root: pytest.fail("cross-mode report must fail before scanning"),
    )
    bundled_report = valid_report()
    bundled_report.update(
        launchMode="bundled_release",
        runtimeValidationStatus="final_validated",
        releaseEligible=True,
    )

    def completed_driver(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        report_path = Path(command[command.index("--report") + 1])
        report_path.write_text(json.dumps(bundled_report), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(runner.subprocess, "run", completed_driver)
    output = tmp_path / "output"

    assert runner.main([
        "--config",
        str(tmp_path / "config.yaml"),
        "--output",
        str(output),
    ]) == 2

    serialized = (output / "gate.json").read_text(encoding="utf-8")
    gate = json.loads(serialized)
    assert gate["status"] == "failed_real_endpoint"
    assert gate["reasons"] == ["integration_report_runtime_mode_mismatch"]
    assert gate["launch_mode"] == "source_debug"
    assert gate["release_eligible"] is False
    assert str(tmp_path) not in serialized
