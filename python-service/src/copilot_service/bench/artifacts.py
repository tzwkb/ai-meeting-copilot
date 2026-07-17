import hashlib
import json
import math
import re
from pathlib import Path, PurePosixPath
from typing import Any

_SHA256 = re.compile(r"[0-9a-f]{64}")
_DOWNLOADABLE_FIELDS = {
    "provenance_type",
    "logical_artifact_id",
    "source_revision",
    "export_recipe_sha256",
    "distribution_zip",
    "files",
    "tokenizer_revision",
    "wheel_sha256",
    "compatibility_attestation",
    "license",
}
_DOWNLOADABLE_REQUIRED = _DOWNLOADABLE_FIELDS - {
    "tokenizer_revision",
    "wheel_sha256",
    "compatibility_attestation",
}
_SOURCE_FIELDS = {
    "provenance_type",
    "logical_component_id",
    "source_revision",
    "source_paths",
    "license",
}
_KNOWN_TOP_LEVEL_FIELDS = {
    "environment.json": {
        "protocol_version",
        "stage",
        "started_at_utc",
        "os",
        "os_build",
        "chip",
        "model_revisions",
        "fixture_manifest_sha256",
        "warmup_count",
        "run_count",
    },
    "metrics.json": {
        "protocol_version",
        "stage",
        "timings",
        "quality_metrics",
        "resource_metrics",
        "failing_sample_ids",
        "evaluated_sample_ids",
        "candidates",
    },
    "gate.json": {
        "protocol_version",
        "stage",
        "status",
        "winner",
        "reasons",
        "fixture_manifest_sha256",
        "selected_configuration",
    },
    "selected-artifact.json": {
        "schema_version",
        "artifacts",
        "selected_members",
        "trusted_inventory_sha256",
    },
}
_SENSITIVE_KEYS = re.compile(
    r"(^|_)(api_?key|secret|password|credential|transcript_text|audio_path|"
    r"knowledge_text|source_text|question_text|suggestion_text)($|_)",
    re.IGNORECASE,
)
_ABSOLUTE_WORKSTATION_PATH = re.compile(
    r"(?:^|[\s\"'=])(?:/[A-Za-z0-9._-]|[A-Za-z]:[\\/]|\\\\[A-Za-z0-9._-])"
)
_SECRET_VALUE = re.compile(
    r"(?:\bsk-[A-Za-z0-9_-]{8,}|\bgh[pousr]_[A-Za-z0-9]{20,}|"
    r"\bglpat-[A-Za-z0-9_-]{20,}|\bAKIA[0-9A-Z]{16}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)
_CONTENT_CANARY = re.compile(
    r"(?:TRANSCRIPT|AUDIO|KNOWLEDGE|SUGGESTION)[\s_-]?CANARY", re.IGNORECASE
)
_CONTENT_PATH = re.compile(r"(?:^|[/\\])[^/\\]+\.(?:wav|m4a|mp3|pcm|md|markdown)$", re.IGNORECASE)
_NATIVE_CODE_MEMBER = re.compile(
    r"(?:\.dylib|\.so(?:\.\d+)*|\.dll|\.pyd|\.exe)$", re.IGNORECASE
)
_CANDIDATE_FIELDS = {
    "name",
    "timings",
    "quality_metrics",
    "resource_metrics",
    "failing_sample_ids",
}
_PERCENTILE_FIELDS = {"p50", "p95", "p99"}
_OPAQUE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_REASONS = {
    "artifact_invalid",
    "fixture_blocked",
    "incomplete_selected_members",
    "no_candidate_passed_hard_gates",
    "privacy_scan_failed",
    "stage_unavailable",
    "unmapped_gold",
}
_CONFIGURATION_FIELDS = {
    "asr": {
        "provider",
        "model_id",
        "revision",
        "runtime_variant",
        "first_usable_partial_p95_ms",
        "endpoint_silence_ms",
        "minimum_speech_ms",
        "confidence_threshold",
        "reset_policy",
    },
    "retrieval": {
        "provider",
        "model_id",
        "revision",
        "dense_dimension",
        "tokenizer_revision",
        "document_normalization_schema_id",
        "chunk_schema_id",
        "sparse_encoder",
        "sparse_schema_version",
        "evidence_threshold",
    },
    "vector-store": {"provider", "index_schema_version"},
}
_CONFIGURATION_REQUIRED = _CONFIGURATION_FIELDS


class SensitiveArtifactError(ValueError):
    pass


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _validate_relative_path(value: object) -> str:
    if not isinstance(value, str) or not value or "\\" in value or value.startswith("/"):
        raise ValueError("artifact member must be a safe relative path")
    path = PurePosixPath(value)
    if any(part in {"", ".", ".."} for part in path.parts) or str(path) != value:
        raise ValueError("artifact member must be a safe relative path")
    return value


def _validate_license(value: object) -> None:
    if not isinstance(value, dict) or set(value) != {"id", "text_sha256", "url"}:
        raise ValueError("license has unknown or missing fields")
    if not isinstance(value["id"], str) or not value["id"]:
        raise ValueError("license ID is required")
    if not _is_sha256(value["text_sha256"]):
        raise ValueError("license text hash must be SHA-256")
    if not isinstance(value["url"], str) or not value["url"].startswith("https://"):
        raise ValueError("license URL must be canonical HTTPS")


def _validate_revision(value: object) -> None:
    if (
        not isinstance(value, str)
        or not value
        or value.casefold() in {"main", "master", "latest"}
    ):
        raise ValueError("immutable source revision is required")


def _validate_downloadable(entry: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    fields = set(entry)
    missing = _DOWNLOADABLE_REQUIRED - fields
    if missing:
        raise ValueError(f"downloadable artifact missing required fields: {sorted(missing)}")
    unknown = fields - _DOWNLOADABLE_FIELDS
    if unknown:
        raise ValueError(f"downloadable artifact has unknown fields: {sorted(unknown)}")
    if not isinstance(entry["provenance_type"], str) or entry["provenance_type"] not in {
        "model_data",
        "runtime_code",
    }:
        raise ValueError("invalid downloadable provenance type")
    if not isinstance(entry["logical_artifact_id"], str) or not entry["logical_artifact_id"]:
        raise ValueError("logical artifact ID is required")
    _validate_revision(entry["source_revision"])
    if not _is_sha256(entry["export_recipe_sha256"]):
        raise ValueError("export recipe hash must be SHA-256")
    distribution = entry["distribution_zip"]
    if (
        not isinstance(distribution, dict)
        or set(distribution) != {"size", "sha256"}
        or not isinstance(distribution["size"], int)
        or isinstance(distribution["size"], bool)
        or distribution["size"] <= 0
        or not _is_sha256(distribution["sha256"])
    ):
        raise ValueError("invalid distribution ZIP provenance")
    files = entry["files"]
    if not isinstance(files, list) or not files:
        raise ValueError("downloadable artifact must list extracted files")
    validated_files: list[dict[str, Any]] = []
    for file in files:
        if not isinstance(file, dict) or set(file) != {"path", "size", "sha256"}:
            raise ValueError("artifact file has unknown or missing fields")
        path = _validate_relative_path(file["path"])
        if entry["provenance_type"] == "model_data" and _NATIVE_CODE_MEMBER.search(path):
            raise ValueError("model_data artifact cannot contain native code members")
        if (
            not isinstance(file["size"], int)
            or isinstance(file["size"], bool)
            or file["size"] < 0
            or not _is_sha256(file["sha256"])
        ):
            raise ValueError("invalid artifact file size or hash")
        validated_files.append(file)
    wheel_hashes = entry.get("wheel_sha256", [])
    if not isinstance(wheel_hashes, list) or not all(_is_sha256(item) for item in wheel_hashes):
        raise ValueError("wheel hashes must be SHA-256 values")
    tokenizer = entry.get("tokenizer_revision")
    if tokenizer is not None and (not isinstance(tokenizer, str) or not tokenizer):
        raise ValueError("tokenizer revision must be non-empty")
    compatibility = entry.get("compatibility_attestation")
    if compatibility is not None:
        if entry["provenance_type"] != "model_data":
            raise ValueError("compatibility attestation is valid only for model_data")
        if not isinstance(compatibility, dict) or set(compatibility) != {
            "sha256",
            "os_version",
            "os_build",
            "input_artifact_sha256",
            "compile_status",
            "load_status",
            "inference_status",
            "output_schema_sha256",
        }:
            raise ValueError("compatibility attestation has unknown or missing fields")
        if not all(
            _is_sha256(compatibility[field])
            for field in ("sha256", "input_artifact_sha256", "output_schema_sha256")
        ):
            raise ValueError("compatibility attestation hashes must be SHA-256")
        if compatibility["input_artifact_sha256"] != distribution["sha256"]:
            raise ValueError("compatibility attestation does not bind the artifact ZIP")
        if (
            not isinstance(compatibility["os_version"], str)
            or re.fullmatch(r"14\.2\.\d+", compatibility["os_version"]) is None
            or
            not isinstance(compatibility["os_build"], str)
            or _OPAQUE_ID.fullmatch(compatibility["os_build"]) is None
        ):
            raise ValueError("compatibility attestation must come from macOS 14.2.x")
        if any(
            compatibility[field] != "passed"
            for field in ("compile_status", "load_status", "inference_status")
        ):
            raise ValueError("compatibility attestation did not pass every probe")
    _validate_license(entry["license"])
    return str(distribution["sha256"]), validated_files


def _validate_source(entry: dict[str, Any]) -> list[dict[str, Any]]:
    fields = set(entry)
    missing = _SOURCE_FIELDS - fields
    if missing:
        raise ValueError(f"bundled source missing required fields: {sorted(missing)}")
    unknown = fields - _SOURCE_FIELDS
    if unknown:
        raise ValueError(f"bundled source has unknown fields: {sorted(unknown)}")
    if not isinstance(entry["logical_component_id"], str) or not entry["logical_component_id"]:
        raise ValueError("logical component ID is required")
    _validate_revision(entry["source_revision"])
    source_paths = entry["source_paths"]
    if not isinstance(source_paths, list) or not source_paths:
        raise ValueError("bundled source must list repository files")
    validated_sources: list[dict[str, Any]] = []
    for source in source_paths:
        if not isinstance(source, dict) or set(source) != {"path", "sha256"}:
            raise ValueError("source path has unknown or missing fields")
        _validate_relative_path(source["path"])
        if not _is_sha256(source["sha256"]):
            raise ValueError("source file hash must be SHA-256")
        validated_sources.append(source)
    _validate_license(entry["license"])
    return validated_sources


def validate_selected_artifact(value: object) -> None:
    base_fields = {
        "schema_version",
        "artifacts",
        "selected_members",
    }
    if not isinstance(value, dict):
        raise ValueError("selected artifact manifest has unknown or missing fields")
    manifest_fields = frozenset(value)
    if manifest_fields not in {
        frozenset(base_fields),
        frozenset({*base_fields, "trusted_inventory_sha256"}),
    }:
        raise ValueError("selected artifact manifest has unknown or missing fields")
    if "trusted_inventory_sha256" in value and not _is_sha256(
        value["trusted_inventory_sha256"]
    ):
        raise ValueError("trusted inventory hash must be SHA-256")
    if (
        not isinstance(value["schema_version"], int)
        or isinstance(value["schema_version"], bool)
        or value["schema_version"] != 1
        or not isinstance(value["artifacts"], list)
    ):
        raise ValueError("invalid selected artifact schema version or artifacts")
    if not value["artifacts"]:
        raise ValueError("selected artifact manifest requires at least one artifact")
    expected_members: dict[str, dict[str, Any]] = {}
    zip_roles: dict[str, str] = {}
    logical_ids: set[str] = set()
    for raw_entry in value["artifacts"]:
        if not isinstance(raw_entry, dict):
            raise ValueError("artifact entry must be an object")
        role = raw_entry.get("provenance_type")
        if not isinstance(role, str):
            raise ValueError("unknown artifact provenance type")
        if role in {"model_data", "runtime_code"}:
            zip_hash, members = _validate_downloadable(raw_entry)
            prior_role = zip_roles.setdefault(zip_hash, role)
            if prior_role != role:
                raise ValueError("distribution ZIP has mixed provenance roles")
            logical_id = raw_entry["logical_artifact_id"]
        elif role == "bundled_project_source":
            members = _validate_source(raw_entry)
            logical_id = raw_entry["logical_component_id"]
        else:
            raise ValueError("unknown artifact provenance type")
        if logical_id in logical_ids:
            raise ValueError("duplicate logical artifact ID")
        logical_ids.add(logical_id)
        for member in members:
            path = member["path"]
            if path in expected_members:
                raise ValueError(f"duplicate selected member: {path}")
            expected = {
                "path": path,
                "sha256": member["sha256"],
                "provenance_type": role,
                "artifact_id": logical_id,
            }
            if role in {"model_data", "runtime_code"}:
                expected.update(
                    size=member["size"], distribution_zip_sha256=zip_hash
                )
            expected_members[path] = expected

    selected_members = value["selected_members"]
    if not isinstance(selected_members, list) or not selected_members:
        raise ValueError("selected member manifest requires at least one member")
    actual_members: dict[str, dict[str, Any]] = {}
    for raw_member in selected_members:
        if not isinstance(raw_member, dict):
            raise ValueError("selected member manifest entry must be an object")
        role = raw_member.get("provenance_type")
        if not isinstance(role, str):
            raise ValueError("selected member manifest has unknown provenance role")
        if role in {"model_data", "runtime_code"}:
            fields = {
                "path",
                "size",
                "sha256",
                "provenance_type",
                "artifact_id",
                "distribution_zip_sha256",
            }
        elif role == "bundled_project_source":
            fields = {"path", "sha256", "provenance_type", "artifact_id"}
        else:
            raise ValueError("selected member manifest has unknown provenance role")
        if set(raw_member) != fields:
            raise ValueError("selected member manifest has unknown or missing fields")
        path = _validate_relative_path(raw_member["path"])
        if path in actual_members:
            raise ValueError(f"duplicate selected member manifest path: {path}")
        if not _is_sha256(raw_member["sha256"]):
            raise ValueError("selected member manifest hash must be SHA-256")
        if not isinstance(raw_member["artifact_id"], str) or not raw_member["artifact_id"]:
            raise ValueError("selected member manifest artifact ID is required")
        if role in {"model_data", "runtime_code"}:
            size = raw_member["size"]
            if not isinstance(size, int) or isinstance(size, bool) or size < 0:
                raise ValueError("selected member manifest size is invalid")
            if not _is_sha256(raw_member["distribution_zip_sha256"]):
                raise ValueError("selected member distribution hash must be SHA-256")
        actual_members[path] = raw_member
    if actual_members != expected_members:
        missing = sorted(set(expected_members) - set(actual_members))
        extra = sorted(set(actual_members) - set(expected_members))
        mismatched = sorted(
            path
            for path in set(actual_members) & set(expected_members)
            if actual_members[path] != expected_members[path]
        )
        raise ValueError(
            "unaccounted selected members; selected member manifest mismatch: "
            f"missing={missing}, extra={extra}, mismatched={mismatched}"
        )


def artifact_manifest_sha256(value: object) -> str:
    validate_selected_artifact(value)
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _is_nonnegative_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and value >= 0
    )


def _validate_opaque_ids(value: object, location: str) -> set[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and _OPAQUE_ID.fullmatch(item) is not None for item in value
    ):
        raise SensitiveArtifactError(f"{location} must contain opaque IDs")
    ids = set(value)
    if len(ids) != len(value):
        raise SensitiveArtifactError(f"{location} contains duplicate IDs")
    return ids


def _validate_metric_map(value: object, location: str) -> None:
    if not isinstance(value, dict) or not all(
        isinstance(key, str) and _OPAQUE_ID.fullmatch(key) and _is_nonnegative_number(metric)
        for key, metric in value.items()
    ):
        raise SensitiveArtifactError(f"invalid numeric metric map at {location}")


def _validate_timings(value: object, location: str, *, allow_empty: bool = False) -> None:
    if not isinstance(value, dict) or (not value and not allow_empty):
        raise SensitiveArtifactError(f"invalid timings at {location}")
    for name, percentiles in value.items():
        if not isinstance(name, str) or _OPAQUE_ID.fullmatch(name) is None:
            raise SensitiveArtifactError(f"invalid timing name at {location}")
        if not isinstance(percentiles, dict) or set(percentiles) != _PERCENTILE_FIELDS:
            raise SensitiveArtifactError(f"unknown or missing percentile fields at {location}.{name}")
        if not all(_is_nonnegative_number(item) for item in percentiles.values()):
            raise SensitiveArtifactError(f"invalid percentile at {location}.{name}")


def _validate_environment_structure(value: dict[str, Any]) -> None:
    if value.get("protocol_version") != 1 or isinstance(value.get("protocol_version"), bool):
        raise SensitiveArtifactError("invalid environment protocol version")
    stage = value.get("stage")
    if not isinstance(stage, str) or stage not in _CONFIGURATION_FIELDS:
        raise SensitiveArtifactError("invalid environment stage")
    if not _is_sha256(value.get("fixture_manifest_sha256")):
        raise SensitiveArtifactError("invalid fixture manifest hash")
    for field in ("warmup_count", "run_count"):
        item = value.get(field)
        if not isinstance(item, int) or isinstance(item, bool) or item < 0:
            raise SensitiveArtifactError(f"invalid environment {field}")
    revisions = value.get("model_revisions")
    if not isinstance(revisions, dict) or not revisions:
        raise SensitiveArtifactError("environment model revisions are required")
    try:
        for key, revision in revisions.items():
            if not isinstance(key, str) or _OPAQUE_ID.fullmatch(key) is None:
                raise ValueError("invalid model revision key")
            _validate_revision(revision)
    except ValueError as error:
        raise SensitiveArtifactError(str(error)) from error
    for field in ("started_at_utc", "os", "os_build", "chip"):
        if not isinstance(value.get(field), str) or not value[field]:
            raise SensitiveArtifactError(f"invalid environment {field}")


def _validate_metrics_structure(value: dict[str, Any]) -> None:
    if value.get("protocol_version") != 1 or isinstance(value.get("protocol_version"), bool):
        raise SensitiveArtifactError("invalid metrics protocol version")
    stage = value.get("stage")
    if not isinstance(stage, str) or stage not in _CONFIGURATION_FIELDS:
        raise SensitiveArtifactError("invalid metrics stage")
    _validate_timings(value.get("timings"), "metrics.timings")
    _validate_metric_map(value.get("quality_metrics"), "metrics.quality_metrics")
    _validate_metric_map(value.get("resource_metrics"), "metrics.resource_metrics")
    evaluated = _validate_opaque_ids(value.get("evaluated_sample_ids"), "evaluated_sample_ids")
    failing = _validate_opaque_ids(value.get("failing_sample_ids"), "failing_sample_ids")
    if not failing <= evaluated:
        raise SensitiveArtifactError("failing sample IDs were not evaluated")
    candidates = value.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise SensitiveArtifactError("metrics candidates must be a non-empty array")
    candidate_names: set[str] = set()
    for index, candidate in enumerate(candidates):
        if not isinstance(candidate, dict):
            raise SensitiveArtifactError("invalid candidate entry")
        candidate_unknown = set(candidate) - _CANDIDATE_FIELDS
        candidate_missing = _CANDIDATE_FIELDS - set(candidate)
        if candidate_unknown:
            raise SensitiveArtifactError(
                f"unknown candidate fields: {sorted(candidate_unknown)}"
            )
        if candidate_missing:
            raise SensitiveArtifactError(
                f"missing candidate fields: {sorted(candidate_missing)}"
            )
        name = candidate["name"]
        if not isinstance(name, str) or _OPAQUE_ID.fullmatch(name) is None:
            raise SensitiveArtifactError("candidate name must be an opaque ID")
        if name in candidate_names:
            raise SensitiveArtifactError("duplicate candidate name")
        candidate_names.add(name)
        location = f"metrics.candidates[{index}]"
        _validate_timings(candidate["timings"], f"{location}.timings", allow_empty=True)
        _validate_metric_map(candidate["quality_metrics"], f"{location}.quality_metrics")
        _validate_metric_map(candidate["resource_metrics"], f"{location}.resource_metrics")
        candidate_failing = _validate_opaque_ids(
            candidate["failing_sample_ids"], f"{location}.failing_sample_ids"
        )
        if not candidate_failing <= evaluated:
            raise SensitiveArtifactError("candidate failing sample IDs were not evaluated")


def _validate_gate_structure(value: dict[str, Any]) -> None:
    if value.get("protocol_version") != 1 or isinstance(value.get("protocol_version"), bool):
        raise SensitiveArtifactError("invalid gate protocol version")
    stage = value.get("stage")
    if not isinstance(stage, str) or stage not in _CONFIGURATION_FIELDS:
        raise SensitiveArtifactError("invalid gate stage")
    if not _is_sha256(value.get("fixture_manifest_sha256")):
        raise SensitiveArtifactError("invalid fixture manifest hash")
    selected = value.get("status") == "selected"
    expected_blocked = {
        "asr": "blocked_local_asr",
        "retrieval": "blocked_retrieval",
        "vector-store": "blocked_vector_store",
    }[stage]
    if not isinstance(value.get("status"), str) or value.get("status") not in {
        "selected",
        expected_blocked,
    }:
        raise SensitiveArtifactError("gate status does not match stage")
    reasons = value.get("reasons")
    if not isinstance(reasons, list) or not all(
        isinstance(reason, str) and reason in _REASONS for reason in reasons
    ):
        raise SensitiveArtifactError("unknown gate reason")
    if len(set(reasons)) != len(reasons):
        raise SensitiveArtifactError("duplicate gate reason")
    winner = value.get("winner")
    if selected:
        if not isinstance(winner, str) or _OPAQUE_ID.fullmatch(winner) is None or reasons:
            raise SensitiveArtifactError("selected gate requires an opaque winner and no reasons")
    elif winner is not None or not reasons:
        raise SensitiveArtifactError("blocked gate requires no winner and reasons")
    configuration = value.get("selected_configuration")
    if not isinstance(configuration, dict):
        raise SensitiveArtifactError("selected configuration must be an object")
    expected_fields = _CONFIGURATION_FIELDS[stage]
    if selected and (
        not _CONFIGURATION_REQUIRED[stage] <= set(configuration)
        or not set(configuration) <= expected_fields
    ):
        raise SensitiveArtifactError("selected configuration has unknown or missing fields")
    if not selected and configuration:
        raise SensitiveArtifactError("blocked gate configuration must be empty")


def _walk_sensitive(value: object, location: str) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if _SENSITIVE_KEYS.search(str(key)):
                raise SensitiveArtifactError(f"sensitive key at {location}.{key}")
            _walk_sensitive(child, f"{location}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _walk_sensitive(child, f"{location}[{index}]")
    elif isinstance(value, str):
        if _ABSOLUTE_WORKSTATION_PATH.search(value):
            raise SensitiveArtifactError(f"absolute workstation path at {location}")
        if _SECRET_VALUE.search(value):
            raise SensitiveArtifactError(f"secret value at {location}")
        if _CONTENT_CANARY.search(value):
            raise SensitiveArtifactError(f"meeting-content canary at {location}")
        if _CONTENT_PATH.search(value):
            raise SensitiveArtifactError(f"content-bearing path at {location}")


def scan_sensitive_artifacts(paths: list[Path]) -> None:
    for path in paths:
        if path.name == "report.md":
            try:
                report = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as error:
                raise SensitiveArtifactError(f"cannot scan report {path}: {error}") from error
            _walk_sensitive(report, path.name)
            continue
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise SensitiveArtifactError(f"cannot scan JSON artifact {path}: {error}") from error
        if not isinstance(value, dict):
            raise SensitiveArtifactError(f"artifact must be a JSON object: {path}")
        for key in value:
            if _SENSITIVE_KEYS.search(key):
                raise SensitiveArtifactError(f"sensitive key at {path.name}.{key}")
        allowed = _KNOWN_TOP_LEVEL_FIELDS.get(path.name)
        if allowed is None:
            raise SensitiveArtifactError(f"unknown artifact type: {path.name}")
        unknown = set(value) - allowed
        if unknown:
            raise SensitiveArtifactError(f"unknown fields in {path.name}: {sorted(unknown)}")
        if path.name == "selected-artifact.json":
            try:
                validate_selected_artifact(value)
            except ValueError as error:
                raise SensitiveArtifactError(str(error)) from error
        if path.name == "environment.json":
            _validate_environment_structure(value)
        elif path.name == "metrics.json":
            _validate_metrics_structure(value)
        elif path.name == "gate.json":
            _validate_gate_structure(value)
        _walk_sensitive(value, path.name)
