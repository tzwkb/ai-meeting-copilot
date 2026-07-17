import argparse
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from copilot_service.bench.artifacts import (
    SensitiveArtifactError,
    artifact_manifest_sha256,
    scan_sensitive_artifacts,
    validate_selected_artifact,
)
from copilot_service.bench.schema_validation import (
    validate_benchmark_document,
    validate_config_document,
)

_REPORT_FILES = ("environment.json", "metrics.json", "gate.json", "selected-artifact.json")
_SCAN_FILES = (*_REPORT_FILES, "report.md")
_STAGES = {"asr", "retrieval", "vector-store"}
_BLOCKED_STATUS = {
    "asr": "blocked_local_asr",
    "retrieval": "blocked_retrieval",
    "vector-store": "blocked_vector_store",
}
_DECISION_FIELDS = {
    "schema_version",
    "protocol_version",
    "stage",
    "status",
    "winner",
    "reasons",
    "baseline_id",
    "baseline_sha256",
    "selected_artifact_sha256",
    "selected_configuration",
}


@dataclass(frozen=True, slots=True)
class PromotionResult:
    baseline_id: str
    baseline_sha256: str
    selected_artifact_sha256: str


def _write_json(path: Path, value: object) -> None:
    path.write_text(
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


def _require_fields(value: dict[str, Any], required: set[str], name: str) -> None:
    missing = required - set(value)
    if missing:
        raise ValueError(f"{name} missing required fields: {sorted(missing)}")
    unknown = set(value) - required
    if unknown:
        raise ValueError(f"{name} has unknown fields: {sorted(unknown)}")


def _validate_report_values(
    environment: dict[str, Any],
    metrics: dict[str, Any],
    gate: dict[str, Any],
    selected_artifact: dict[str, Any],
) -> None:
    _require_fields(
        environment,
        {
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
        "environment",
    )
    _require_fields(
        metrics,
        {
            "protocol_version",
            "stage",
            "timings",
            "quality_metrics",
            "resource_metrics",
            "failing_sample_ids",
            "evaluated_sample_ids",
            "candidates",
        },
        "metrics",
    )
    _require_fields(
        gate,
        {
            "protocol_version",
            "stage",
            "status",
            "winner",
            "reasons",
            "fixture_manifest_sha256",
            "selected_configuration",
        },
        "gate",
    )
    stage = environment["stage"]
    if (
        not isinstance(stage, str)
        or stage not in _STAGES
        or metrics["stage"] != stage
        or gate["stage"] != stage
    ):
        raise ValueError("report stage identity mismatch")
    protocol = environment["protocol_version"]
    if protocol != 1 or metrics["protocol_version"] != protocol or gate["protocol_version"] != protocol:
        raise ValueError("report protocol version mismatch")
    if environment["fixture_manifest_sha256"] != gate["fixture_manifest_sha256"]:
        raise ValueError("fixture manifest identity mismatch")
    if not isinstance(gate["status"], str) or gate["status"] not in {
        "selected",
        _BLOCKED_STATUS[stage],
    }:
        raise ValueError("gate status does not match stage")
    timings = metrics["timings"]
    if not isinstance(timings, dict) or not timings:
        raise ValueError("report timings require p50/p95/p99")
    for percentiles in timings.values():
        if not isinstance(percentiles, dict) or not {"p50", "p95", "p99"} <= set(percentiles):
            raise ValueError("report timings require p50/p95/p99")
        if not all(
            isinstance(percentiles[key], (int, float))
            and not isinstance(percentiles[key], bool)
            and math.isfinite(float(percentiles[key]))
            and percentiles[key] >= 0
            for key in ("p50", "p95", "p99")
        ):
            raise ValueError("report percentiles must be finite and non-negative")
    evaluated_ids = metrics["evaluated_sample_ids"]
    failing_ids = metrics["failing_sample_ids"]
    if (
        not isinstance(evaluated_ids, list)
        or not isinstance(failing_ids, list)
        or not all(isinstance(item, str) for item in (*evaluated_ids, *failing_ids))
    ):
        raise ValueError("sample IDs must be arrays")
    if not set(failing_ids) <= set(evaluated_ids):
        raise ValueError("failing sample IDs were not evaluated")
    candidates = metrics["candidates"]
    if not isinstance(candidates, list):
        raise ValueError("metrics candidates must be an array")
    candidate_names = {
        name
        for candidate in candidates
        if isinstance(candidate, dict)
        and isinstance((name := candidate.get("name")), str)
    }
    if gate["status"] == "selected":
        if not isinstance(gate["winner"], str) or not gate["winner"] or gate["reasons"]:
            raise ValueError("selected gate requires one winner and no blocking reason")
        if gate["winner"] not in candidate_names:
            raise ValueError("selected winner is not a reported candidate")
    elif gate["winner"] is not None or not gate["reasons"]:
        raise ValueError("blocked gate requires no winner and at least one reason")
    validate_selected_artifact(selected_artifact)
    validate_benchmark_document("environment", environment)
    validate_benchmark_document("metrics", metrics)
    validate_benchmark_document("gate", gate)
    validate_benchmark_document("selected-artifact", selected_artifact)


def create_report(
    output_root: Path,
    started_at: datetime,
    environment: dict[str, Any],
    metrics: dict[str, Any],
    gate: dict[str, Any],
    selected_artifact: dict[str, Any],
) -> Path:
    if started_at.tzinfo is None or started_at.utcoffset() is None:
        raise ValueError("report start timestamp must be timezone-aware")
    _validate_report_values(environment, metrics, gate, selected_artifact)
    run_directory = output_root / started_at.astimezone(UTC).strftime("%Y%m%d-%H%M%S")
    run_directory.mkdir(parents=True, exist_ok=False)
    try:
        _write_json(run_directory / "environment.json", environment)
        _write_json(run_directory / "metrics.json", metrics)
        _write_json(run_directory / "gate.json", gate)
        _write_json(run_directory / "selected-artifact.json", selected_artifact)
        winner = gate["winner"] if gate["winner"] is not None else "none"
        reasons = "; ".join(str(item) for item in gate["reasons"]) or "none"
        (run_directory / "report.md").write_text(
            "# Benchmark report\n\n"
            f"- Stage: {gate['stage']}\n"
            f"- Status: {gate['status']}\n"
            f"- Winner: {winner}\n"
            f"- Reasons: {reasons}\n",
            encoding="utf-8",
        )
        scan_sensitive_artifacts([run_directory / name for name in _SCAN_FILES])
    except BaseException:
        shutil.rmtree(run_directory)
        raise
    return run_directory


def _fixture_hash_bytes(value: object) -> bytes:
    if isinstance(value, str):
        return value.encode("utf-8")
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def compute_baseline_sha256(run_directory: Path, fixture_hash: object) -> str:
    digest = hashlib.sha256()
    for name in ("gate.json", "environment.json", "selected-artifact.json"):
        digest.update((run_directory / name).read_bytes())
    digest.update(_fixture_hash_bytes(fixture_hash))
    return digest.hexdigest()


def validate_decision(value: object) -> None:
    if not isinstance(value, dict) or set(value) != _DECISION_FIELDS:
        raise ValueError("decision has unknown or missing fields")
    if (
        not isinstance(value["schema_version"], int)
        or isinstance(value["schema_version"], bool)
        or value["schema_version"] != 1
        or not isinstance(value["protocol_version"], int)
        or isinstance(value["protocol_version"], bool)
        or value["protocol_version"] != 1
    ):
        raise ValueError("unsupported decision schema or protocol version")
    stage = value["stage"]
    if not isinstance(stage, str) or stage not in _STAGES:
        raise ValueError("unknown decision stage")
    status = value["status"]
    if not isinstance(status, str) or status not in {"selected", _BLOCKED_STATUS[stage]}:
        raise ValueError("decision status does not match stage")
    if status == "selected" and not isinstance(value["winner"], str):
        raise ValueError("selected decision requires one winner")
    if status != "selected" and value["winner"] is not None:
        raise ValueError("blocked decision cannot have a winner")
    if not isinstance(value["reasons"], list) or not all(
        isinstance(item, str) for item in value["reasons"]
    ):
        raise ValueError("decision reasons must be strings")
    if not isinstance(value["baseline_id"], str) or re.fullmatch(
        r"[0-9a-f]{12}", value["baseline_id"]
    ) is None:
        raise ValueError("invalid baseline ID")
    for field in ("baseline_sha256", "selected_artifact_sha256"):
        if not isinstance(value[field], str) or re.fullmatch(r"[0-9a-f]{64}", value[field]) is None:
            raise ValueError(f"invalid {field}")
    if not isinstance(value["selected_configuration"], dict):
        raise ValueError("selected configuration must be an object")
    validate_config_document("decision", value)


def _atomic_write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(value, output, ensure_ascii=False, sort_keys=True, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def promote_run(
    run_directory: Path, baselines_root: Path, decision_out: Path
) -> PromotionResult:
    paths = [run_directory / name for name in _REPORT_FILES]
    scan_paths = [run_directory / name for name in _SCAN_FILES]
    if not all(path.is_file() and not path.is_symlink() for path in scan_paths):
        raise ValueError("run directory is missing required report artifacts")
    scan_sensitive_artifacts(scan_paths)
    environment = json.loads((run_directory / "environment.json").read_text(encoding="utf-8"))
    metrics = json.loads((run_directory / "metrics.json").read_text(encoding="utf-8"))
    gate = json.loads((run_directory / "gate.json").read_text(encoding="utf-8"))
    selected = json.loads((run_directory / "selected-artifact.json").read_text(encoding="utf-8"))
    if not all(isinstance(value, dict) for value in (environment, metrics, gate, selected)):
        raise ValueError("report artifacts must be objects")
    _validate_report_values(environment, metrics, gate, selected)
    selected_hash = artifact_manifest_sha256(selected)
    baseline_hash = compute_baseline_sha256(run_directory, environment["fixture_manifest_sha256"])
    baseline_id = baseline_hash[:12]
    decision = {
        "schema_version": 1,
        "protocol_version": gate["protocol_version"],
        "stage": gate["stage"],
        "status": gate["status"],
        "winner": gate["winner"],
        "reasons": gate["reasons"],
        "baseline_id": baseline_id,
        "baseline_sha256": baseline_hash,
        "selected_artifact_sha256": selected_hash,
        "selected_configuration": gate["selected_configuration"],
    }
    validate_decision(decision)
    baseline = baselines_root / baseline_id
    baselines_root.mkdir(parents=True, exist_ok=True)
    lock_path = baselines_root / f".{baseline_id}.lock"
    try:
        lock_descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as error:
        raise FileExistsError(f"baseline publication already in progress: {baseline}") from error
    staging: Path | None = None
    published = False
    try:
        if baseline.exists():
            raise FileExistsError(f"baseline collision: {baseline}")
        staging = Path(tempfile.mkdtemp(prefix=f".{baseline_id}.", dir=baselines_root))
        for path in paths:
            shutil.copyfile(path, staging / path.name)
        os.rename(staging, baseline)
        published = True
        _atomic_write_json(decision_out, decision)
    except BaseException:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        if published:
            shutil.rmtree(baseline, ignore_errors=True)
        raise
    finally:
        os.close(lock_descriptor)
        lock_path.unlink(missing_ok=True)
    return PromotionResult(baseline_id, baseline_hash, selected_hash)


def _baselines_for_run(run_directory: Path) -> Path:
    reports_root = run_directory.parent
    if reports_root.name != "reports":
        raise ValueError("run directory must be directly beneath a reports directory")
    return reports_root.parent / "baselines"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m copilot_service.bench.report")
    subcommands = parser.add_subparsers(dest="command", required=True)
    promote = subcommands.add_parser("promote")
    promote.add_argument("run_directory", type=Path)
    promote.add_argument("--decision-out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        promote_run(args.run_directory, _baselines_for_run(args.run_directory), args.decision_out)
    except (OSError, ValueError, SensitiveArtifactError) as error:
        parser.exit(2, f"promotion failed: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
