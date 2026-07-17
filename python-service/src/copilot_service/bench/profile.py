import argparse
import json
import math
import os
import tempfile
from pathlib import Path
from typing import Any

from copilot_service.bench.artifacts import artifact_manifest_sha256, scan_sensitive_artifacts
from copilot_service.bench.json_safety import ensure_finite_json, strict_json_loads
from copilot_service.bench.report import compute_baseline_sha256, validate_decision
from copilot_service.bench.schema_validation import validate_config_document

_STAGES = ("asr", "retrieval", "vector-store")
_BASELINE_FILES = {"environment.json", "metrics.json", "gate.json", "selected-artifact.json"}
_ASR_FIELDS = {
    "provider",
    "model_id",
    "revision",
    "runtime_variant",
    "first_usable_partial_p95_ms",
    "endpoint_silence_ms",
    "minimum_speech_ms",
    "confidence_threshold",
    "reset_policy",
}
_RETRIEVAL_FIELDS = {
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
}
_VECTOR_FIELDS = {"provider", "index_schema_version"}


class ProfileFinalizationError(ValueError):
    pass


def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = strict_json_loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise ProfileFinalizationError(f"cannot read {path}: {error}") from error
    if not isinstance(value, dict):
        raise ProfileFinalizationError(f"expected JSON object: {path}")
    return value


def _validate_revision(value: object, field: str) -> None:
    if not isinstance(value, str) or not value or value.lower() in {"main", "master", "latest"}:
        raise ProfileFinalizationError(f"{field} must be an immutable full revision")


def _finite_number(value: object, *, minimum: float = 0.0, maximum: float | None = None) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    number = float(value)
    return math.isfinite(number) and number >= minimum and (maximum is None or number <= maximum)


def _validate_configuration(stage: str, value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProfileFinalizationError(f"{stage} selected configuration must be an object")
    expected = {"asr": _ASR_FIELDS, "retrieval": _RETRIEVAL_FIELDS, "vector-store": _VECTOR_FIELDS}[
        stage
    ]
    if set(value) != expected:
        raise ProfileFinalizationError(f"{stage} selected configuration fields do not match schema")
    if not isinstance(value["provider"], str) or not value["provider"]:
        raise ProfileFinalizationError(f"{stage} provider is required")
    if stage == "asr":
        _validate_revision(value["revision"], "ASR revision")
        if not all(isinstance(value[field], str) and value[field] for field in ("model_id", "runtime_variant", "reset_policy")):
            raise ProfileFinalizationError("ASR string fields are required")
        if not _finite_number(value["first_usable_partial_p95_ms"]):
            raise ProfileFinalizationError("invalid ASR partial latency")
        if not _finite_number(value["endpoint_silence_ms"]):
            raise ProfileFinalizationError("invalid endpoint silence")
        if not _finite_number(value["minimum_speech_ms"]):
            raise ProfileFinalizationError("invalid minimum speech")
        if not _finite_number(value["confidence_threshold"], maximum=1.0):
            raise ProfileFinalizationError("invalid confidence threshold")
    elif stage == "retrieval":
        _validate_revision(value["revision"], "embedding revision")
        _validate_revision(value["tokenizer_revision"], "tokenizer revision")
        for field in ("model_id", "chunk_schema_id", "sparse_encoder"):
            if not isinstance(value[field], str) or not value[field]:
                raise ProfileFinalizationError(f"retrieval {field} is required")
        if value["document_normalization_schema_id"] != "normalized-document-v1":
            raise ProfileFinalizationError("unknown document normalization schema")
        for field in ("dense_dimension", "sparse_schema_version"):
            if not isinstance(value[field], int) or isinstance(value[field], bool) or value[field] <= 0:
                raise ProfileFinalizationError(f"invalid retrieval {field}")
        if not _finite_number(value["evidence_threshold"], maximum=1.0):
            raise ProfileFinalizationError("invalid evidence threshold")
    else:
        if value["provider"] not in {"qdrant-client-local", "qdrant-edge-py"}:
            raise ProfileFinalizationError("invalid VectorStore provider")
        if (
            not isinstance(value["index_schema_version"], int)
            or isinstance(value["index_schema_version"], bool)
            or value["index_schema_version"] <= 0
        ):
            raise ProfileFinalizationError("invalid index schema version")
    return value


def _verify_baseline(
    project_root: Path, expected_stage: str, decision: dict[str, Any]
) -> dict[str, Any]:
    baseline = project_root / "benchmarks/baselines" / decision["baseline_id"]
    if not baseline.is_dir():
        raise ProfileFinalizationError(f"{expected_stage} baseline must contain exactly four files")
    entries = list(baseline.iterdir())
    if {path.name for path in entries} != _BASELINE_FILES or not all(
        path.is_file() and not path.is_symlink() for path in entries
    ):
        raise ProfileFinalizationError(f"{expected_stage} baseline must contain exactly four files")
    paths = [baseline / name for name in sorted(_BASELINE_FILES)]
    try:
        scan_sensitive_artifacts(paths)
    except ValueError as error:
        raise ProfileFinalizationError(f"{expected_stage} baseline scan failed: {error}") from error
    environment = _load_json(baseline / "environment.json")
    metrics = _load_json(baseline / "metrics.json")
    gate = _load_json(baseline / "gate.json")
    selected = _load_json(baseline / "selected-artifact.json")
    if environment.get("stage") != expected_stage or gate.get("stage") != expected_stage:
        raise ProfileFinalizationError(f"{expected_stage} baseline stage mismatch")
    if metrics.get("stage") != expected_stage:
        raise ProfileFinalizationError(f"{expected_stage} metrics stage mismatch")
    if environment.get("protocol_version") != decision["protocol_version"] or gate.get(
        "protocol_version"
    ) != decision["protocol_version"]:
        raise ProfileFinalizationError(f"{expected_stage} baseline protocol mismatch")
    if metrics.get("protocol_version") != decision["protocol_version"]:
        raise ProfileFinalizationError(f"{expected_stage} metrics protocol mismatch")
    if environment.get("fixture_manifest_sha256") != gate.get("fixture_manifest_sha256"):
        raise ProfileFinalizationError(f"{expected_stage} fixture manifest identity mismatch")
    baseline_hash = compute_baseline_sha256(baseline, environment.get("fixture_manifest_sha256"))
    if baseline_hash != decision["baseline_sha256"] or baseline_hash[:12] != decision["baseline_id"]:
        raise ProfileFinalizationError(f"{expected_stage} baseline hash mismatch")
    if artifact_manifest_sha256(selected) != decision["selected_artifact_sha256"]:
        raise ProfileFinalizationError(f"{expected_stage} selected artifact hash mismatch")
    if selected.get("trusted_inventory_sha256") != decision["trusted_inventory_sha256"]:
        raise ProfileFinalizationError(f"{expected_stage} trusted artifact inventory mismatch")
    if gate.get("status") != "selected" or gate.get("winner") != decision["winner"]:
        raise ProfileFinalizationError(f"{expected_stage} gate/decision mismatch")
    if gate.get("selected_configuration") != decision["selected_configuration"]:
        raise ProfileFinalizationError(f"{expected_stage} selected configuration mismatch")
    return selected


def _atomic_write(path: Path, value: object) -> None:
    ensure_finite_json(value, "runtime profile JSON")
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(
                value,
                output,
                ensure_ascii=False,
                sort_keys=True,
                indent=2,
                allow_nan=False,
            )
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        descriptor = os.open(
            path.parent,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0),
        )
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def finalize_profile(decisions_dir: Path, output: Path) -> None:
    if not decisions_dir.is_dir() or {path.name for path in decisions_dir.iterdir()} != {
        f"{stage}.json" for stage in _STAGES
    }:
        raise ProfileFinalizationError("decisions directory must contain exactly three stage files")
    project_root = decisions_dir.parent.parent
    decisions: dict[str, dict[str, Any]] = {}
    configurations: dict[str, dict[str, Any]] = {}
    trusted_inventory_hashes: dict[str, str] = {}
    for stage in _STAGES:
        decision = _load_json(decisions_dir / f"{stage}.json")
        try:
            validate_decision(decision)
        except ValueError as error:
            raise ProfileFinalizationError(f"invalid {stage} decision: {error}") from error
        if decision["stage"] != stage or decision["protocol_version"] != 1:
            raise ProfileFinalizationError(f"{stage} decision identity mismatch")
        if decision["status"] != "selected":
            raise ProfileFinalizationError(f"{stage} decision is not selected")
        selected = _verify_baseline(project_root, stage, decision)
        configurations[stage] = _validate_configuration(stage, decision["selected_configuration"])
        trusted_inventory_hashes[stage] = selected["trusted_inventory_sha256"]
        decisions[stage] = decision
    profile = {
        "schema_version": 1,
        "protocol_version": 1,
        "asr": configurations["asr"],
        "embedding": configurations["retrieval"],
        "vector_store": configurations["vector-store"],
        "baseline_ids": {stage: decisions[stage]["baseline_id"] for stage in _STAGES},
        "selected_artifact_sha256": {
            stage: decisions[stage]["selected_artifact_sha256"] for stage in _STAGES
        },
        "trusted_inventory_sha256": trusted_inventory_hashes,
    }
    try:
        validate_config_document("runtime-profile", profile)
    except ValueError as error:
        raise ProfileFinalizationError(f"runtime profile schema validation failed: {error}") from error
    try:
        _atomic_write(output, profile)
    except OSError as error:
        raise ProfileFinalizationError(f"cannot finalize runtime profile: {error}") from error


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m copilot_service.bench.profile")
    subcommands = parser.add_subparsers(dest="command", required=True)
    finalize = subcommands.add_parser("finalize")
    finalize.add_argument("--decisions", required=True, type=Path)
    finalize.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        finalize_profile(args.decisions, args.output)
    except ProfileFinalizationError as error:
        parser.exit(2, f"profile finalization failed: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
