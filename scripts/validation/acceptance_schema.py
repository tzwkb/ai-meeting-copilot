from __future__ import annotations

import hashlib
import math
import re
from typing import Any, Mapping


class AcceptanceSchemaError(ValueError):
    pass


_SENSITIVE_NAME = re.compile(
    r"(?:^|_)(?:text|transcript|suggestion|source|audio|pcm|secret|credential|api_?key)(?:$|_)",
    re.IGNORECASE,
)
_TOP_LEVEL_ALLOWED = {
    "schema_version",
    "schemaVersion",
    "scenarios",
    "warmup_repetitions",
    "warmupRepetitions",
    "measured_repetitions",
    "measuredRepetitions",
    "measurements",
    "ready_p95_milliseconds",
    "readyP95Milliseconds",
    "recovery_p95_milliseconds",
    "recoveryP95Milliseconds",
    "provider_id",
    "providerID",
    "fixture_manifest_sha256",
    "fixtureManifestSHA256",
    "fake",
    "timing_origin",
    "timingOrigin",
    "launch_mode",
    "launchMode",
    "runtime_validation_status",
    "runtimeValidationStatus",
    "release_eligible",
    "releaseEligible",
    "run_nonce",
    "runNonce",
    "turn_count",
    "turnCount",
    "requests",
    "protocol_anomaly_counts",
    "protocolAnomalyCounts",
    "resource_samples",
    "resourceSamples",
    "soak_sampling_plan",
    "soakSamplingPlan",
    "soak_process_identity",
    "soakProcessIdentity",
    "soak_workload",
    "soakWorkload",
}
_REQUEST_ALLOWED = {
    "correlation_id",
    "correlationID",
    "last_valid_remote_sample_nanos",
    "lastValidRemoteSampleNanos",
    "first_complete_speakable_sentence_nanos",
    "firstCompleteSpeakableSentenceNanos",
    "timing_origin",
    "timingOrigin",
    "stage_durations_ms",
    "stageDurationsMilliseconds",
    "provider_ids",
    "providerIDs",
    "model_ids",
    "modelIDs",
    "counts",
    "fake",
    "status",
    "degraded",
    "fabricated_citation_count",
    "fabricatedCitationCount",
    "scanner_finding_count",
    "scannerFindingCount",
    "retrieval_query_sha256",
    "retrievalQuerySHA256",
    "retrieval_snapshot_sha256",
    "retrievalSnapshotSHA256",
    "retrieval_dense_top_score",
    "retrievalDenseTopScore",
    "retrieval_sparse_top_score",
    "retrievalSparseTopScore",
    "retrieval_gate_passed",
    "retrievalGatePassed",
}
_REQUIRED_COUNTS = {
    "citation_integrity_checks",
    "query_embedding_calls",
    "retrieval_generations",
    "stale_ui_updates",
    "external_source_count",
    "evidence_detail_count",
    "rendered_evidence_detail_count",
}
_REAL_REQUIRED_COUNTS = _REQUIRED_COUNTS | {
    "complete_sentence_audits",
    "generation_final_events",
    "initial_final_events",
    "initial_llm_attempts",
    "initial_llm_successes",
    "quality_llm_attempts",
    "quality_llm_successes",
    "quality_refinement_events",
}
_REAL_PROVIDER_STAGES = {"asr", "embedding", "vector_store", "llm"}
_REAL_MODEL_STAGES = {"asr", "embedding", "llm"}
_REAL_STAGE_DURATION_KEYS = {
    "evidence_detail",
    "first_complete_sentence",
    "first_suggestion_delta",
    "full_path",
    "retrieval_complete",
    "retrieval_started",
    "retrieval_unavailable",
    "suggestion_final",
}
_REAL_COUNT_KEYS = {
    "citation_evidence_mismatches",
    "citation_integrity_checks",
    "complete_sentence_audits",
    "degraded_events",
    "empty_final_events",
    "error_events",
    "evidence_detail_count",
    "evidence_detail_events",
    "external_source_count",
    "fabricated_citation_findings",
    "final_citation_integrity_checks",
    "final_correctness_audits",
    "final_degraded",
    "final_evidence_status_mismatches",
    "final_external_source_count",
    "final_fabricated_citation_findings",
    "final_no_evidence_expectation_checks",
    "final_no_evidence_expectation_mismatches",
    "final_rendered_evidence_detail_count",
    "generation_delta_events",
    "generation_final_events",
    "initial_final_events",
    "initial_llm_attempts",
    "initial_llm_successes",
    "knowledge_index_readiness_attested",
    "language_en",
    "language_mixed",
    "language_zh",
    "latency_sample_final",
    "latency_sample_provisional",
    "no_evidence_expectation_checks",
    "no_evidence_expectation_mismatches",
    "no_evidence_turn",
    "other_request_retrieval_complete_count",
    "other_request_retrieval_started_count",
    "other_request_suggestion_delta_count",
    "other_request_suggestion_final_count",
    "provisional_citation_integrity_checks",
    "provisional_correctness_audits",
    "provisional_degraded",
    "provisional_evidence_status_mismatches",
    "provisional_external_source_count",
    "provisional_fabricated_citation_findings",
    "provisional_no_evidence_expectation_checks",
    "provisional_no_evidence_expectation_mismatches",
    "provisional_rendered_evidence_detail_count",
    "quality_llm_attempts",
    "quality_llm_successes",
    "quality_refinement_events",
    "query_embedding_calls",
    "remote_final_correlation_checks",
    "remote_transcript_final_count",
    "rendered_evidence_detail_count",
    "retrieval_generations",
    "retrieval_status_events",
    "scanner_attested",
    "scanner_verification_missing",
    "service_degraded_at_start",
    "stale_ui_updates",
    "timeout_events",
}
_PROTOCOL_ANOMALY_KEYS = {
    "duplicate_suggestion_final",
    "late_suggestion_final",
    "orphan_suggestion_final",
    "incomplete_suggestion_final",
}


def validate_integration_report(
    value: object,
    *,
    scenario: str,
    fake: bool,
    expected_requests: int,
    provider_id: str | None = None,
    expected_provider_ids: Mapping[str, str] | None = None,
    expected_model_ids: Mapping[str, str] | None = None,
    expected_run_nonce: str | None = None,
) -> dict[str, Any]:
    if not isinstance(value, dict) or not set(value) <= _TOP_LEVEL_ALLOWED:
        raise AcceptanceSchemaError("integration_report_fields_invalid")
    schema_version = _optional_either(value, "schema_version", "schemaVersion")
    if schema_version is not None and schema_version != 1:
        raise AcceptanceSchemaError("integration_report_schema_version_invalid")
    scenarios = value.get("scenarios")
    if scenarios != [scenario]:
        raise AcceptanceSchemaError("integration_report_scenario_invalid")
    warmups = _either(value, "warmup_repetitions", "warmupRepetitions")
    measured = _either(value, "measured_repetitions", "measuredRepetitions")
    if warmups != 5 or not _positive_integer(measured):
        raise AcceptanceSchemaError("integration_report_repetition_counts_invalid")
    measurements = value.get("measurements")
    if (
        not isinstance(measurements, list)
        or len(measurements) != measured
        or not all(_valid_measurement(item) for item in measurements)
    ):
        raise AcceptanceSchemaError("integration_report_measurements_invalid")
    for snake, camel in (
        ("ready_p95_milliseconds", "readyP95Milliseconds"),
        ("recovery_p95_milliseconds", "recoveryP95Milliseconds"),
    ):
        item = _either(value, snake, camel)
        if item is not None and not _nonnegative_number(item):
            raise AcceptanceSchemaError("integration_report_percentile_invalid")
    report_provider = _either(value, "provider_id", "providerID")
    if not isinstance(report_provider, str) or not report_provider:
        raise AcceptanceSchemaError("integration_report_provider_invalid")
    if provider_id is not None and report_provider != provider_id:
        raise AcceptanceSchemaError("integration_report_provider_invalid")
    if value.get("fake") is not fake:
        raise AcceptanceSchemaError("integration_report_fake_invalid")
    run_nonce = _optional_either(value, "run_nonce", "runNonce")
    if run_nonce is not None and (
        not isinstance(run_nonce, str)
        or re.fullmatch(r"[0-9a-f]{64}", run_nonce) is None
    ):
        raise AcceptanceSchemaError("integration_report_run_nonce_invalid")
    if expected_run_nonce is not None and run_nonce != expected_run_nonce:
        raise AcceptanceSchemaError("integration_report_run_nonce_invalid")
    timing_origin = _either(value, "timing_origin", "timingOrigin")
    if timing_origin != "swift_native":
        raise AcceptanceSchemaError("integration_report_timing_origin_invalid")
    launch_mode = _either(value, "launch_mode", "launchMode")
    runtime_validation_status = _either(
        value, "runtime_validation_status", "runtimeValidationStatus"
    )
    release_eligible = _either(value, "release_eligible", "releaseEligible")
    runtime_identity = (
        launch_mode,
        runtime_validation_status,
        release_eligible,
    )
    allowed_runtime_identities = (
        {("deterministic_fixture", "provisional_unvalidated", False)}
        if fake
        else {
            ("source_debug", "provisional_unvalidated", False),
            ("bundled_release", "final_validated", True),
        }
    )
    if runtime_identity not in allowed_runtime_identities:
        raise AcceptanceSchemaError("integration_report_runtime_identity_invalid")
    turn_count = _either(value, "turn_count", "turnCount")
    if turn_count != expected_requests:
        raise AcceptanceSchemaError("integration_report_turn_count_invalid")
    requests = value.get("requests")
    if not isinstance(requests, list) or len(requests) != expected_requests:
        raise AcceptanceSchemaError("integration_report_requests_invalid")
    fixture_manifest_sha256 = _optional_either(
        value, "fixture_manifest_sha256", "fixtureManifestSHA256"
    )
    if fixture_manifest_sha256 is not None and (
        not isinstance(fixture_manifest_sha256, str)
        or re.fullmatch(r"[0-9a-f]{64}", fixture_manifest_sha256) is None
    ):
        raise AcceptanceSchemaError("integration_report_fixture_manifest_hash_invalid")
    normalized = [validate_request(item, fake=fake) for item in requests]
    protocol_anomaly_counts = _optional_either(
        value, "protocol_anomaly_counts", "protocolAnomalyCounts"
    )
    if protocol_anomaly_counts is not None and (
        not isinstance(protocol_anomaly_counts, Mapping)
        or set(protocol_anomaly_counts) != _PROTOCOL_ANOMALY_KEYS
        or not all(
            _nonnegative_integer(item) for item in protocol_anomaly_counts.values()
        )
    ):
        raise AcceptanceSchemaError("integration_report_protocol_anomalies_invalid")
    if not fake and normalized:
        first_providers = normalized[0]["provider_ids"]
        first_models = normalized[0]["model_ids"]
        if any(
            item["provider_ids"] != first_providers
            or item["model_ids"] != first_models
            for item in normalized[1:]
        ):
            raise AcceptanceSchemaError("integration_report_runtime_identity_drift")
        if first_providers["llm"] != report_provider:
            raise AcceptanceSchemaError("integration_report_runtime_identity_invalid")
        if (expected_provider_ids is None) != (expected_model_ids is None):
            raise AcceptanceSchemaError("integration_report_runtime_identity_invalid")
        if expected_provider_ids is not None and expected_model_ids is not None and (
            first_providers != dict(expected_provider_ids)
            or first_models != dict(expected_model_ids)
        ):
            raise AcceptanceSchemaError("integration_report_runtime_identity_invalid")
    identifiers = [item["correlation_id"] for item in normalized]
    if len(set(identifiers)) != len(identifiers):
        raise AcceptanceSchemaError("integration_report_correlation_duplicate")
    return {
        "scenarios": scenarios,
        "warmup_repetitions": warmups,
        "measured_repetitions": measured,
        "measurements": measurements,
        "provider_id": report_provider,
        "fake": fake,
        "timing_origin": timing_origin,
        "launch_mode": launch_mode,
        "runtime_validation_status": runtime_validation_status,
        "release_eligible": release_eligible,
        "run_nonce": run_nonce,
        "turn_count": turn_count,
        "fixture_manifest_sha256": fixture_manifest_sha256,
        "requests": normalized,
        "protocol_anomaly_counts": (
            dict(protocol_anomaly_counts)
            if protocol_anomaly_counts is not None
            else None
        ),
    }


def validate_request(value: object, *, fake: bool) -> dict[str, Any]:
    if not isinstance(value, dict) or not set(value) <= _REQUEST_ALLOWED:
        raise AcceptanceSchemaError("integration_request_fields_invalid")
    normalized = {
        "correlation_id": _either(value, "correlation_id", "correlationID"),
        "last_valid_remote_sample_nanos": _either(
            value, "last_valid_remote_sample_nanos", "lastValidRemoteSampleNanos"
        ),
        "first_complete_speakable_sentence_nanos": _either(
            value,
            "first_complete_speakable_sentence_nanos",
            "firstCompleteSpeakableSentenceNanos",
        ),
        "timing_origin": _either(value, "timing_origin", "timingOrigin"),
        "stage_durations_ms": _either(
            value, "stage_durations_ms", "stageDurationsMilliseconds"
        ),
        "provider_ids": _either(value, "provider_ids", "providerIDs"),
        "model_ids": _either(value, "model_ids", "modelIDs"),
        "counts": value.get("counts"),
        "fake": value.get("fake"),
        "status": value.get("status"),
        "degraded": value.get("degraded"),
        "fabricated_citation_count": _either(
            value, "fabricated_citation_count", "fabricatedCitationCount"
        ),
        "scanner_finding_count": _either(
            value, "scanner_finding_count", "scannerFindingCount"
        ),
        "retrieval_query_sha256": _optional_either(
            value, "retrieval_query_sha256", "retrievalQuerySHA256"
        ),
        "retrieval_snapshot_sha256": _optional_either(
            value, "retrieval_snapshot_sha256", "retrievalSnapshotSHA256"
        ),
        "retrieval_dense_top_score": _optional_either(
            value, "retrieval_dense_top_score", "retrievalDenseTopScore"
        ),
        "retrieval_sparse_top_score": _optional_either(
            value, "retrieval_sparse_top_score", "retrievalSparseTopScore"
        ),
        "retrieval_gate_passed": _optional_either(
            value, "retrieval_gate_passed", "retrievalGatePassed"
        ),
    }
    identifier = normalized["correlation_id"]
    start = normalized["last_valid_remote_sample_nanos"]
    end = normalized["first_complete_speakable_sentence_nanos"]
    if not isinstance(identifier, str) or not identifier or len(identifier) > 128:
        raise AcceptanceSchemaError("integration_request_correlation_invalid")
    if not _nonnegative_integer(start) or not _nonnegative_integer(end) or end < start:
        raise AcceptanceSchemaError("integration_request_timing_invalid")
    if normalized["timing_origin"] != "swift_native":
        raise AcceptanceSchemaError("integration_request_timing_origin_invalid")
    if normalized["fake"] is not fake or not isinstance(normalized["degraded"], bool):
        raise AcceptanceSchemaError("integration_request_fake_or_degraded_invalid")
    if normalized["status"] not in {"complete", "failed", "cancelled"}:
        raise AcceptanceSchemaError("integration_request_status_invalid")
    _validate_numeric_map(
        normalized["stage_durations_ms"],
        "stage_durations_ms",
        allowed_keys=_REAL_STAGE_DURATION_KEYS if not fake else None,
    )
    _validate_string_map(normalized["provider_ids"], "provider_ids")
    _validate_string_map(normalized["model_ids"], "model_ids")
    if not fake and (
        set(normalized["provider_ids"]) != _REAL_PROVIDER_STAGES
        or set(normalized["model_ids"]) != _REAL_MODEL_STAGES
    ):
        raise AcceptanceSchemaError("integration_request_runtime_identity_invalid")
    _validate_count_map(
        normalized["counts"],
        allowed_keys=_REAL_COUNT_KEYS if not fake else None,
    )
    for name in ("fabricated_citation_count", "scanner_finding_count"):
        if not _nonnegative_integer(normalized[name]):
            raise AcceptanceSchemaError(f"integration_request_{name}_invalid")
    diagnostic = (
        normalized["retrieval_query_sha256"],
        normalized["retrieval_snapshot_sha256"],
        normalized["retrieval_dense_top_score"],
        normalized["retrieval_sparse_top_score"],
        normalized["retrieval_gate_passed"],
    )
    if any(item is not None for item in diagnostic):
        if (
            not isinstance(normalized["retrieval_query_sha256"], str)
            or re.fullmatch(
                r"[0-9a-f]{64}", normalized["retrieval_query_sha256"]
            )
            is None
            or not isinstance(normalized["retrieval_snapshot_sha256"], str)
            or re.fullmatch(
                r"[0-9a-f]{64}", normalized["retrieval_snapshot_sha256"]
            )
            is None
            or not isinstance(normalized["retrieval_gate_passed"], bool)
            or (
                normalized["retrieval_dense_top_score"] is not None
                and not _finite_number(normalized["retrieval_dense_top_score"])
            )
            or (
                normalized["retrieval_sparse_top_score"] is not None
                and not _finite_number(normalized["retrieval_sparse_top_score"])
            )
        ):
            raise AcceptanceSchemaError(
                "integration_request_retrieval_diagnostic_invalid"
            )
    normalized["correlation_id"] = hashlib.sha256(identifier.encode("utf-8")).hexdigest()
    return normalized


def _valid_measurement(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    allowed = {
        "readyMilliseconds",
        "ready_milliseconds",
        "recoveryMilliseconds",
        "recovery_milliseconds",
    }
    if not set(value) <= allowed:
        return False
    try:
        ready = _either(value, "ready_milliseconds", "readyMilliseconds")
        recovery = _either(value, "recovery_milliseconds", "recoveryMilliseconds")
    except AcceptanceSchemaError:
        return False
    return _nonnegative_number(ready) and _nonnegative_number(recovery)


def _validate_numeric_map(
    value: object,
    name: str,
    *,
    allowed_keys: set[str] | None = None,
) -> None:
    if not isinstance(value, Mapping) or not value:
        raise AcceptanceSchemaError(f"integration_request_{name}_invalid")
    for key, item in value.items():
        if (
            not isinstance(key, str)
            or not key
            or (allowed_keys is not None and key not in allowed_keys)
            or not _nonnegative_number(item)
        ):
            raise AcceptanceSchemaError(f"integration_request_{name}_invalid")


def _validate_string_map(value: object, name: str) -> None:
    if not isinstance(value, Mapping) or not value:
        raise AcceptanceSchemaError(f"integration_request_{name}_invalid")
    for key, item in value.items():
        if (
            not isinstance(key, str)
            or not key
            or _SENSITIVE_NAME.search(key)
            or not isinstance(item, str)
            or not item
            or len(item) > 256
        ):
            raise AcceptanceSchemaError(f"integration_request_{name}_invalid")


def _validate_count_map(
    value: object,
    *,
    allowed_keys: set[str] | None = None,
) -> None:
    if not isinstance(value, Mapping):
        raise AcceptanceSchemaError("integration_request_counts_invalid")
    required = _REAL_REQUIRED_COUNTS if allowed_keys is not None else _REQUIRED_COUNTS
    if not required <= set(value):
        raise AcceptanceSchemaError("integration_request_required_counts_missing")
    for key, item in value.items():
        if (
            not isinstance(key, str)
            or not key
            or (allowed_keys is not None and key not in allowed_keys)
            or (_SENSITIVE_NAME.search(key) and not key.casefold().endswith("_count"))
            or not _nonnegative_integer(item)
        ):
            raise AcceptanceSchemaError("integration_request_counts_invalid")


def _either(value: Mapping[str, Any], snake: str, camel: str) -> Any:
    if snake in value and camel in value:
        raise AcceptanceSchemaError("integration_report_duplicate_key_style")
    if snake in value:
        return value[snake]
    if camel in value:
        return value[camel]
    raise AcceptanceSchemaError(f"integration_report_field_missing:{snake}")


def _optional_either(value: Mapping[str, Any], snake: str, camel: str) -> Any:
    if snake not in value and camel not in value:
        return None
    return _either(value, snake, camel)


def _positive_integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _nonnegative_integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _nonnegative_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and float(value) >= 0
    )


def _finite_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


__all__ = [
    "AcceptanceSchemaError",
    "validate_integration_report",
    "validate_request",
]
