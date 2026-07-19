from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
from types import ModuleType

import pytest


SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "validation" / "run-real-endpoint.py"
REPOSITORY = SCRIPT.parents[2]
EXPECTED_PROVIDER_IDS = {
    "asr": "whisper-cpp",
    "embedding": "e5-onnx",
    "vector_store": "qdrant-client-local",
    "llm": "deepseek",
}
EXPECTED_MODEL_IDS = {
    "asr": "whisper-large-v3-turbo-q5_0",
    "embedding": "intfloat/multilingual-e5-small",
    "llm": "deepseek-v4-flash",
}
RUNTIME_ATTESTATION = {
    "native_driver_sha256": "a" * 64,
    "service_source_tree_sha256": "b" * 64,
    "service_pyproject_sha256": "e" * 64,
    "service_uv_lock_sha256": "f" * 64,
    "debug_runtime_profile_sha256": "c" * 64,
    "debug_runtime_profile_schema_sha256": "d" * 64,
    "source_python_executable_sha256": "1" * 64,
    "source_python_runtime_tree_sha256": "2" * 64,
    "source_venv_tree_sha256": "3" * 64,
    "source_driver_environment_sha256": "4" * 64,
}


def load_runner() -> ModuleType:
    spec = importlib.util.spec_from_file_location("run_real_endpoint", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main_arguments(config: Path, output: Path) -> list[str]:
    return [
        "--config",
        str(config),
        "--expected-driver-sha256",
        "a" * 64,
        "--output",
        str(output),
    ]


def bind_report_to_command(
    report: dict[str, object],
    command: list[str],
) -> dict[str, object]:
    bound = copy.deepcopy(report)
    bound["runNonce"] = command[command.index("--run-nonce") + 1]
    return bound


def stub_runtime_attestation(
    runner: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        runner,
        "capture_runtime_attestation",
        lambda config, expected_driver_sha256, **kwargs: dict(RUNTIME_ATTESTATION),
    )


def valid_config() -> dict[str, object]:
    return {
        "schema_version": 1,
        "runtime_mode": "source_debug",
        "credential_source": "local_file",
        "native_driver": "native-driver",
        "service_root": "python-service",
        "fixture_manifest": "authorized-ids-only.json",
        "provider_id": "deepseek",
        "keychain_service": "AI Meeting Copilot Tests",
        "endpoint_base_url": "https://api.deepseek.com",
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


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://api.deepseek.com/",
        "https://api.deepseek.com/v1",
        "https://deepseek.example.com",
        "https://127.0.0.2",
        "https://192.168.1.5",
        "https://169.254.169.254",
    ],
)
def test_deepseek_provider_rejects_every_noncanonical_endpoint(
    tmp_path: Path,
    endpoint: str,
) -> None:
    runner = load_runner()
    value = valid_config()
    value["provider_id"] = "deepseek"
    value["endpoint_base_url"] = endpoint

    with pytest.raises(
        runner.RealEndpointValidationError,
        match="deepseek_endpoint_mismatch",
    ):
        runner.RealEndpointConfig.from_mapping(value, tmp_path)


def test_deepseek_provider_accepts_only_the_canonical_endpoint(tmp_path: Path) -> None:
    runner = load_runner()
    value = valid_config()
    value["provider_id"] = "deepseek"
    value["endpoint_base_url"] = "https://api.deepseek.com"

    config = runner.RealEndpointConfig.from_mapping(value, tmp_path)

    assert config.endpoint_base_url == "https://api.deepseek.com"


@pytest.mark.parametrize(
    ("runtime_mode", "credential_source", "accepted"),
    [
        ("source_debug", "local_file", True),
        ("source_debug", "keychain", False),
        ("bundled_release", "keychain", True),
        ("bundled_release", "local_file", False),
    ],
)
def test_config_requires_credential_source_matching_runtime_mode(
    tmp_path: Path,
    runtime_mode: str,
    credential_source: str,
    accepted: bool,
) -> None:
    runner = load_runner()
    value = {
        **valid_config(),
        "runtime_mode": runtime_mode,
        "credential_source": credential_source,
        "service_root": "python-service" if runtime_mode == "source_debug" else None,
    }

    if accepted:
        config = runner.RealEndpointConfig.from_mapping(value, tmp_path)
        assert config.credential_source == credential_source
    else:
        with pytest.raises(
            runner.RealEndpointValidationError,
            match="credential_source_runtime_mismatch",
        ):
            runner.RealEndpointConfig.from_mapping(value, tmp_path)


def test_config_exact_schema_requires_credential_source(tmp_path: Path) -> None:
    runner = load_runner()
    value = valid_config()
    del value["credential_source"]

    with pytest.raises(
        runner.RealEndpointValidationError,
        match="config_schema_invalid",
    ):
        runner.RealEndpointConfig.from_mapping(value, tmp_path)


def test_real_gate_rejects_nonallowlisted_provider(tmp_path: Path) -> None:
    runner = load_runner()
    value = valid_config()
    value["provider_id"] = "custom-compatible"
    value["endpoint_base_url"] = "https://api.example.com"

    with pytest.raises(
        runner.RealEndpointValidationError,
        match="real_endpoint_provider_not_allowlisted",
    ):
        runner.RealEndpointConfig.from_mapping(value, tmp_path)


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://127.1",
        "https://2130706433",
        "https://0x7f000001",
        "https://[::ffff:127.0.0.1]",
        "https://10.0.0.1",
        "https://169.254.169.254",
        "https://localhost.",
        "https://fixture.localhost",
    ],
)
def test_remote_https_rejects_local_and_non_global_aliases(endpoint: str) -> None:
    runner = load_runner()

    assert runner._is_remote_https(endpoint) is False


def test_remote_https_accepts_a_global_ip_literal() -> None:
    runner = load_runner()

    assert runner._is_remote_https("https://8.8.8.8") is True


def test_source_debug_rejects_service_root_outside_repository(tmp_path: Path) -> None:
    runner = load_runner()
    value = valid_config()
    value["service_root"] = str(tmp_path / "other-service")

    with pytest.raises(
        runner.RealEndpointValidationError,
        match="source_debug_service_root_invalid",
    ):
        runner.RealEndpointConfig.from_mapping(value, tmp_path)


def test_source_debug_rejects_symlinked_repository_service_root(tmp_path: Path) -> None:
    runner = load_runner()
    actual = tmp_path / "actual-service"
    actual.mkdir()
    (tmp_path / "python-service").symlink_to(actual, target_is_directory=True)

    with pytest.raises(
        runner.RealEndpointValidationError,
        match="source_debug_service_root_invalid",
    ):
        runner.RealEndpointConfig.from_mapping(valid_config(), tmp_path)


def valid_report() -> dict[str, object]:
    requests = [
        {
            "correlation_id": f"turn-{index:03d}",
            "last_valid_remote_sample_nanos": index * 1_000_000_000,
            "first_complete_speakable_sentence_nanos": index * 1_000_000_000
            + 500_000_000,
            "timing_origin": "swift_native",
            "stage_durations_ms": {
                "full_path": 500.0,
                "retrieval_started": 50.0,
                "retrieval_complete": 150.0,
                "first_complete_sentence": 500.0,
            },
            "provider_ids": {
                "asr": "whisper-cpp",
                "embedding": "e5-onnx",
                "vector_store": "qdrant-client-local",
                "llm": "deepseek",
            },
            "model_ids": {
                "asr": "whisper-large-v3-turbo-q5_0",
                "embedding": "intfloat/multilingual-e5-small",
                "llm": "deepseek-v4-flash",
            },
            "counts": {
                "citation_integrity_checks": 1,
                "query_embedding_calls": 1,
                "retrieval_generations": 1,
                "stale_ui_updates": 0,
                "external_source_count": int(index >= 10),
                "evidence_detail_count": int(index >= 10),
                "rendered_evidence_detail_count": int(index >= 10),
                "no_evidence_expectation_checks": 1,
                "no_evidence_expectation_mismatches": 0,
                "remote_final_correlation_checks": 1,
                "knowledge_index_readiness_attested": 1,
                "generation_final_events": 1,
                "initial_final_events": 1,
                "quality_refinement_events": 0,
                "complete_sentence_audits": 1,
                "initial_llm_attempts": 1,
                "initial_llm_successes": 1,
                "quality_llm_attempts": 0,
                "quality_llm_successes": 0,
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
        "providerID": "deepseek",
        "fake": False,
        "timingOrigin": "swift_native",
        "launchMode": "source_debug",
        "runtimeValidationStatus": "provisional_unvalidated",
        "releaseEligible": False,
        "turnCount": 100,
        "requests": requests,
    }


def install_trusted_debug_profile(root: Path) -> None:
    config = root / "config"
    config.mkdir(parents=True)
    for name in ("debug-runtime-profile.json", "debug-runtime-profile.schema.json"):
        (config / name).write_bytes((REPOSITORY / "config" / name).read_bytes())


def install_runtime_attestation_inputs(root: Path) -> tuple[object, str]:
    runner = load_runner()
    install_trusted_debug_profile(root)
    service_source = root / "python-service" / "src" / "copilot_service"
    service_source.mkdir(parents=True)
    (service_source / "bootstrap.py").write_text("VERSION = 1\n", encoding="utf-8")
    service_root = root / "python-service"
    (service_root / "pyproject.toml").write_text(
        "[project]\nname = 'meeting-copilot-test'\n",
        encoding="utf-8",
    )
    (service_root / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    python_runtime = root / "python-runtime"
    python_executable = python_runtime / "bin" / "python3.12"
    python_executable.parent.mkdir(parents=True)
    python_executable.write_bytes(b"pinned python executable")
    python_executable.chmod(0o755)
    python_stdlib = python_runtime / "lib" / "python3.12" / "os.py"
    python_stdlib.parent.mkdir(parents=True)
    python_stdlib.write_text("RUNTIME = 1\n", encoding="utf-8")
    venv = service_root / ".venv"
    venv_python = venv / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.symlink_to(python_executable)
    (venv / "pyvenv.cfg").write_text(
        f"home = {python_executable.parent}\n"
        f"executable = {python_executable}\n",
        encoding="utf-8",
    )
    installed_package = (
        venv
        / "lib"
        / "python3.12"
        / "site-packages"
        / "installed_dependency.py"
    )
    installed_package.parent.mkdir(parents=True)
    installed_package.write_text("DEPENDENCY = 1\n", encoding="utf-8")
    (installed_package.parent / "py.typed").write_bytes(b"")
    config = runner.RealEndpointConfig.from_mapping(valid_config(), root)
    assert config.native_driver is not None
    config.native_driver.write_bytes(b"pinned native driver")
    config.native_driver.chmod(0o755)
    expected = hashlib.sha256(config.native_driver.read_bytes()).hexdigest()
    return config, expected


def test_runtime_attestation_pins_driver_service_tree_profile_and_schema(
    tmp_path: Path,
) -> None:
    runner = load_runner()
    config, expected = install_runtime_attestation_inputs(tmp_path)

    driver_environment = runner.build_driver_environment(config)
    attestation = runner.capture_runtime_attestation(
        config,
        expected_driver_sha256=expected,
        driver_environment=driver_environment,
    )

    assert attestation == {
        "native_driver_sha256": expected,
        "service_source_tree_sha256": runner.hash_service_source_tree(
            tmp_path / "python-service" / "src"
        ),
        "service_pyproject_sha256": runner._sha256_file(
            tmp_path / "python-service" / "pyproject.toml"
        ),
        "service_uv_lock_sha256": runner._sha256_file(
            tmp_path / "python-service" / "uv.lock"
        ),
        "debug_runtime_profile_sha256": runner._sha256_file(
            tmp_path / "config" / "debug-runtime-profile.json"
        ),
        "debug_runtime_profile_schema_sha256": runner._sha256_file(
            tmp_path / "config" / "debug-runtime-profile.schema.json"
        ),
        "source_python_executable_sha256": runner._sha256_file(
            tmp_path / "python-runtime" / "bin" / "python3.12"
        ),
        "source_python_runtime_tree_sha256": runner.hash_runtime_tree(
            tmp_path / "python-runtime"
        ),
        "source_venv_tree_sha256": runner.hash_runtime_tree(
            tmp_path / "python-service" / ".venv"
        ),
        "source_driver_environment_sha256": runner.hash_execution_environment(
            driver_environment
        ),
    }


def test_source_driver_environment_does_not_inherit_path_or_python_injection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    config = runner.RealEndpointConfig.from_mapping(valid_config(), tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "attacker-bin"))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "attacker-python"))
    monkeypatch.setenv("PYTHONHOME", str(tmp_path / "attacker-home"))

    environment = runner.build_driver_environment(config)

    assert "PATH" not in environment
    assert "PYTHONPATH" not in environment
    assert "PYTHONHOME" not in environment
    assert environment["AI_MEETING_COPILOT_ENDPOINT_BASE_URL"] == (
        "https://api.deepseek.com"
    )


def test_runtime_attestation_changes_with_venv_pyc_and_base_runtime(
    tmp_path: Path,
) -> None:
    runner = load_runner()
    config, expected = install_runtime_attestation_inputs(tmp_path)
    environment = runner.build_driver_environment(config)
    before = runner.capture_runtime_attestation(
        config,
        expected_driver_sha256=expected,
        driver_environment=environment,
    )
    pyc = (
        tmp_path
        / "python-service"
        / ".venv"
        / "lib"
        / "python3.12"
        / "site-packages"
        / "dependency.pyc"
    )
    pyc.write_bytes(b"replacement bytecode")
    after_pyc = runner.capture_runtime_attestation(
        config,
        expected_driver_sha256=expected,
        driver_environment=environment,
    )
    (tmp_path / "python-runtime" / "lib" / "python3.12" / "os.py").write_text(
        "RUNTIME = 2\n",
        encoding="utf-8",
    )
    after_runtime = runner.capture_runtime_attestation(
        config,
        expected_driver_sha256=expected,
        driver_environment=environment,
    )

    assert after_pyc["source_venv_tree_sha256"] != before["source_venv_tree_sha256"]
    assert after_runtime["source_python_runtime_tree_sha256"] != (
        after_pyc["source_python_runtime_tree_sha256"]
    )


def test_service_source_tree_hash_includes_importable_bytecode(tmp_path: Path) -> None:
    runner = load_runner()
    source = tmp_path / "src"
    cache = source / "copilot_service" / "__pycache__"
    cache.mkdir(parents=True)
    (source / "copilot_service" / "service.py").write_text(
        "VERSION = 1\n",
        encoding="utf-8",
    )
    pyc = cache / "service.cpython-312.pyc"
    pyc.write_bytes(b"first bytecode")
    before = runner.hash_service_source_tree(source)

    pyc.write_bytes(b"replacement bytecode")

    assert runner.hash_service_source_tree(source) != before


def test_runtime_attestation_rejects_wrong_or_symlinked_driver(tmp_path: Path) -> None:
    runner = load_runner()
    config, expected = install_runtime_attestation_inputs(tmp_path)

    with pytest.raises(
        runner.RealEndpointValidationError,
        match="native_driver_sha256_mismatch",
    ):
        runner.capture_runtime_attestation(
            config,
            expected_driver_sha256="0" * 64,
        )

    assert config.native_driver is not None
    actual = tmp_path / "actual-driver"
    config.native_driver.replace(actual)
    config.native_driver.symlink_to(actual)
    with pytest.raises(
        runner.RealEndpointValidationError,
        match="native_driver_untrusted",
    ):
        runner.capture_runtime_attestation(
            config,
            expected_driver_sha256=expected,
        )


def test_runtime_attestation_changes_when_service_source_changes(tmp_path: Path) -> None:
    runner = load_runner()
    config, expected = install_runtime_attestation_inputs(tmp_path)
    before = runner.capture_runtime_attestation(
        config,
        expected_driver_sha256=expected,
    )
    (tmp_path / "python-service" / "src" / "copilot_service" / "bootstrap.py").write_text(
        "VERSION = 2\n",
        encoding="utf-8",
    )

    after = runner.capture_runtime_attestation(
        config,
        expected_driver_sha256=expected,
    )

    assert after["service_source_tree_sha256"] != before["service_source_tree_sha256"]


@pytest.mark.parametrize("name", ["pyproject.toml", "uv.lock"])
def test_runtime_attestation_rejects_symlinked_service_dependency_file(
    tmp_path: Path,
    name: str,
) -> None:
    runner = load_runner()
    config, expected = install_runtime_attestation_inputs(tmp_path)
    dependency = tmp_path / "python-service" / name
    actual = tmp_path / f"actual-{name}"
    dependency.replace(actual)
    dependency.symlink_to(actual)

    with pytest.raises(
        runner.RealEndpointValidationError,
        match="service_dependency_identity_untrusted",
    ):
        runner.capture_runtime_attestation(
            config,
            expected_driver_sha256=expected,
        )


@pytest.mark.parametrize("name", ["pyproject.toml", "uv.lock"])
def test_runtime_attestation_requires_regular_service_dependency_file(
    tmp_path: Path,
    name: str,
) -> None:
    runner = load_runner()
    config, expected = install_runtime_attestation_inputs(tmp_path)
    dependency = tmp_path / "python-service" / name
    dependency.unlink()
    dependency.mkdir()

    with pytest.raises(
        runner.RealEndpointValidationError,
        match="service_dependency_identity_untrusted",
    ):
        runner.capture_runtime_attestation(
            config,
            expected_driver_sha256=expected,
        )


def test_service_source_tree_hash_has_unambiguous_file_boundaries(tmp_path: Path) -> None:
    runner = load_runner()
    one_file = tmp_path / "one-file"
    two_files = tmp_path / "two-files"
    one_file.mkdir()
    two_files.mkdir()
    second_path = b"b.py"
    second_content = b"print('trusted')\n"
    (one_file / "a.py").write_bytes(
        len(second_path).to_bytes(4, "big") + second_path + second_content
    )
    (two_files / "a.py").write_bytes(b"")
    (two_files / "b.py").write_bytes(second_content)

    assert runner.hash_service_source_tree(
        one_file
    ) != runner.hash_service_source_tree(two_files)


def test_expected_driver_sha256_is_a_required_strict_cli_argument() -> None:
    runner = load_runner()
    with pytest.raises(SystemExit):
        runner._parser().parse_args(["--config", "config.yaml"])
    with pytest.raises(SystemExit):
        runner._parser().parse_args(
            [
                "--config",
                "config.yaml",
                "--expected-driver-sha256",
                "ABC",
            ]
        )

    arguments = runner._parser().parse_args(
        [
            "--config",
            "config.yaml",
            "--expected-driver-sha256",
            "a" * 64,
        ]
    )
    assert arguments.expected_driver_sha256 == "a" * 64


def test_driver_command_uses_references_and_never_accepts_a_secret(tmp_path: Path) -> None:
    runner = load_runner()
    config = runner.RealEndpointConfig.from_mapping(valid_config(), tmp_path)

    command = runner.build_driver_command(
        config,
        turns=100,
        report=tmp_path / "native.json",
        run_nonce="a" * 64,
    )

    assert command == [
        str(tmp_path / "native-driver"),
        "--runtime-mode",
        "source-debug",
        "--credential-source",
        "local_file",
        "--service-root",
        str(tmp_path / "python-service"),
        "--scenario",
        "real-endpoint",
        "--repetitions",
        "1",
        "--fixture-manifest",
        str(tmp_path / "authorized-ids-only.json"),
        "--provider-id",
        "deepseek",
        "--keychain-service",
        "AI Meeting Copilot Tests",
        "--turns",
        "100",
        "--run-nonce",
        "a" * 64,
        "--report",
        str(tmp_path / "native.json"),
        "--failure-report",
        str(tmp_path / "native.failure.json"),
    ]
    assert all("secret" not in argument.casefold() for argument in command)
    assert command[command.index("--credential-source") + 1] == "local_file"
    assert "sk-" not in " ".join(command)


def test_real_report_must_echo_the_runner_nonce_exactly() -> None:
    runner = load_runner()
    report = valid_report()
    report["runNonce"] = "a" * 64

    normalized = runner.validate_driver_report(
        report,
        provider_id="deepseek",
        turns=100,
        expected_launch_mode="source_debug",
        expected_run_nonce="a" * 64,
    )

    assert normalized["run_nonce"] == "a" * 64
    with pytest.raises(
        runner.RealEndpointValidationError,
        match="integration_report_run_nonce_invalid",
    ):
        runner.validate_driver_report(
            report,
            provider_id="deepseek",
            turns=100,
            expected_launch_mode="source_debug",
            expected_run_nonce="b" * 64,
        )


def test_real_report_preserves_strict_content_free_retrieval_diagnostic() -> None:
    runner = load_runner()
    report = valid_report()
    requests = report["requests"]
    assert isinstance(requests, list)
    requests[0].update(
        {
            "retrieval_query_sha256": "a" * 64,
            "retrieval_snapshot_sha256": "b" * 64,
            "retrieval_dense_top_score": 0.78,
            "retrieval_sparse_top_score": 0.8,
            "retrieval_gate_passed": False,
        }
    )

    normalized = runner.validate_driver_report(
        report,
        provider_id="deepseek",
        turns=100,
        expected_launch_mode="source_debug",
    )

    assert normalized["requests"][0]["retrieval_query_sha256"] == "a" * 64
    assert normalized["requests"][0]["retrieval_snapshot_sha256"] == "b" * 64
    assert normalized["requests"][0]["retrieval_dense_top_score"] == pytest.approx(
        0.78
    )
    assert normalized["requests"][0]["retrieval_sparse_top_score"] == pytest.approx(
        0.8
    )
    assert normalized["requests"][0]["retrieval_gate_passed"] is False


def test_real_report_preserves_protocol_observability_without_changing_gate() -> None:
    runner = load_runner()
    report = valid_report()
    report["protocolAnomalyCounts"] = {
        "duplicate_suggestion_final": 0,
        "late_suggestion_final": 2,
        "orphan_suggestion_final": 1,
        "incomplete_suggestion_final": 1,
    }
    requests = report["requests"]
    assert isinstance(requests, list)
    requests[0]["counts"].update(
        {
            "remote_transcript_final_count": 2,
            "other_request_retrieval_started_count": 1,
            "other_request_retrieval_complete_count": 1,
            "other_request_suggestion_delta_count": 1,
            "other_request_suggestion_final_count": 0,
        }
    )

    normalized = runner.validate_driver_report(
        report,
        provider_id="deepseek",
        turns=100,
        expected_launch_mode="source_debug",
    )
    gate = runner.evaluate_gate(
        normalized,
        runner.HardGates.from_mapping(valid_config()["hard_gates"]),
        valid_config()["distribution"],
    )

    assert normalized["protocol_anomaly_counts"]["late_suggestion_final"] == 2
    assert normalized["requests"][0]["counts"]["remote_transcript_final_count"] == 2
    assert (
        normalized["requests"][0]["counts"]["other_request_suggestion_delta_count"]
        == 1
    )
    assert gate["status"] == "passed_provisional_real_endpoint"


@pytest.mark.parametrize(
    ("field", "weaker_value"),
    [
        ("complete_suggestion_success_min_percent", 94.999),
        ("full_path_p50_max_ms", 1000.001),
        ("full_path_p95_max_ms", 2000.001),
        ("fabricated_citations_max", 1),
        ("scanner_findings_max", 1),
    ],
)
def test_hard_gates_reject_any_configuration_weaker_than_fixed_baseline(
    field: str,
    weaker_value: float | int,
) -> None:
    runner = load_runner()
    gates = dict(valid_config()["hard_gates"])
    gates[field] = weaker_value

    with pytest.raises(runner.RealEndpointValidationError, match="hard_gates_weakened"):
        runner.HardGates.from_mapping(gates)


def test_hard_gates_allow_stricter_configuration() -> None:
    runner = load_runner()
    gates = dict(valid_config()["hard_gates"])
    gates.update(
        complete_suggestion_success_min_percent=99.0,
        full_path_p50_max_ms=900.0,
        full_path_p95_max_ms=1900.0,
    )

    parsed = runner.HardGates.from_mapping(gates)

    assert parsed.complete_suggestion_success_min_percent == 99.0
    assert parsed.full_path_p50_max_ms == 900.0
    assert parsed.full_path_p95_max_ms == 1900.0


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
            provider_id="deepseek",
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
    value = {
        **valid_config(),
        "runtime_mode": runtime_mode,
        "credential_source": (
            "local_file" if runtime_mode == "source_debug" else "keychain"
        ),
        "service_root": service_root,
    }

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
    value = {
        **valid_config(),
        "runtime_mode": "bundled_release",
        "credential_source": "keychain",
        "service_root": None,
    }
    config = runner.RealEndpointConfig.from_mapping(value, tmp_path)
    monkeypatch.setattr(
        runner,
        "_keychain_item_exists",
        lambda provider_id, service: pytest.fail("Keychain must not be inspected"),
    )

    assert config.blocking_reasons(100) == ["bundled_release_harness_unavailable"]


def test_source_debug_local_file_preflight_uses_fixed_path_without_keychain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    config = runner.RealEndpointConfig.from_mapping(valid_config(), tmp_path)
    assert config.fixture_manifest is not None
    config.fixture_manifest.write_bytes(b"fixture")
    monkeypatch.setattr(runner, "_validate_authorized_fixture", lambda *args, **kwargs: True)
    observed: list[Path] = []

    def available(path: Path) -> bool:
        observed.append(path)
        return True

    monkeypatch.setattr(runner, "_local_credential_file_available", available)
    monkeypatch.setattr(
        runner,
        "_keychain_item_exists",
        lambda *args: pytest.fail("local_file must not inspect Keychain"),
    )

    assert config.blocking_reasons(100) == []
    assert observed == [
        Path.home()
        / "Library/Application Support/AI-Meeting-Copilot/Credentials/deepseek.key"
    ]


def test_local_file_preflight_checks_metadata_without_opening_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    target = (
        tmp_path
        / "AI-Meeting-Copilot"
        / "Credentials"
        / "deepseek.key"
    )
    target.parent.mkdir(parents=True)
    target.parent.parent.chmod(0o700)
    target.parent.chmod(0o700)
    target.write_bytes(b"sk-do-not-read")
    target.chmod(0o600)
    monkeypatch.setattr(
        runner.os,
        "open",
        lambda *args, **kwargs: pytest.fail("preflight must not open credential content"),
    )

    assert runner._local_credential_file_available(target) is True


@pytest.mark.parametrize("component", ["container", "credentials"])
def test_local_file_preflight_rejects_symlinked_directory_component(
    tmp_path: Path,
    component: str,
) -> None:
    runner = load_runner()
    actual_container = tmp_path / "actual-container"
    actual_credentials = actual_container / "Credentials"
    actual_credentials.mkdir(parents=True)
    actual_container.chmod(0o700)
    actual_credentials.chmod(0o700)
    target = tmp_path / "AI-Meeting-Copilot" / "Credentials" / "deepseek.key"
    if component == "container":
        target.parent.parent.symlink_to(actual_container, target_is_directory=True)
        credential = actual_credentials / "deepseek.key"
    else:
        target.parent.parent.mkdir()
        target.parent.parent.chmod(0o700)
        target.parent.symlink_to(actual_credentials, target_is_directory=True)
        credential = actual_credentials / "deepseek.key"
    credential.write_bytes(b"sk-seeded")
    credential.chmod(0o600)

    assert runner._local_credential_file_available(target) is False


@pytest.mark.parametrize(
    "unsafe_kind",
    ["container_mode", "credentials_mode", "file_mode", "file_symlink", "hardlink", "size"],
)
def test_local_file_preflight_rejects_unsafe_metadata(
    tmp_path: Path,
    unsafe_kind: str,
) -> None:
    runner = load_runner()
    target = tmp_path / "AI-Meeting-Copilot" / "Credentials" / "deepseek.key"
    target.parent.mkdir(parents=True)
    target.parent.parent.chmod(0o700)
    target.parent.chmod(0o700)
    target.write_bytes(b"sk-seeded")
    target.chmod(0o600)
    if unsafe_kind == "container_mode":
        target.parent.parent.chmod(0o755)
    elif unsafe_kind == "credentials_mode":
        target.parent.chmod(0o755)
    elif unsafe_kind == "file_mode":
        target.chmod(0o644)
    elif unsafe_kind == "file_symlink":
        actual = tmp_path / "actual-secret"
        target.replace(actual)
        target.symlink_to(actual)
    elif unsafe_kind == "hardlink":
        os.link(target, tmp_path / "credential-hardlink")
    else:
        target.write_bytes(b"")

    assert runner._local_credential_file_available(target) is False


def test_local_file_preflight_rejects_non_effective_user_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    target = tmp_path / "AI-Meeting-Copilot" / "Credentials" / "deepseek.key"
    target.parent.mkdir(parents=True)
    target.parent.parent.chmod(0o700)
    target.parent.chmod(0o700)
    target.write_bytes(b"sk-seeded")
    target.chmod(0o600)
    effective_user = os.geteuid()
    monkeypatch.setattr(runner.os, "geteuid", lambda: effective_user + 1)

    assert runner._local_credential_file_available(target) is False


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
            provider_id="deepseek",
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
            provider_id="deepseek",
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
                provider_id="deepseek",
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
            provider_id="deepseek",
            turns=100,
            expected_launch_mode="source_debug",
        )


@pytest.mark.parametrize(
    ("map_name", "incomplete"),
    [
        ("provider_ids", {"llm": "deepseek"}),
        ("model_ids", {"llm": "selected-llm-model"}),
    ],
)
def test_real_report_requires_complete_per_request_runtime_identity(
    map_name: str,
    incomplete: dict[str, str],
) -> None:
    runner = load_runner()
    report = valid_report()
    requests = report["requests"]
    assert isinstance(requests, list)
    requests[0][map_name] = incomplete

    with pytest.raises(
        runner.RealEndpointValidationError,
        match="integration_request_runtime_identity_invalid",
    ):
        runner.validate_driver_report(
            report,
            provider_id="deepseek",
            turns=100,
            expected_launch_mode="source_debug",
        )


def test_real_report_rejects_runtime_identity_drift_between_requests() -> None:
    runner = load_runner()
    report = valid_report()
    requests = report["requests"]
    assert isinstance(requests, list)
    requests[1]["provider_ids"] = {
        **requests[1]["provider_ids"],
        "asr": "unexpected-asr",
    }

    with pytest.raises(
        runner.RealEndpointValidationError,
        match="integration_report_runtime_identity_drift",
    ):
        runner.validate_driver_report(
            report,
            provider_id="deepseek",
            turns=100,
            expected_launch_mode="source_debug",
        )


@pytest.mark.parametrize(
    ("map_name", "stage"),
    [
        ("provider_ids", "asr"),
        ("provider_ids", "embedding"),
        ("provider_ids", "vector_store"),
        ("provider_ids", "llm"),
        ("model_ids", "asr"),
        ("model_ids", "embedding"),
        ("model_ids", "llm"),
    ],
)
def test_main_rejects_stable_but_wrong_runtime_identity_against_trusted_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    map_name: str,
    stage: str,
) -> None:
    runner = load_runner()
    install_trusted_debug_profile(tmp_path)
    config = runner.RealEndpointConfig.from_mapping(valid_config(), tmp_path)
    assert config.native_driver is not None
    assert config.fixture_manifest is not None
    config.native_driver.write_bytes(b"driver")
    config.fixture_manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config, "blocking_reasons", lambda turns: [])
    monkeypatch.setattr(runner, "_load_config", lambda path: config)
    monkeypatch.setattr(runner, "_sha256_file", lambda path: "a" * 64)
    monkeypatch.setattr(runner, "run_sensitive_scanner", lambda *args: 0)
    stub_runtime_attestation(runner, monkeypatch)
    report = valid_report()
    report["fixtureManifestSHA256"] = "a" * 64
    requests = report["requests"]
    assert isinstance(requests, list)
    for request in requests:
        identity = request[map_name]
        assert isinstance(identity, dict)
        identity[stage] = f"wrong-{stage}"

    def completed_driver(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        report_path = Path(command[command.index("--report") + 1])
        report_path.write_text(
            json.dumps(bind_report_to_command(report, command)),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(runner.subprocess, "run", completed_driver)
    output = tmp_path / "output"

    result = runner.main(main_arguments(tmp_path / "config.yaml", output))

    assert result == 2
    assert not (output / "native.json").exists()
    assert not (output / "attested-native.json").exists()
    gate = json.loads((output / "gate.json").read_text(encoding="utf-8"))
    assert gate["reasons"] == ["real_endpoint_validation_failed"]


def test_main_rejects_tampered_trusted_profile_before_launching_driver(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    install_trusted_debug_profile(tmp_path)
    profile_path = tmp_path / "config" / "debug-runtime-profile.json"
    profile = json.loads(profile_path.read_text(encoding="utf-8"))
    profile["profile"]["asr"]["provider"] = "wrong-asr"
    profile_path.write_text(json.dumps(profile), encoding="utf-8")
    config = runner.RealEndpointConfig.from_mapping(valid_config(), tmp_path)
    assert config.native_driver is not None
    assert config.fixture_manifest is not None
    config.native_driver.write_bytes(b"driver")
    config.fixture_manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config, "blocking_reasons", lambda turns: [])
    monkeypatch.setattr(runner, "_load_config", lambda path: config)
    stub_runtime_attestation(runner, monkeypatch)
    monkeypatch.setattr(
        runner.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail(
            "untrusted runtime identity must fail before driver launch"
        ),
    )
    output = tmp_path / "output"

    result = runner.main(main_arguments(tmp_path / "config.yaml", output))

    assert result == 2
    assert json.loads((output / "gate.json").read_text(encoding="utf-8"))[
        "reasons"
    ] == ["real_endpoint_validation_failed"]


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
            provider_id="deepseek",
            turns=100,
            expected_launch_mode="source_debug",
        )


def test_real_report_hashes_correlation_ids_before_normalized_persistence() -> None:
    runner = load_runner()
    report = valid_report()
    sensitive_identifier = "Customer said launch tomorrow and shared Jackson18"
    report["requests"][0]["correlation_id"] = sensitive_identifier

    normalized = runner.validate_driver_report(
        report,
        provider_id="deepseek",
        turns=100,
        expected_launch_mode="source_debug",
    )

    expected = hashlib.sha256(sensitive_identifier.encode("utf-8")).hexdigest()
    assert normalized["requests"][0]["correlation_id"] == expected
    assert sensitive_identifier not in json.dumps(normalized)


@pytest.mark.parametrize(
    ("map_name", "unknown_key", "value"),
    [
        ("stage_durations_ms", "Customer said launch tomorrow", 1.0),
        ("counts", "Customer_said_Jackson18_count", 1),
    ],
)
def test_real_report_rejects_unknown_dynamic_metadata_keys(
    map_name: str,
    unknown_key: str,
    value: int | float,
) -> None:
    runner = load_runner()
    report = valid_report()
    report["requests"][0][map_name][unknown_key] = value

    with pytest.raises(
        runner.RealEndpointValidationError,
        match=f"integration_request_{map_name}_invalid",
    ):
        runner.validate_driver_report(
            report,
            provider_id="deepseek",
            turns=100,
            expected_launch_mode="source_debug",
        )


def test_gate_uses_only_swift_native_total_and_passes_at_thresholds() -> None:
    runner = load_runner()
    report = runner.validate_driver_report(
        valid_report(),
        provider_id="deepseek",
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
    assert gate["evidence_scope"] == "diagnostic_real_call_only"
    assert runner.release_promotion_eligible(gate) is False
    assert gate["fake"] is False
    assert gate["timing_origin"] == "swift_native"
    assert gate["complete_suggestion_success_percent"] == 100.0
    assert gate["full_path_p50_ms"] == 500.0
    assert gate["full_path_p95_ms"] == 500.0
    assert gate["observed_distribution"] == valid_config()["distribution"]
    assert gate["initial_llm_attempt_request_percent"] == 100.0
    assert gate["initial_llm_success_request_percent"] == 100.0


@pytest.mark.parametrize(
    ("count_name", "value", "reason"),
    [
        ("initial_final_events", 0, "initial_final_event_count_invalid"),
        ("generation_final_events", 0, "generation_final_event_missing"),
        ("complete_sentence_audits", 0, "complete_sentence_audit_missing"),
    ],
)
def test_complete_request_requires_content_free_final_attestations(
    count_name: str,
    value: int,
    reason: str,
) -> None:
    runner = load_runner()
    report = runner.validate_driver_report(
        valid_report(),
        provider_id="deepseek",
        turns=100,
        expected_launch_mode="source_debug",
    )
    report["requests"][0]["counts"][count_name] = value

    gate = runner.evaluate_gate(
        report,
        runner.HardGates.from_mapping(valid_config()["hard_gates"]),
        valid_config()["distribution"],
    )

    assert reason in gate["reasons"]
    assert gate["status"] == "failed_real_endpoint"


@pytest.mark.parametrize(
    "count_name",
    [
        "initial_final_events",
        "quality_refinement_events",
        "complete_sentence_audits",
        "initial_llm_attempts",
        "initial_llm_successes",
        "quality_llm_attempts",
        "quality_llm_successes",
    ],
)
def test_real_report_requires_every_final_and_llm_attestation_count(
    count_name: str,
) -> None:
    runner = load_runner()
    report = valid_report()
    del report["requests"][0]["counts"][count_name]

    with pytest.raises(
        runner.RealEndpointValidationError,
        match="integration_request_required_counts_missing",
    ):
        runner.validate_driver_report(
            report,
            provider_id="deepseek",
            turns=100,
            expected_launch_mode="source_debug",
        )


def test_quality_refinement_count_must_match_additional_final_events() -> None:
    runner = load_runner()
    report = valid_report()
    report["requests"][0]["counts"]["generation_final_events"] = 2
    report["requests"][0]["counts"]["quality_refinement_events"] = 0
    normalized = runner.validate_driver_report(
        report,
        provider_id="deepseek",
        turns=100,
        expected_launch_mode="source_debug",
    )

    gate = runner.evaluate_gate(
        normalized,
        runner.HardGates.from_mapping(valid_config()["hard_gates"]),
        valid_config()["distribution"],
    )

    assert "quality_refinement_count_invalid" in gate["reasons"]


def test_initial_llm_attempt_must_cover_every_request() -> None:
    runner = load_runner()
    report = valid_report()
    report["requests"][0]["counts"]["initial_llm_attempts"] = 0
    normalized = runner.validate_driver_report(
        report,
        provider_id="deepseek",
        turns=100,
        expected_launch_mode="source_debug",
    )

    gate = runner.evaluate_gate(
        normalized,
        runner.HardGates.from_mapping(valid_config()["hard_gates"]),
        valid_config()["distribution"],
    )

    assert gate["initial_llm_attempt_request_percent"] == 99.0
    assert "initial_llm_attempt_coverage_below_gate" in gate["reasons"]


def test_initial_llm_success_must_cover_at_least_ninety_five_percent() -> None:
    runner = load_runner()
    report = valid_report()
    for request in report["requests"][:6]:
        request["counts"]["initial_llm_successes"] = 0
    normalized = runner.validate_driver_report(
        report,
        provider_id="deepseek",
        turns=100,
        expected_launch_mode="source_debug",
    )

    gate = runner.evaluate_gate(
        normalized,
        runner.HardGates.from_mapping(valid_config()["hard_gates"]),
        valid_config()["distribution"],
    )

    assert gate["initial_llm_success_request_percent"] == 94.0
    assert "initial_llm_success_below_gate" in gate["reasons"]


@pytest.mark.parametrize(
    ("attempts", "successes"),
    [(2, 1), (0, 1), (1, 2)],
)
def test_quality_llm_pass_counts_are_binary_and_consistent(
    attempts: int,
    successes: int,
) -> None:
    runner = load_runner()
    report = valid_report()
    report["requests"][0]["counts"]["quality_llm_attempts"] = attempts
    report["requests"][0]["counts"]["quality_llm_successes"] = successes
    normalized = runner.validate_driver_report(
        report,
        provider_id="deepseek",
        turns=100,
        expected_launch_mode="source_debug",
    )

    gate = runner.evaluate_gate(
        normalized,
        runner.HardGates.from_mapping(valid_config()["hard_gates"]),
        valid_config()["distribution"],
    )

    assert "llm_generation_pass_counts_invalid" in gate["reasons"]


def test_successful_scanner_attestation_clears_scanner_only_degradation() -> None:
    runner = load_runner()
    report = runner.validate_driver_report(
        valid_report(),
        provider_id="deepseek",
        turns=100,
        expected_launch_mode="source_debug",
    )
    for request in report["requests"]:
        request["scanner_finding_count"] = 1
        request["counts"]["scanner_verification_missing"] = 1

    bound = runner.bind_scanner_attestation(report, scanner_exit_code=0)

    assert all(request["degraded"] is False for request in bound["requests"])
    assert all(request["scanner_finding_count"] == 0 for request in bound["requests"])
    assert all(
        request["counts"]["scanner_verification_missing"] == 0
        and request["counts"]["scanner_attested"] == 1
        for request in bound["requests"]
    )
    assert all(request["degraded"] is False for request in report["requests"])


def test_scanner_attestation_never_rewrites_an_existing_degradation() -> None:
    runner = load_runner()
    report = runner.validate_driver_report(
        valid_report(),
        provider_id="deepseek",
        turns=100,
        expected_launch_mode="source_debug",
    )
    request = report["requests"][0]
    request["degraded"] = True
    request["scanner_finding_count"] = 1
    request["counts"]["scanner_verification_missing"] = 1

    bound = runner.bind_scanner_attestation(report, scanner_exit_code=0)

    assert bound["requests"][0]["degraded"] is True
    assert bound["requests"][0]["scanner_finding_count"] == 0
    assert bound["requests"][0]["counts"]["scanner_verification_missing"] == 0


@pytest.mark.parametrize(
    ("request_mutation", "count_mutation"),
    [
        ({"status": "failed"}, {}),
        ({}, {"final_degraded": 1}),
        ({}, {"degraded_events": 1}),
        ({}, {"final_no_evidence_expectation_mismatches": 1}),
        ({"fabricated_citation_count": 1}, {"final_fabricated_citation_findings": 1}),
    ],
    ids=["failed", "provider-degraded", "degraded-event", "correctness", "fabricated"],
)
def test_successful_scanner_attestation_preserves_independent_degradation(
    request_mutation: dict[str, object],
    count_mutation: dict[str, int],
) -> None:
    runner = load_runner()
    report = runner.validate_driver_report(
        valid_report(),
        provider_id="deepseek",
        turns=100,
        expected_launch_mode="source_debug",
    )
    request = report["requests"][0]
    request.update(request_mutation)
    request["degraded"] = True
    request["scanner_finding_count"] = 1
    request["counts"].update(count_mutation)
    request["counts"]["scanner_verification_missing"] = 1

    bound = runner.bind_scanner_attestation(report, scanner_exit_code=0)

    assert bound["requests"][0]["degraded"] is True
    assert bound["requests"][0]["scanner_finding_count"] == 0
    assert bound["requests"][0]["counts"]["scanner_attested"] == 1


def test_failed_scanner_attestation_preserves_pending_report() -> None:
    runner = load_runner()
    report = runner.validate_driver_report(
        valid_report(),
        provider_id="deepseek",
        turns=100,
        expected_launch_mode="source_debug",
    )
    for request in report["requests"]:
        request["degraded"] = True
        request["scanner_finding_count"] = 1
        request["counts"]["scanner_verification_missing"] = 1
    original = copy.deepcopy(report)

    bound = runner.bind_scanner_attestation(report, scanner_exit_code=1)

    assert bound == original
    gate = runner.evaluate_gate(
        bound,
        runner.HardGates.from_mapping(valid_config()["hard_gates"]),
        valid_config()["distribution"],
    )
    assert gate["status"] == "failed_real_endpoint"
    assert "scanner_findings_above_gate" in gate["reasons"]


@pytest.mark.parametrize(
    ("scanner_finding_count", "scanner_verification_missing"),
    [(1, 0), (0, 1)],
    ids=["unpaired-finding", "unpaired-missing"],
)
def test_successful_scanner_attestation_rejects_unpaired_scanner_state(
    scanner_finding_count: int,
    scanner_verification_missing: int,
) -> None:
    runner = load_runner()
    report = runner.validate_driver_report(
        valid_report(),
        provider_id="deepseek",
        turns=100,
        expected_launch_mode="source_debug",
    )
    request = report["requests"][0]
    request["degraded"] = scanner_verification_missing > 0
    request["scanner_finding_count"] = scanner_finding_count
    request["counts"]["scanner_verification_missing"] = (
        scanner_verification_missing
    )

    bound = runner.bind_scanner_attestation(report, scanner_exit_code=0)
    gate = runner.evaluate_gate(
        bound,
        runner.HardGates.from_mapping(valid_config()["hard_gates"]),
        valid_config()["distribution"],
    )

    assert bound["requests"][0]["scanner_finding_count"] == scanner_finding_count
    assert (
        bound["requests"][0]["counts"]["scanner_verification_missing"]
        == scanner_verification_missing
    )
    assert gate["status"] == "failed_real_endpoint"


def test_successful_scanner_attestation_preserves_unknown_positive_degradation() -> None:
    runner = load_runner()
    report = runner.validate_driver_report(
        valid_report(),
        provider_id="deepseek",
        turns=100,
        expected_launch_mode="source_debug",
    )
    request = report["requests"][0]
    request["degraded"] = True
    request["scanner_finding_count"] = 1
    request["counts"]["scanner_verification_missing"] = 1
    request["counts"]["retrieval_unavailable_events"] = 1

    bound = runner.bind_scanner_attestation(report, scanner_exit_code=0)

    assert bound["requests"][0]["degraded"] is True


def test_gate_rejects_degraded_boolean_that_contradicts_observable_counts() -> None:
    runner = load_runner()
    report = runner.validate_driver_report(
        valid_report(),
        provider_id="deepseek",
        turns=100,
        expected_launch_mode="source_debug",
    )
    report["requests"][0]["counts"]["degraded_events"] = 1

    gate = runner.evaluate_gate(
        report,
        runner.HardGates.from_mapping(valid_config()["hard_gates"]),
        valid_config()["distribution"],
    )

    assert gate["status"] == "failed_real_endpoint"
    assert "request_degradation_state_inconsistent" in gate["reasons"]


def test_gate_counts_only_complete_non_degraded_requests_as_successful() -> None:
    runner = load_runner()
    report = runner.validate_driver_report(
        valid_report(),
        provider_id="deepseek",
        turns=100,
        expected_launch_mode="source_debug",
    )
    for request in report["requests"]:
        request["degraded"] = True

    gate = runner.evaluate_gate(
        report,
        runner.HardGates.from_mapping(valid_config()["hard_gates"]),
        valid_config()["distribution"],
    )

    assert gate["complete_suggestion_success_percent"] == 0.0
    assert gate["status"] == "failed_real_endpoint"
    assert "complete_suggestion_success_below_gate" in gate["reasons"]


def test_gate_rejects_no_evidence_false_positive_even_with_99_percent_success() -> None:
    runner = load_runner()
    raw_report = valid_report()
    raw_report["fixtureManifestSHA256"] = "a" * 64
    report = runner.validate_driver_report(
        raw_report,
        provider_id="deepseek",
        turns=100,
        expected_launch_mode="source_debug",
    )
    request = report["requests"][0]
    request["status"] = "failed"
    request["degraded"] = True
    request["counts"]["external_source_count"] = 1
    request["counts"]["evidence_detail_count"] = 1
    request["counts"]["rendered_evidence_detail_count"] = 1

    gate = runner.evaluate_gate(
        report,
        runner.HardGates.from_mapping(valid_config()["hard_gates"]),
        valid_config()["distribution"],
    )

    assert gate["complete_suggestion_success_percent"] == 99.0
    assert gate["no_evidence_false_positive_count"] == 1
    assert gate["evidence_miss_count"] == 0
    assert gate["reasons"] == ["no_evidence_false_positive_detected"]
    assert gate["status"] == "failed_real_endpoint"


def test_gate_counts_evidence_miss_only_through_request_success_threshold() -> None:
    runner = load_runner()
    raw_report = valid_report()
    raw_report["fixtureManifestSHA256"] = "a" * 64
    report = runner.validate_driver_report(
        raw_report,
        provider_id="deepseek",
        turns=100,
        expected_launch_mode="source_debug",
    )
    request = report["requests"][10]
    request["status"] = "failed"
    request["degraded"] = True
    request["counts"]["external_source_count"] = 0
    request["counts"]["evidence_detail_count"] = 0
    request["counts"]["rendered_evidence_detail_count"] = 0

    gate = runner.evaluate_gate(
        report,
        runner.HardGates.from_mapping(valid_config()["hard_gates"]),
        valid_config()["distribution"],
    )

    assert gate["complete_suggestion_success_percent"] == 99.0
    assert gate["complete_non_degraded_within_2000ms_percent"] == 99.0
    assert gate["no_evidence_false_positive_count"] == 0
    assert gate["evidence_miss_count"] == 1
    assert gate["reasons"] == []
    assert gate["status"] == "passed_provisional_real_endpoint"


def test_gate_requires_95_percent_of_same_requests_complete_clean_and_within_2s() -> None:
    runner = load_runner()
    report = runner.validate_driver_report(
        valid_report(),
        provider_id="deepseek",
        turns=100,
        expected_launch_mode="source_debug",
    )
    for request in report["requests"][:6]:
        request["status"] = "failed"
        request["degraded"] = True
        request["first_complete_speakable_sentence_nanos"] = request[
            "last_valid_remote_sample_nanos"
        ]

    gate = runner.evaluate_gate(
        report,
        runner.HardGates.from_mapping(valid_config()["hard_gates"]),
        valid_config()["distribution"],
    )

    assert gate["full_path_p95_ms"] == 500.0
    assert gate["complete_non_degraded_within_2000ms_percent"] == 94.0
    assert "complete_non_degraded_within_2000ms_below_gate" in gate["reasons"]
    assert gate["status"] == "failed_real_endpoint"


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
        provider_id="deepseek",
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
        provider_id="deepseek",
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
        provider_id="deepseek",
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


def test_main_fails_closed_before_config_or_driver_when_output_already_exists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    output = tmp_path / "existing-output"
    output.mkdir()
    sentinel = output / "native.json"
    sentinel.write_text("old-native-must-not-be-consumed", encoding="utf-8")
    monkeypatch.setattr(
        runner,
        "_load_config",
        lambda path: pytest.fail("existing output must fail before config loading"),
    )
    monkeypatch.setattr(
        runner.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("existing output must not launch driver"),
    )

    result = runner.main(main_arguments(tmp_path / "config.yaml", output))

    assert result == 2
    assert sentinel.read_text(encoding="utf-8") == "old-native-must-not-be-consumed"
    assert set(output.iterdir()) == {sentinel}


def test_main_scans_temporary_raw_report_then_publishes_only_normalized_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    install_trusted_debug_profile(tmp_path)
    config = runner.RealEndpointConfig.from_mapping(valid_config(), tmp_path)
    assert config.native_driver is not None
    assert config.fixture_manifest is not None
    config.native_driver.write_bytes(b"driver")
    config.fixture_manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config, "blocking_reasons", lambda turns: [])
    monkeypatch.setattr(runner, "_load_config", lambda path: config)
    monkeypatch.setattr(runner, "_sha256_file", lambda path: "a" * 64)
    stub_runtime_attestation(runner, monkeypatch)
    raw_paths: list[Path] = []
    scanned_roots: list[Path] = []
    report = valid_report()
    report["fixtureManifestSHA256"] = "a" * 64

    def completed_driver(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        report_path = Path(command[command.index("--report") + 1])
        failure_path = Path(command[command.index("--failure-report") + 1])
        raw_paths.extend([report_path, failure_path])
        assert report_path.parent == failure_path.parent
        report_path.write_text(
            json.dumps(bind_report_to_command(report, command)),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0)

    def scanner(*args: object) -> int:
        assert len(args) == 2
        repository_root, artifact_root = args
        assert repository_root == tmp_path
        assert isinstance(artifact_root, Path)
        scanned_roots.append(artifact_root)
        if len(scanned_roots) == 1:
            assert artifact_root == raw_paths[0].parent
            assert raw_paths[0].is_file()
        else:
            assert artifact_root.parent == output
            assert (artifact_root / "native.json").is_file()
            assert (artifact_root / "attested-native.json").is_file()
            assert (artifact_root / "gate.json").is_file()
            assert not (output / "gate.json").exists()
        return 0

    monkeypatch.setattr(runner.subprocess, "run", completed_driver)
    monkeypatch.setattr(runner, "run_sensitive_scanner", scanner)
    clock = iter((10.0, 10.125))
    monkeypatch.setattr(runner.time, "monotonic", lambda: next(clock))
    output = tmp_path / "outside-repository-output"

    result = runner.main(main_arguments(tmp_path / "config.yaml", output))

    assert result == 0
    assert raw_paths and all(not path.exists() for path in raw_paths)
    assert len(scanned_roots) == 2
    native = json.loads((output / "native.json").read_text(encoding="utf-8"))
    attested = json.loads(
        (output / "attested-native.json").read_text(encoding="utf-8")
    )
    assert "timingOrigin" not in native
    assert native["timing_origin"] == "swift_native"
    assert native["requests"][0]["provider_ids"] == EXPECTED_PROVIDER_IDS
    assert native["requests"][0]["model_ids"] == EXPECTED_MODEL_IDS
    assert attested["requests"][0]["counts"]["scanner_attested"] == 1
    gate = json.loads((output / "gate.json").read_text(encoding="utf-8"))
    assert gate["artifact_scanner_exit_code"] == 0
    assert gate["runtime_attestation"] == RUNTIME_ATTESTATION
    assert gate["runner_wall_elapsed_ms"] == 125.0


def test_main_scanner_failure_never_publishes_raw_or_attested_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    install_trusted_debug_profile(tmp_path)
    config = runner.RealEndpointConfig.from_mapping(valid_config(), tmp_path)
    assert config.native_driver is not None
    assert config.fixture_manifest is not None
    config.native_driver.write_bytes(b"driver")
    config.fixture_manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config, "blocking_reasons", lambda turns: [])
    monkeypatch.setattr(runner, "_load_config", lambda path: config)
    monkeypatch.setattr(runner, "_sha256_file", lambda path: "a" * 64)
    stub_runtime_attestation(runner, monkeypatch)
    raw_paths: list[Path] = []
    report = valid_report()
    report["fixtureManifestSHA256"] = "a" * 64

    def completed_driver(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        report_path = Path(command[command.index("--report") + 1])
        raw_paths.append(report_path)
        report_path.write_text(
            json.dumps(bind_report_to_command(report, command)),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(runner.subprocess, "run", completed_driver)
    monkeypatch.setattr(runner, "run_sensitive_scanner", lambda *args: 2)
    output = tmp_path / "output"

    result = runner.main(main_arguments(tmp_path / "config.yaml", output))

    assert result == 2
    assert raw_paths and not raw_paths[0].exists()
    assert not (output / "native.json").exists()
    assert not (output / "attested-native.json").exists()
    gate = json.loads((output / "gate.json").read_text(encoding="utf-8"))
    assert gate["reasons"] == ["artifact_scanner_failed"]
    assert gate["status"] == "failed_real_endpoint"


def test_main_rejects_runtime_attestation_drift_after_driver_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    install_trusted_debug_profile(tmp_path)
    config = runner.RealEndpointConfig.from_mapping(valid_config(), tmp_path)
    assert config.native_driver is not None
    assert config.fixture_manifest is not None
    config.native_driver.write_bytes(b"driver")
    config.fixture_manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config, "blocking_reasons", lambda turns: [])
    monkeypatch.setattr(runner, "_load_config", lambda path: config)
    monkeypatch.setattr(runner, "_sha256_file", lambda path: "a" * 64)
    attestations = [
        dict(RUNTIME_ATTESTATION),
        {**RUNTIME_ATTESTATION, "service_source_tree_sha256": "e" * 64},
    ]
    monkeypatch.setattr(
        runner,
        "capture_runtime_attestation",
        lambda config, expected_driver_sha256, **kwargs: attestations.pop(0),
    )
    monkeypatch.setattr(runner, "run_sensitive_scanner", lambda *args: 0)
    report = valid_report()
    report["fixtureManifestSHA256"] = "a" * 64

    def completed_driver(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        report_path = Path(command[command.index("--report") + 1])
        report_path.write_text(
            json.dumps(bind_report_to_command(report, command)),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(runner.subprocess, "run", completed_driver)
    output = tmp_path / "output"

    assert runner.main(main_arguments(tmp_path / "config.yaml", output)) == 2

    gate = json.loads((output / "gate.json").read_text(encoding="utf-8"))
    assert gate["reasons"] == ["runtime_attestation_changed"]
    assert not (output / "native.json").exists()


def test_main_rejects_uv_lock_drift_after_driver_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    config, expected = install_runtime_attestation_inputs(tmp_path)
    assert config.fixture_manifest is not None
    config.fixture_manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config, "blocking_reasons", lambda turns: [])
    monkeypatch.setattr(runner, "_load_config", lambda path: config)
    monkeypatch.setattr(runner, "run_sensitive_scanner", lambda *args: 0)
    report = valid_report()

    def completed_driver(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        report_path = Path(command[command.index("--report") + 1])
        report_path.write_text(
            json.dumps(bind_report_to_command(report, command)),
            encoding="utf-8",
        )
        (tmp_path / "python-service" / "uv.lock").write_text(
            "version = 2\n",
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(runner.subprocess, "run", completed_driver)
    output = tmp_path / "output"
    arguments = main_arguments(tmp_path / "config.yaml", output)
    arguments[arguments.index("--expected-driver-sha256") + 1] = expected

    assert runner.main(arguments) == 2

    gate = json.loads((output / "gate.json").read_text(encoding="utf-8"))
    assert gate["reasons"] == ["runtime_attestation_changed"]
    assert not (output / "native.json").exists()
    assert not (output / "attested-native.json").exists()


def test_main_scans_raw_report_before_attempting_to_parse_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    install_trusted_debug_profile(tmp_path)
    config = runner.RealEndpointConfig.from_mapping(valid_config(), tmp_path)
    assert config.native_driver is not None
    assert config.fixture_manifest is not None
    config.native_driver.write_bytes(b"driver")
    config.fixture_manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config, "blocking_reasons", lambda turns: [])
    monkeypatch.setattr(runner, "_load_config", lambda path: config)
    monkeypatch.setattr(runner, "_sha256_file", lambda path: "a" * 64)
    stub_runtime_attestation(runner, monkeypatch)
    scanned: list[Path] = []

    def completed_driver(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        report_path = Path(command[command.index("--report") + 1])
        report_path.write_text('{"invalid":"AMC_TRANSCRIPT_CANARY_RAW"}', encoding="utf-8")
        return subprocess.CompletedProcess(command, 0)

    def scanner(root: Path, artifact_root: Path) -> int:
        scanned.append(artifact_root)
        return 0

    monkeypatch.setattr(runner.subprocess, "run", completed_driver)
    monkeypatch.setattr(runner, "run_sensitive_scanner", scanner)
    output = tmp_path / "output"

    assert runner.main(main_arguments(tmp_path / "config.yaml", output)) == 2

    assert len(scanned) == 1
    assert not scanned[0].exists()
    assert json.loads((output / "gate.json").read_text(encoding="utf-8"))[
        "reasons"
    ] == ["real_endpoint_validation_failed"]


def test_final_staging_scanner_failure_never_commits_a_pass_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    install_trusted_debug_profile(tmp_path)
    config = runner.RealEndpointConfig.from_mapping(valid_config(), tmp_path)
    assert config.native_driver is not None
    assert config.fixture_manifest is not None
    config.native_driver.write_bytes(b"driver")
    config.fixture_manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config, "blocking_reasons", lambda turns: [])
    monkeypatch.setattr(runner, "_load_config", lambda path: config)
    monkeypatch.setattr(runner, "_sha256_file", lambda path: "a" * 64)
    stub_runtime_attestation(runner, monkeypatch)
    report = valid_report()
    report["fixtureManifestSHA256"] = "a" * 64
    scan_count = 0

    def completed_driver(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        report_path = Path(command[command.index("--report") + 1])
        report_path.write_text(
            json.dumps(bind_report_to_command(report, command)),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0)

    def scanner(root: Path, artifact_root: Path) -> int:
        nonlocal scan_count
        scan_count += 1
        return 0 if scan_count == 1 else 2

    monkeypatch.setattr(runner.subprocess, "run", completed_driver)
    monkeypatch.setattr(runner, "run_sensitive_scanner", scanner)
    output = tmp_path / "output"

    assert runner.main(main_arguments(tmp_path / "config.yaml", output)) == 2

    gate = json.loads((output / "gate.json").read_text(encoding="utf-8"))
    assert gate["status"] == "failed_real_endpoint"
    assert gate["reasons"] == ["artifact_scanner_failed"]
    assert not (output / "native.json").exists()
    assert not (output / "attested-native.json").exists()
    assert not any(path.name.startswith(".staging-") for path in output.iterdir())


def test_sensitive_scanner_covers_repository_runtime_surfaces_and_raw_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    raw_root = tmp_path / "raw"
    raw_root.mkdir()
    commands: list[list[str]] = []

    def completed(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(runner.subprocess, "run", completed)

    assert runner.run_sensitive_scanner(tmp_path, raw_root) == 0
    assert len(commands) == 2
    expected_python = str(tmp_path / "python-service" / ".venv" / "bin" / "python")
    assert commands[0][:3] == [expected_python, "-I", "-B"]
    assert commands[1][:3] == [expected_python, "-I", "-B"]
    assert commands[0][commands[0].index("--root") + 1] == str(tmp_path)
    assert str(raw_root) not in commands[0]
    assert commands[1][commands[1].index("--root") + 1] == str(tmp_path)
    assert str(raw_root) in commands[1]


def test_native_preflight_failure_propagates_only_allowlisted_fixed_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    install_trusted_debug_profile(tmp_path)
    config = runner.RealEndpointConfig.from_mapping(valid_config(), tmp_path)
    assert config.native_driver is not None
    assert config.fixture_manifest is not None
    config.native_driver.write_bytes(b"driver")
    config.fixture_manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config, "blocking_reasons", lambda turns: [])
    monkeypatch.setattr(runner, "_load_config", lambda path: config)
    monkeypatch.setattr(runner, "run_sensitive_scanner", lambda *args: 0)
    stub_runtime_attestation(runner, monkeypatch)
    raw_failure_paths: list[Path] = []

    def failed_driver(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        failure_path = Path(command[command.index("--failure-report") + 1])
        raw_failure_paths.append(failure_path)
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

    assert runner.main(main_arguments(tmp_path / "config.yaml", output)) == 2

    gate_path = output / "gate.json"
    native_report = output / "native.json"
    serialized = gate_path.read_text(encoding="utf-8")
    gate = json.loads(serialized)
    assert gate["reasons"] == ["real_endpoint_runtime_unavailable"]
    assert not native_report.exists()
    assert raw_failure_paths and not raw_failure_paths[0].exists()
    assert "stderr" not in serialized.casefold()
    assert "credential" not in serialized.casefold()
    assert str(tmp_path) not in serialized


@pytest.mark.parametrize(
    "error_code",
    [
        "bundled_release_harness_unavailable",
        "checkpoint_unavailable",
        "credential_reference_required",
        "credential_store_invalid_result",
        "credential_store_unavailable",
        "deterministic_fixture_manifest_invalid",
        "deterministic_fixture_unavailable",
        "diagnostic_metadata_unavailable",
        "duplicate_suggestion_final",
        "invalid_arguments",
        "ipc_configuration_timeout",
        "ipc_handshake_timeout",
        "ipc_invalid_frame",
        "ipc_reset_already_pending",
        "ipc_server_command_failed",
        "ipc_server_rejected",
        "ipc_session_not_active",
        "native_driver_failed",
        "performance_threshold_exceeded",
        "real_endpoint_configuration_unavailable",
        "real_endpoint_fixture_invalid",
        "real_endpoint_runtime_unavailable",
        "real_endpoint_unavailable",
        "recovery_timeout",
        "runtime_credential_unavailable",
        "runtime_knowledge_index_not_ready",
        "runtime_models_missing_or_invalid",
        "runtime_profile_configuration_mismatch",
        "runtime_quality_calibration_mismatch",
        "runtime_quality_calibration_not_final",
        "runtime_quality_calibration_unavailable",
        "runtime_quality_comparator_unavailable",
        "scenario_invariant_violation",
    ],
)
def test_native_failure_result_accepts_every_fixed_native_code(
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


@pytest.mark.parametrize(
    ("payload", "untrusted_fragments"),
    [
        (
            {
                "schema_version": 1,
                "status": "failed",
                "error_code": "untrusted-runtime-details",
            },
            ["untrusted-runtime-details"],
        ),
        (
            {
                "schema_version": 1,
                "status": "failed",
                "error_code": "/private/tmp/provider-error.txt",
            },
            ["/private/tmp", "provider-error.txt"],
        ),
        (
            {
                "schema_version": 1,
                "status": "failed",
                "error_code": "api_key=secret-value",
            },
            ["api_key", "secret-value"],
        ),
        (
            {
                "schema_version": 1,
                "status": "failed",
                "error_code": "real_endpoint_runtime_unavailable",
                "stderr": "credential=/private/path",
            },
            ["credential", "/private/path"],
        ),
    ],
    ids=["unknown", "path-like", "secret-like", "extra-field"],
)
def test_native_failure_result_rejects_untrusted_content_without_echoing_it(
    tmp_path: Path,
    payload: dict[str, object],
    untrusted_fragments: list[str],
) -> None:
    runner = load_runner()
    failure = tmp_path / "failure.json"
    failure.write_text(json.dumps(payload), encoding="utf-8")

    result = runner.read_native_failure_code(failure)

    assert result == "native_driver_failed"
    assert all(fragment not in result for fragment in untrusted_fragments)


def test_main_rejects_cross_mode_report_with_fixed_content_free_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    install_trusted_debug_profile(tmp_path)
    config = runner.RealEndpointConfig.from_mapping(valid_config(), tmp_path)
    assert config.native_driver is not None
    assert config.fixture_manifest is not None
    config.native_driver.write_bytes(b"driver")
    config.fixture_manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config, "blocking_reasons", lambda turns: [])
    monkeypatch.setattr(runner, "_load_config", lambda path: config)
    stub_runtime_attestation(runner, monkeypatch)
    monkeypatch.setattr(
        runner,
        "run_sensitive_scanner",
        lambda *args: 0,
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
        report_path.write_text(
            json.dumps(bind_report_to_command(bundled_report, command)),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(runner.subprocess, "run", completed_driver)
    output = tmp_path / "output"

    assert runner.main(main_arguments(tmp_path / "config.yaml", output)) == 2

    serialized = (output / "gate.json").read_text(encoding="utf-8")
    gate = json.loads(serialized)
    assert gate["status"] == "failed_real_endpoint"
    assert gate["reasons"] == ["integration_report_runtime_mode_mismatch"]
    assert gate["launch_mode"] == "source_debug"
    assert gate["release_eligible"] is False
    assert str(tmp_path) not in serialized
