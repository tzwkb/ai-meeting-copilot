#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import stat
import subprocess
import sys
import unicodedata
import wave
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

import yaml
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError

_VALIDATION_ROOT = Path(__file__).resolve().parent
if str(_VALIDATION_ROOT) not in sys.path:
    sys.path.insert(0, str(_VALIDATION_ROOT))

from acceptance_schema import (  # noqa: E402
    AcceptanceSchemaError,
    validate_integration_report,
)


class RealEndpointValidationError(ValueError):
    pass


_RUNTIME_MODE_MISMATCH = "integration_report_runtime_mode_mismatch"
_RUNTIME_IDENTITY_INVALID = "integration_report_runtime_identity_invalid"
_SAFE_GATE_VALIDATION_ERRORS = {_RUNTIME_MODE_MISMATCH}


def _runtime_identity_pass_status(
    launch_mode: object,
    runtime_validation_status: object,
    release_eligible: object,
) -> str | None:
    if (
        launch_mode == "source_debug"
        and runtime_validation_status == "provisional_unvalidated"
        and release_eligible is False
    ):
        return "passed_provisional_real_endpoint"
    if (
        launch_mode == "bundled_release"
        and runtime_validation_status == "final_validated"
        and release_eligible is True
    ):
        return "passed_release_real_endpoint"
    return None


class HardGates:
    def __init__(
        self,
        *,
        complete_suggestion_success_min_percent: float,
        full_path_p50_max_ms: float,
        full_path_p95_max_ms: float,
        fabricated_citations_max: int,
        scanner_findings_max: int,
    ) -> None:
        self.complete_suggestion_success_min_percent = (
            complete_suggestion_success_min_percent
        )
        self.full_path_p50_max_ms = full_path_p50_max_ms
        self.full_path_p95_max_ms = full_path_p95_max_ms
        self.fabricated_citations_max = fabricated_citations_max
        self.scanner_findings_max = scanner_findings_max

    @classmethod
    def from_mapping(cls, value: object) -> HardGates:
        if not isinstance(value, Mapping):
            raise RealEndpointValidationError("hard_gates_missing")
        expected = {
            "complete_suggestion_success_min_percent",
            "full_path_p50_max_ms",
            "full_path_p95_max_ms",
            "fabricated_citations_max",
            "scanner_findings_max",
        }
        if set(value) != expected:
            raise RealEndpointValidationError("hard_gates_invalid")
        numeric = {
            key: _finite_number(value[key], key)
            for key in (
                "complete_suggestion_success_min_percent",
                "full_path_p50_max_ms",
                "full_path_p95_max_ms",
            )
        }
        counts = {
            key: _nonnegative_integer(value[key], key)
            for key in ("fabricated_citations_max", "scanner_findings_max")
        }
        return cls(
            complete_suggestion_success_min_percent=numeric[
                "complete_suggestion_success_min_percent"
            ],
            full_path_p50_max_ms=numeric["full_path_p50_max_ms"],
            full_path_p95_max_ms=numeric["full_path_p95_max_ms"],
            fabricated_citations_max=counts["fabricated_citations_max"],
            scanner_findings_max=counts["scanner_findings_max"],
        )


class RealEndpointConfig:
    def __init__(
        self,
        *,
        base: Path,
        runtime_mode: str,
        native_driver: Path | None,
        service_root: Path | None,
        fixture_manifest: Path | None,
        provider_id: str | None,
        keychain_service: str | None,
        endpoint_base_url: str | None,
        model_id: str | None,
        distribution: Mapping[str, int],
        warmup_count: int,
        hard_gates: HardGates,
    ) -> None:
        self.base = base
        self.runtime_mode = runtime_mode
        self.native_driver = native_driver
        self.service_root = service_root
        self.fixture_manifest = fixture_manifest
        self.provider_id = provider_id
        self.keychain_service = keychain_service
        self.endpoint_base_url = endpoint_base_url
        self.model_id = model_id
        self.distribution = dict(distribution)
        self.warmup_count = warmup_count
        self.hard_gates = hard_gates

    @classmethod
    def from_mapping(cls, value: object, base: Path) -> RealEndpointConfig:
        if not isinstance(value, Mapping):
            raise RealEndpointValidationError("config_not_mapping")
        expected = {
            "schema_version",
            "runtime_mode",
            "native_driver",
            "service_root",
            "fixture_manifest",
            "provider_id",
            "keychain_service",
            "endpoint_base_url",
            "model_id",
            "distribution",
            "warmup_count",
            "hard_gates",
        }
        schema_version = value.get("schema_version")
        if (
            set(value) != expected
            or not isinstance(schema_version, int)
            or isinstance(schema_version, bool)
            or schema_version != 1
        ):
            raise RealEndpointValidationError("config_schema_invalid")
        distribution = value.get("distribution")
        if not isinstance(distribution, Mapping) or set(distribution) != {
            "zh",
            "en",
            "mixed",
            "no_evidence",
        }:
            raise RealEndpointValidationError("distribution_invalid")
        counts = {
            str(key): _nonnegative_integer(item, f"distribution_{key}")
            for key, item in distribution.items()
        }
        if counts["zh"] < 30 or counts["en"] < 30 or counts["mixed"] < 30:
            raise RealEndpointValidationError("distribution_language_minimum_missing")
        if counts["no_evidence"] != 10:
            raise RealEndpointValidationError("distribution_no_evidence_must_equal_10")
        warmup_count = _nonnegative_integer(value.get("warmup_count"), "warmup_count")
        if warmup_count != 5:
            raise RealEndpointValidationError("warmup_count_must_equal_5")
        runtime_mode = value.get("runtime_mode")
        service_root = _optional_path(value.get("service_root"), base)
        if not isinstance(runtime_mode, str) or runtime_mode not in {
            "source_debug",
            "bundled_release",
        }:
            raise RealEndpointValidationError("runtime_mode_invalid")
        if (runtime_mode == "source_debug") != (service_root is not None):
            raise RealEndpointValidationError("runtime_mode_service_root_mismatch")
        return cls(
            base=base,
            runtime_mode=runtime_mode,
            native_driver=_optional_path(value.get("native_driver"), base),
            service_root=service_root,
            fixture_manifest=_optional_path(value.get("fixture_manifest"), base),
            provider_id=_optional_nonempty(value.get("provider_id")),
            keychain_service=_optional_nonempty(value.get("keychain_service")),
            endpoint_base_url=_optional_nonempty(value.get("endpoint_base_url")),
            model_id=_optional_nonempty(value.get("model_id")),
            distribution=counts,
            warmup_count=warmup_count,
            hard_gates=HardGates.from_mapping(value.get("hard_gates")),
        )

    def blocking_reasons(self, turns: int) -> list[str]:
        if self.runtime_mode == "bundled_release":
            return ["bundled_release_harness_unavailable"]
        reasons: list[str] = []
        if self.provider_id is None:
            reasons.append("provider_id_missing")
        if self.keychain_service is None:
            reasons.append("keychain_service_missing")
        if self.endpoint_base_url is None:
            reasons.append("endpoint_missing")
        elif not _is_remote_https(self.endpoint_base_url):
            reasons.append("endpoint_not_remote_https")
        if self.model_id is None:
            reasons.append("model_id_missing")
        if sum(self.distribution[key] for key in ("zh", "en", "mixed")) != turns:
            reasons.append("authorized_turn_distribution_mismatch")
        if self.fixture_manifest is None or not self.fixture_manifest.is_file():
            reasons.append("authorized_fixture_manifest_missing")
        elif not _validate_authorized_fixture(
            self.fixture_manifest,
            repository_root=self.base,
            expected_turns=turns,
            expected_distribution=self.distribution,
        ):
            reasons.append("authorized_fixture_invalid")
        if (
            self.provider_id is not None
            and self.keychain_service is not None
            and not _keychain_item_exists(self.provider_id, self.keychain_service)
        ):
            reasons.append("keychain_item_missing")
        return reasons


def build_driver_command(
    config: RealEndpointConfig,
    *,
    turns: int,
    report: Path,
) -> list[str]:
    required = {
        "native_driver": config.native_driver,
        "fixture_manifest": config.fixture_manifest,
        "provider_id": config.provider_id,
        "keychain_service": config.keychain_service,
    }
    missing = [name for name, value in required.items() if value is None]
    if missing:
        raise RealEndpointValidationError(f"driver_references_missing:{','.join(missing)}")
    assert config.native_driver is not None
    assert config.fixture_manifest is not None
    assert config.provider_id is not None
    assert config.keychain_service is not None
    command = [
        str(config.native_driver),
        "--runtime-mode",
        config.runtime_mode.replace("_", "-"),
    ]
    if config.runtime_mode == "source_debug":
        if config.service_root is None:
            raise RealEndpointValidationError("driver_references_missing:service_root")
        command.extend(["--service-root", str(config.service_root)])
    command.extend([
        "--scenario",
        "real-endpoint",
        "--repetitions",
        "1",
        "--fixture-manifest",
        str(config.fixture_manifest),
        "--provider-id",
        config.provider_id,
        "--keychain-service",
        config.keychain_service,
        "--turns",
        str(turns),
        "--report",
        str(report),
        "--failure-report",
        str(report.with_suffix(".failure.json")),
    ])
    return command


def build_driver_environment(config: RealEndpointConfig) -> dict[str, str]:
    allowed = {
        "DEVELOPER_DIR",
        "HOME",
        "LANG",
        "LC_ALL",
        "PATH",
        "SDKROOT",
        "SYSTEM_VERSION_COMPAT",
        "TMPDIR",
    }
    environment = {key: value for key, value in os.environ.items() if key in allowed}
    if config.endpoint_base_url is None or config.model_id is None:
        raise RealEndpointValidationError("driver_runtime_configuration_missing")
    environment["AI_MEETING_COPILOT_ENDPOINT_BASE_URL"] = config.endpoint_base_url
    environment["AI_MEETING_COPILOT_MODEL_ID"] = config.model_id
    return environment


def validate_driver_report(
    value: object,
    *,
    provider_id: str,
    turns: int,
    expected_launch_mode: str,
    fixture_manifest_sha256: str | None = None,
) -> dict[str, Any]:
    try:
        report = validate_integration_report(
            value,
            scenario="real-endpoint",
            fake=False,
            expected_requests=turns,
            provider_id=provider_id,
        )
        expected_status = {
            "source_debug": "passed_provisional_real_endpoint",
            "bundled_release": "passed_release_real_endpoint",
        }.get(expected_launch_mode)
        observed_status = _runtime_identity_pass_status(
            report.get("launch_mode"),
            report.get("runtime_validation_status"),
            report.get("release_eligible"),
        )
        if expected_status is None or observed_status != expected_status:
            raise RealEndpointValidationError(_RUNTIME_MODE_MISMATCH)
        if (
            fixture_manifest_sha256 is not None
            and report.get("fixture_manifest_sha256") != fixture_manifest_sha256
        ):
            raise RealEndpointValidationError("fixture_manifest_attestation_mismatch")
        return report
    except AcceptanceSchemaError as error:
        raise RealEndpointValidationError(str(error)) from error


def evaluate_gate(
    report: Mapping[str, Any],
    gates: HardGates,
    expected_distribution: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    launch_mode = report.get("launch_mode")
    runtime_validation_status = report.get("runtime_validation_status")
    release_eligible = report.get("release_eligible")
    passed_status = _runtime_identity_pass_status(
        launch_mode,
        runtime_validation_status,
        release_eligible,
    )
    requests = report["requests"]
    assert isinstance(requests, Sequence)
    totals_ms = [
        (
            item["first_complete_speakable_sentence_nanos"]
            - item["last_valid_remote_sample_nanos"]
        )
        / 1_000_000
        for item in requests
    ]
    complete = sum(item["status"] == "complete" for item in requests)
    success_percent = complete * 100.0 / len(requests)
    fabricated = sum(item["fabricated_citation_count"] for item in requests)
    scanner_findings = sum(item["scanner_finding_count"] for item in requests)
    p50 = _percentile(totals_ms, 0.50)
    p95 = _percentile(totals_ms, 0.95)
    reasons: list[str] = [] if passed_status is not None else [_RUNTIME_IDENTITY_INVALID]
    if success_percent < gates.complete_suggestion_success_min_percent:
        reasons.append("complete_suggestion_success_below_gate")
    if p50 > gates.full_path_p50_max_ms:
        reasons.append("full_path_p50_above_gate")
    if p95 > gates.full_path_p95_max_ms:
        reasons.append("full_path_p95_above_gate")
    if fabricated > gates.fabricated_citations_max:
        reasons.append("fabricated_citations_above_gate")
    if scanner_findings > gates.scanner_findings_max:
        reasons.append("scanner_findings_above_gate")
    query_embeddings = sum(item["counts"]["query_embedding_calls"] for item in requests)
    retrieval_generations = sum(item["counts"]["retrieval_generations"] for item in requests)
    stale_ui_updates = sum(item["counts"]["stale_ui_updates"] for item in requests)
    if any(
        item["counts"]["query_embedding_calls"] != 1
        or item["counts"]["retrieval_generations"] != 1
        for item in requests
    ):
        reasons.append("query_embedding_count_mismatch")
    if any(item["counts"]["citation_integrity_checks"] != 1 for item in requests):
        reasons.append("citation_integrity_audit_missing")
    if stale_ui_updates != 0:
        reasons.append("stale_ui_updates_detected")
    if any(
        item["counts"]["external_source_count"]
        != item["counts"]["evidence_detail_count"]
        or item["counts"]["evidence_detail_count"]
        != item["counts"]["rendered_evidence_detail_count"]
        for item in requests
    ):
        reasons.append("evidence_detail_count_mismatch")
    if any(
        sum(
            item["counts"].get(metric, 0)
            for metric in ("language_zh", "language_en", "language_mixed")
        )
        != 1
        or item["counts"].get("no_evidence_turn") not in {0, 1}
        for item in requests
    ):
        reasons.append("authorized_turn_metadata_invalid")
    if report.get("fixture_manifest_sha256") is not None:
        if any(
            item["status"] == "complete"
            and item["counts"].get("no_evidence_expectation_checks") != 1
            for item in requests
        ) or any(
            item["counts"].get("no_evidence_expectation_mismatches", 0) != 0
            for item in requests
        ):
            reasons.append("no_evidence_expectation_mismatch")
        if any(
            item["status"] == "complete"
            and item["counts"].get("remote_final_correlation_checks") != 1
            for item in requests
        ):
            reasons.append("remote_transcript_correlation_missing")
        if any(
            item["counts"].get("knowledge_index_readiness_attested") != 1
            for item in requests
        ):
            reasons.append("knowledge_index_readiness_unattested")
    observed_distribution: dict[str, int] = {}
    if expected_distribution is not None:
        observed_distribution = {
            key: sum(int(item["counts"].get(metric, 0)) for item in requests)
            for key, metric in {
                "zh": "language_zh",
                "en": "language_en",
                "mixed": "language_mixed",
                "no_evidence": "no_evidence_turn",
            }.items()
        }
        if observed_distribution != dict(expected_distribution):
            reasons.append("authorized_turn_distribution_mismatch")
    return {
        "schema_version": 1,
        "status": passed_status if not reasons else "failed_real_endpoint",
        "reasons": reasons,
        "fake": False,
        "timing_origin": "swift_native",
        "launch_mode": launch_mode,
        "runtime_validation_status": runtime_validation_status,
        "release_eligible": release_eligible,
        "fixture_manifest_sha256": report.get("fixture_manifest_sha256"),
        "turn_count": len(requests),
        "complete_suggestion_success_percent": success_percent,
        "full_path_p50_ms": p50,
        "full_path_p95_ms": p95,
        "fabricated_citation_count": fabricated,
        "scanner_finding_count": scanner_findings,
        "query_embedding_calls": query_embeddings,
        "retrieval_generations": retrieval_generations,
        "stale_ui_updates": stale_ui_updates,
        "observed_distribution": observed_distribution,
    }


def release_promotion_eligible(gate: Mapping[str, Any]) -> bool:
    return (
        gate.get("status") == "passed_release_real_endpoint"
        and gate.get("launch_mode") == "bundled_release"
        and gate.get("runtime_validation_status") == "final_validated"
        and gate.get("release_eligible") is True
    )


def bind_scanner_attestation(
    report: Mapping[str, Any], *, scanner_exit_code: int
) -> dict[str, Any]:
    bound = dict(report)
    requests = report.get("requests")
    if not isinstance(requests, Sequence):
        raise RealEndpointValidationError("integration_report_requests_invalid")
    bound_requests: list[dict[str, Any]] = []
    for item in requests:
        if not isinstance(item, Mapping):
            raise RealEndpointValidationError("integration_report_requests_invalid")
        request = dict(item)
        counts = request.get("counts")
        if not isinstance(counts, Mapping):
            raise RealEndpointValidationError("integration_request_counts_invalid")
        bound_counts = dict(counts)
        if scanner_exit_code == 0:
            request["scanner_finding_count"] = 0
            bound_counts["scanner_verification_missing"] = 0
            bound_counts["scanner_attested"] = 1
        request["counts"] = bound_counts
        bound_requests.append(request)
    bound["requests"] = bound_requests
    return bound


def write_blocked_gate(
    path: Path,
    reasons: Sequence[str],
    *,
    launch_mode: str = "unknown",
) -> None:
    _write_json(
        path,
        {
            "schema_version": 1,
            "status": "blocked_real_endpoint",
            "reasons": list(reasons),
            "fake": False,
            "launch_mode": launch_mode,
            "runtime_validation_status": "not_started",
            "release_eligible": False,
        },
    )


def write_failed_gate(
    path: Path,
    reasons: Sequence[str],
    *,
    launch_mode: str = "unknown",
) -> None:
    _write_json(
        path,
        {
            "schema_version": 1,
            "status": "failed_real_endpoint",
            "reasons": list(reasons),
            "fake": False,
            "launch_mode": launch_mode,
            "runtime_validation_status": "not_started",
            "release_eligible": False,
        },
    )


_NATIVE_FAILURE_CODES = {
    "bundled_release_harness_unavailable",
    "credential_reference_required",
    "credential_store_invalid_result",
    "credential_store_unavailable",
    "invalid_arguments",
    "native_driver_failed",
    "real_endpoint_configuration_unavailable",
    "real_endpoint_fixture_invalid",
    "real_endpoint_runtime_unavailable",
    "real_endpoint_unavailable",
}


def read_native_failure_code(path: Path) -> str:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return "native_driver_failed"
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "status", "error_code"}
        or value.get("schema_version") != 1
        or value.get("status") != "failed"
        or value.get("error_code") not in _NATIVE_FAILURE_CODES
    ):
        return "native_driver_failed"
    return str(value["error_code"])


def _keychain_item_exists(provider_id: str, service: str) -> bool:
    result = subprocess.run(
        ["security", "find-generic-password", "-s", service, "-a", provider_id],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return result.returncode == 0


def _validate_authorized_fixture(
    manifest_path: Path,
    *,
    repository_root: Path,
    expected_turns: int,
    expected_distribution: Mapping[str, int],
) -> bool:
    try:
        if manifest_path.is_symlink():
            return False
        manifest_bytes = _read_regular_file(manifest_path, 1024 * 1024)
        manifest = json.loads(manifest_bytes)
        schema = json.loads(
            (
                repository_root
                / "benchmarks"
                / "schemas"
                / "real-endpoint-fixture.schema.json"
            ).read_text(encoding="utf-8")
        )
        errors = list(
            Draft202012Validator(
                schema, format_checker=FormatChecker()
            ).iter_errors(manifest)
        )
        if errors or not isinstance(manifest, dict):
            return False
        turns = manifest["turns"]
        if not isinstance(turns, list) or len(turns) != expected_turns:
            return False
        all_turns = [manifest["warmup_turn"], *turns]
        turn_ids = [turn["turn_id"] for turn in all_turns]
        if len(set(turn_ids)) != len(turn_ids):
            return False
        distribution = {
            language: sum(turn["language"] == language for turn in turns)
            for language in ("zh", "en", "mixed")
        }
        distribution["no_evidence"] = sum(turn["no_evidence"] for turn in turns)
        if distribution != dict(expected_distribution):
            return False
        fixture_root = manifest_path.parent
        if fixture_root.is_symlink() or not fixture_root.is_dir():
            return False
        _validate_fixture_knowledge(manifest["knowledge"], fixture_root)
        for turn in all_turns:
            _validate_fixture_audio(turn["remote_audio"], fixture_root)
            microphone = turn.get("microphone_context")
            if microphone is not None:
                _validate_fixture_audio(microphone, fixture_root)
            _validate_fixture_consent(
                turn,
                fixture_root=fixture_root,
                repository_root=repository_root,
            )
        return True
    except (
        KeyError,
        OSError,
        UnicodeError,
        ValueError,
        TypeError,
        EOFError,
        json.JSONDecodeError,
        wave.Error,
        SchemaError,
    ):
        return False


def _validate_fixture_audio(asset: object, fixture_root: Path) -> None:
    if not isinstance(asset, Mapping):
        raise ValueError("fixture_audio_invalid")
    path = _safe_fixture_child(fixture_root, asset["path"], directory=False)
    audio_bytes = _read_regular_file(path, 2 * 1024 * 1024)
    if _sha256_bytes(audio_bytes) != asset["sha256"]:
        raise ValueError("fixture_audio_hash_mismatch")
    with wave.open(str(path), "rb") as audio:
        if (
            audio.getcomptype() != "NONE"
            or audio.getnchannels() != 1
            or audio.getframerate() != 16_000
            or audio.getsampwidth() != 2
            or audio.getnframes() <= 0
            or audio.getnframes() > 480_000
            or audio.getnframes() % 320 != 0
        ):
            raise ValueError("fixture_audio_format_invalid")


def _validate_fixture_knowledge(value: object, fixture_root: Path) -> None:
    if not isinstance(value, Mapping):
        raise ValueError("fixture_knowledge_invalid")
    root = _safe_fixture_child(fixture_root, value["root_path"], directory=True)
    documents = value["documents"]
    if not isinstance(documents, list) or not documents:
        raise ValueError("fixture_knowledge_invalid")
    declared: set[str] = set()
    for document in documents:
        if not isinstance(document, Mapping):
            raise ValueError("fixture_knowledge_invalid")
        relative = document["path"]
        if not isinstance(relative, str) or relative in declared:
            raise ValueError("fixture_knowledge_duplicate")
        declared.add(relative)
        path = _safe_fixture_child(root, relative, directory=False)
        content = _read_regular_file(path, 8 * 1024 * 1024)
        content.decode("utf-8")
        if _sha256_bytes(content) != document["sha256"]:
            raise ValueError("fixture_knowledge_hash_mismatch")
    actual: set[str] = set()
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError("fixture_knowledge_symlink")
        if path.suffix.casefold() == ".md":
            if not path.is_file():
                raise ValueError("fixture_knowledge_not_regular")
            actual.add(path.relative_to(root).as_posix())
    if actual != declared:
        raise ValueError("fixture_knowledge_set_mismatch")


def _validate_fixture_consent(
    turn: Mapping[str, object],
    *,
    fixture_root: Path,
    repository_root: Path,
) -> None:
    record_id = turn["consent_record_id"]
    if not isinstance(record_id, str):
        raise ValueError("fixture_consent_id_invalid")
    record_path = _safe_fixture_child(
        fixture_root,
        f"consent/{record_id}.json",
        directory=False,
    )
    record_bytes = _read_regular_file(record_path, 256 * 1024)
    if _sha256_bytes(record_bytes) != turn["consent_record_sha256"]:
        raise ValueError("fixture_consent_hash_mismatch")
    record = json.loads(record_bytes)
    consent_schema = json.loads(
        (
            repository_root / "benchmarks" / "schemas" / "consent-record.schema.json"
        ).read_text(encoding="utf-8")
    )
    errors = list(
        Draft202012Validator(
            consent_schema, format_checker=FormatChecker()
        ).iter_errors(record)
    )
    if (
        errors
        or not isinstance(record, dict)
        or record.get("consent_record_id") != record_id
        or record.get("rights_basis") != turn["rights_basis"]
        or record.get("revoked") is not False
    ):
        raise ValueError("fixture_consent_invalid")
    expires = record.get("expires_on")
    if (
        not isinstance(expires, str)
        or datetime.strptime(expires, "%Y-%m-%d").date() < datetime.now(UTC).date()
    ):
        raise ValueError("fixture_consent_expired")
    evidence_path = record.get("retained_evidence_path")
    evidence_hash = record.get("retained_evidence_sha256")
    if not isinstance(evidence_path, str) or not evidence_path.startswith(
        "rights-evidence/"
    ):
        raise ValueError("fixture_rights_evidence_invalid")
    evidence = _safe_fixture_child(fixture_root, evidence_path, directory=False)
    evidence_bytes = _read_regular_file(evidence, 8 * 1024 * 1024)
    if _sha256_bytes(evidence_bytes) != evidence_hash:
        raise ValueError("fixture_rights_evidence_hash_mismatch")


def _safe_fixture_child(root: Path, relative: object, *, directory: bool) -> Path:
    if (
        not isinstance(relative, str)
        or not relative
        or len(relative.encode("utf-8")) > 512
        or relative != unicodedata.normalize("NFC", relative)
        or relative.startswith("/")
        or "\\" in relative
        or any(part in {"", ".", ".."} for part in relative.split("/"))
        or any(ord(character) < 32 or ord(character) == 127 for character in relative)
    ):
        raise ValueError("fixture_path_invalid")
    current = root
    for part in relative.split("/"):
        current /= part
        if current.is_symlink():
            raise ValueError("fixture_path_symlink")
    candidate = current.resolve(strict=True)
    candidate.relative_to(root.resolve(strict=True))
    mode = candidate.stat().st_mode
    if directory:
        if not stat.S_ISDIR(mode):
            raise ValueError("fixture_directory_invalid")
    elif not stat.S_ISREG(mode):
        raise ValueError("fixture_file_invalid")
    return candidate


def _read_regular_file(path: Path, maximum_bytes: int) -> bytes:
    mode = path.stat().st_mode
    size = path.stat().st_size
    if not stat.S_ISREG(mode) or size <= 0 or size > maximum_bytes:
        raise ValueError("fixture_file_invalid")
    return path.read_bytes()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def run_sensitive_scanner(root: Path) -> int:
    authorized_qdrant_root = (
        Path.home()
        / "Library"
        / "Application Support"
        / "AI Meeting Copilot"
        / "indexes"
    )
    result = subprocess.run(
        [
            sys.executable,
            str(root / "scripts" / "validation" / "scan-sensitive-artifacts.py"),
            "--root",
            str(root),
            "--authorized-qdrant-root",
            str(authorized_qdrant_root),
        ],
        cwd=root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return result.returncode


def _is_remote_https(value: str) -> bool:
    parsed = urlsplit(value)
    host = (parsed.hostname or "").casefold()
    return (
        parsed.scheme == "https"
        and bool(host)
        and host not in {"localhost", "127.0.0.1", "::1"}
        and parsed.username is None
        and parsed.password is None
        and not parsed.query
        and not parsed.fragment
    )


def _optional_path(value: object, base: Path) -> Path | None:
    text = _optional_nonempty(value)
    if text is None:
        return None
    path = Path(text)
    return path if path.is_absolute() else (base / path).resolve()


def _optional_nonempty(value: object) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value.encode("utf-8")) > 512
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise RealEndpointValidationError("config_string_invalid")
    return value


def _nonnegative_integer(value: object, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise RealEndpointValidationError(f"{name}_invalid")
    return value


def _finite_number(value: object, name: str) -> float:
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(float(value))
        or float(value) < 0
    ):
        raise RealEndpointValidationError(f"{name}_invalid")
    return float(value)


def _percentile(values: Sequence[float], quantile: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, math.ceil(len(ordered) * quantile) - 1)
    return float(ordered[index])


def _write_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _load_config(path: Path) -> RealEndpointConfig:
    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as error:
        raise RealEndpointValidationError("config_unreadable") from error
    return RealEndpointConfig.from_mapping(value, path.resolve().parent.parent.parent)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the credentialed real endpoint gate")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--turns", type=int, default=100)
    parser.add_argument("--output", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    if arguments.turns <= 0:
        return 2
    output = arguments.output
    gate_path = (output or Path("benchmarks/reports")) / "gate.json"
    config: RealEndpointConfig | None = None
    try:
        config = _load_config(arguments.config)
        if output is None:
            output = (
                config.base
                / "benchmarks"
                / "reports"
                / datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
                / "real-endpoint"
            )
            gate_path = output / "gate.json"
        reasons = config.blocking_reasons(arguments.turns)
        if reasons:
            write_blocked_gate(
                gate_path,
                reasons,
                launch_mode=config.runtime_mode,
            )
            return 2
        assert config.native_driver is not None
        assert config.fixture_manifest is not None
        if not config.native_driver.is_file():
            write_failed_gate(
                gate_path,
                ["native_driver_missing"],
                launch_mode=config.runtime_mode,
            )
            return 2
        output.mkdir(parents=True, exist_ok=True)
        native_report = output / "native.json"
        native_failure_report = native_report.with_suffix(".failure.json")
        result = subprocess.run(
            build_driver_command(config, turns=arguments.turns, report=native_report),
            cwd=config.base,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=build_driver_environment(config),
            check=False,
        )
        if result.returncode != 0 or not native_report.is_file():
            write_failed_gate(
                gate_path,
                [read_native_failure_code(native_failure_report)],
                launch_mode=config.runtime_mode,
            )
            return 2
        report = validate_driver_report(
            json.loads(native_report.read_text(encoding="utf-8")),
            provider_id=config.provider_id or "",
            turns=arguments.turns,
            expected_launch_mode=config.runtime_mode,
            fixture_manifest_sha256=_sha256_file(config.fixture_manifest),
        )
        scanner_exit_code = run_sensitive_scanner(config.base)
        attested_report = bind_scanner_attestation(
            report, scanner_exit_code=scanner_exit_code
        )
        _write_json(output / "attested-native.json", attested_report)
        gate = evaluate_gate(attested_report, config.hard_gates, config.distribution)
        gate["artifact_scanner_exit_code"] = scanner_exit_code
        if scanner_exit_code != 0:
            gate["reasons"].append("artifact_scanner_failed")
            gate["status"] = "failed_real_endpoint"
        _write_json(gate_path, gate)
        return 0 if gate["status"] in {
            "passed_provisional_real_endpoint",
            "passed_release_real_endpoint",
        } else 1
    except RealEndpointValidationError as error:
        error_code = str(error)
        reason = (
            error_code
            if error_code in _SAFE_GATE_VALIDATION_ERRORS
            else "real_endpoint_validation_failed"
        )
        write_failed_gate(
            gate_path,
            [reason],
            launch_mode=config.runtime_mode if config is not None else "unknown",
        )
        return 2
    except (OSError, UnicodeError, json.JSONDecodeError):
        write_failed_gate(
            gate_path,
            ["real_endpoint_validation_failed"],
            launch_mode=config.runtime_mode if config is not None else "unknown",
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())
