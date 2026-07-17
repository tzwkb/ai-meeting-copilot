import hashlib
import json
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
    "license",
}
_DOWNLOADABLE_REQUIRED = _DOWNLOADABLE_FIELDS - {"tokenizer_revision", "wheel_sha256"}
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
    "selected-artifact.json": {"schema_version", "artifacts"},
}
_SENSITIVE_KEYS = re.compile(
    r"(^|_)(api_?key|secret|password|credential|transcript_text|audio_path|"
    r"knowledge_text|source_text|question_text|suggestion_text)($|_)",
    re.IGNORECASE,
)
_ABSOLUTE_USER_PATH = re.compile(r"(?:/Users/|/home/|[A-Za-z]:\\Users\\)")
_SECRET_VALUE = re.compile(
    r"(?:\bsk-[A-Za-z0-9_-]{8,}|\bAKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)
_CONTENT_CANARY = re.compile(
    r"(?:TRANSCRIPT|AUDIO|KNOWLEDGE|SUGGESTION)[\s_-]?CANARY", re.IGNORECASE
)
_CONTENT_PATH = re.compile(r"(?:^|[/\\])[^/\\]+\.(?:wav|m4a|mp3|pcm|md|markdown)$", re.IGNORECASE)
_CANDIDATE_FIELDS = {
    "name",
    "timings",
    "quality_metrics",
    "resource_metrics",
    "failing_sample_ids",
}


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


def _validate_downloadable(entry: dict[str, Any]) -> tuple[str, list[str]]:
    fields = set(entry)
    missing = _DOWNLOADABLE_REQUIRED - fields
    if missing:
        raise ValueError(f"downloadable artifact missing required fields: {sorted(missing)}")
    unknown = fields - _DOWNLOADABLE_FIELDS
    if unknown:
        raise ValueError(f"downloadable artifact has unknown fields: {sorted(unknown)}")
    if entry["provenance_type"] not in {"model_data", "runtime_code"}:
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
    paths: list[str] = []
    for file in files:
        if not isinstance(file, dict) or set(file) != {"path", "size", "sha256"}:
            raise ValueError("artifact file has unknown or missing fields")
        paths.append(_validate_relative_path(file["path"]))
        if (
            not isinstance(file["size"], int)
            or isinstance(file["size"], bool)
            or file["size"] < 0
            or not _is_sha256(file["sha256"])
        ):
            raise ValueError("invalid artifact file size or hash")
    wheel_hashes = entry.get("wheel_sha256", [])
    if not isinstance(wheel_hashes, list) or not all(_is_sha256(item) for item in wheel_hashes):
        raise ValueError("wheel hashes must be SHA-256 values")
    tokenizer = entry.get("tokenizer_revision")
    if tokenizer is not None and (not isinstance(tokenizer, str) or not tokenizer):
        raise ValueError("tokenizer revision must be non-empty")
    _validate_license(entry["license"])
    return str(distribution["sha256"]), paths


def _validate_source(entry: dict[str, Any]) -> list[str]:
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
    paths: list[str] = []
    for source in source_paths:
        if not isinstance(source, dict) or set(source) != {"path", "sha256"}:
            raise ValueError("source path has unknown or missing fields")
        paths.append(_validate_relative_path(source["path"]))
        if not _is_sha256(source["sha256"]):
            raise ValueError("source file hash must be SHA-256")
    _validate_license(entry["license"])
    return paths


def validate_selected_artifact(
    value: object, *, selected_members: set[str] | None = None
) -> None:
    if not isinstance(value, dict) or set(value) != {"schema_version", "artifacts"}:
        raise ValueError("selected artifact manifest has unknown or missing fields")
    if value["schema_version"] != 1 or not isinstance(value["artifacts"], list):
        raise ValueError("invalid selected artifact schema version or artifacts")
    if not value["artifacts"]:
        raise ValueError("selected artifact manifest requires at least one artifact")
    accounted: set[str] = set()
    zip_roles: dict[str, str] = {}
    logical_ids: set[str] = set()
    for raw_entry in value["artifacts"]:
        if not isinstance(raw_entry, dict):
            raise ValueError("artifact entry must be an object")
        role = raw_entry.get("provenance_type")
        if role in {"model_data", "runtime_code"}:
            zip_hash, paths = _validate_downloadable(raw_entry)
            prior_role = zip_roles.setdefault(zip_hash, role)
            if prior_role != role:
                raise ValueError("distribution ZIP has mixed provenance roles")
            logical_id = raw_entry["logical_artifact_id"]
        elif role == "bundled_project_source":
            paths = _validate_source(raw_entry)
            logical_id = raw_entry["logical_component_id"]
        else:
            raise ValueError("unknown artifact provenance type")
        if logical_id in logical_ids:
            raise ValueError("duplicate logical artifact ID")
        logical_ids.add(logical_id)
        for path in paths:
            if path in accounted:
                raise ValueError(f"duplicate selected member: {path}")
            accounted.add(path)
    if selected_members is not None and accounted != selected_members:
        missing = sorted(selected_members - accounted)
        extra = sorted(accounted - selected_members)
        raise ValueError(f"unaccounted selected members: missing={missing}, extra={extra}")


def artifact_manifest_sha256(value: object) -> str:
    validate_selected_artifact(value)
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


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
        if _ABSOLUTE_USER_PATH.search(value):
            raise SensitiveArtifactError(f"absolute workstation path at {location}")
        if _SECRET_VALUE.search(value):
            raise SensitiveArtifactError(f"secret value at {location}")
        if _CONTENT_CANARY.search(value):
            raise SensitiveArtifactError(f"meeting-content canary at {location}")
        if _CONTENT_PATH.search(value):
            raise SensitiveArtifactError(f"content-bearing path at {location}")


def scan_sensitive_artifacts(paths: list[Path]) -> None:
    for path in paths:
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
        if path.name == "metrics.json":
            candidates = value.get("candidates")
            if not isinstance(candidates, list):
                raise SensitiveArtifactError("metrics candidates must be an array")
            for candidate in candidates:
                if isinstance(candidate, dict):
                    candidate_unknown = set(candidate) - _CANDIDATE_FIELDS
                    if candidate_unknown:
                        raise SensitiveArtifactError(
                            f"unknown candidate fields: {sorted(candidate_unknown)}"
                        )
                elif not isinstance(candidate, str):
                    raise SensitiveArtifactError("invalid candidate entry")
        _walk_sensitive(value, path.name)
