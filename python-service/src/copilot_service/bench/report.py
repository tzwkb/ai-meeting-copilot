import argparse
import ctypes
import errno
import fcntl
import hashlib
import math
import os
import re
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable, Mapping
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
from copilot_service.bench.json_safety import (
    AtomicWriteError,
    atomic_write_json,
    ensure_finite_json,
    strict_json_dumps,
    strict_json_loads,
)
from copilot_service.bench.trusted_artifacts import (
    TrustedArtifactInput,
    bind_trusted_inventory,
)

_REPORT_FILES = ("environment.json", "metrics.json", "gate.json", "selected-artifact.json")
_SCAN_FILES = (*_REPORT_FILES, "report.md")
_STAGES = {"asr", "retrieval", "vector-store"}
_BLOCKED_STATUS = {
    "asr": "blocked_local_asr",
    "retrieval": "blocked_retrieval",
    "vector-store": "blocked_vector_store",
}
_OPAQUE_ENVIRONMENT_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")
_CLI_ARTIFACT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_ENVIRONMENT_OSES = {"macOS", "Linux", "Windows"}
_RENAME_EXCL = 0x00000004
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
    "trusted_inventory_sha256",
    "selected_configuration",
}


@dataclass(frozen=True, slots=True)
class PromotionResult:
    baseline_id: str
    baseline_sha256: str
    selected_artifact_sha256: str


def _write_json(path: Path, value: object) -> None:
    path.write_text(strict_json_dumps(value, indent=2) + "\n", encoding="utf-8")


def _canonical_utc_timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("environment UTC timestamp must be a string")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError as error:
        raise ValueError("environment UTC timestamp must be canonical RFC3339 UTC Z") from error
    if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") != value:
        raise ValueError("environment UTC timestamp must be canonical RFC3339 UTC Z")
    return parsed


def _validate_environment_identity(environment: dict[str, Any]) -> datetime:
    if environment["os"] not in _ENVIRONMENT_OSES:
        raise ValueError("environment OS is not supported")
    for field in ("os_build", "chip"):
        value = environment[field]
        if not isinstance(value, str) or _OPAQUE_ENVIRONMENT_VALUE.fullmatch(value) is None:
            raise ValueError(f"environment {field} must be a short opaque value")
    revisions = environment["model_revisions"]
    if not isinstance(revisions, dict) or not revisions:
        raise ValueError("environment model revisions must be a non-empty object")
    for name, revision in revisions.items():
        if (
            not isinstance(name, str)
            or _OPAQUE_ENVIRONMENT_VALUE.fullmatch(name) is None
            or not isinstance(revision, str)
            or _OPAQUE_ENVIRONMENT_VALUE.fullmatch(revision) is None
            or revision.casefold() in {"main", "master", "latest"}
        ):
            raise ValueError("environment model revisions must be short opaque immutable values")
    return _canonical_utc_timestamp(environment["started_at_utc"])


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
    ensure_finite_json(environment, "environment JSON")
    ensure_finite_json(metrics, "metrics JSON")
    ensure_finite_json(gate, "gate JSON")
    ensure_finite_json(selected_artifact, "selected artifact JSON")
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
    _validate_environment_identity(environment)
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


def render_report(gate: Mapping[str, Any]) -> bytes:
    winner = gate["winner"] if gate["winner"] is not None else "none"
    reasons = "; ".join(str(item) for item in gate["reasons"]) or "none"
    return (
        "# Benchmark report\n\n"
        f"- Stage: {gate['stage']}\n"
        f"- Status: {gate['status']}\n"
        f"- Winner: {winner}\n"
        f"- Reasons: {reasons}\n"
    ).encode("utf-8")


def create_report(
    output_root: Path,
    started_at: datetime,
    environment: dict[str, Any],
    metrics: dict[str, Any],
    gate: dict[str, Any],
    selected_artifact: dict[str, Any],
    *,
    artifact_inputs: Mapping[str, TrustedArtifactInput],
) -> Path:
    if started_at.tzinfo is None or started_at.utcoffset() is None:
        raise ValueError("report start timestamp must be timezone-aware")
    if started_at.microsecond:
        raise ValueError("report start timestamp must use whole seconds")
    bound_selected_artifact = bind_trusted_inventory(selected_artifact, artifact_inputs)
    _validate_report_values(environment, metrics, gate, bound_selected_artifact)
    if _canonical_utc_timestamp(environment["started_at_utc"]) != started_at.astimezone(UTC):
        raise ValueError("environment UTC timestamp does not match report start timestamp")
    run_directory = output_root / started_at.astimezone(UTC).strftime("%Y%m%d-%H%M%S")
    run_directory.mkdir(parents=True, exist_ok=False)
    try:
        _write_json(run_directory / "environment.json", environment)
        _write_json(run_directory / "metrics.json", metrics)
        _write_json(run_directory / "gate.json", gate)
        _write_json(run_directory / "selected-artifact.json", bound_selected_artifact)
        (run_directory / "report.md").write_bytes(render_report(gate))
        scan_sensitive_artifacts([run_directory / name for name in _SCAN_FILES])
    except BaseException:
        shutil.rmtree(run_directory)
        raise
    return run_directory


def _fixture_hash_bytes(value: object) -> bytes:
    if isinstance(value, str):
        return value.encode("utf-8")
    return strict_json_dumps(value).encode("utf-8")


def compute_baseline_sha256(run_directory: Path, fixture_hash: object) -> str:
    digest = hashlib.sha256()
    for name in ("gate.json", "environment.json", "selected-artifact.json"):
        digest.update((run_directory / name).read_bytes())
    digest.update(_fixture_hash_bytes(fixture_hash))
    return digest.hexdigest()


def validate_decision(value: object) -> None:
    ensure_finite_json(value, "decision JSON")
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
    for field in (
        "baseline_sha256",
        "selected_artifact_sha256",
        "trusted_inventory_sha256",
    ):
        if not isinstance(value[field], str) or re.fullmatch(r"[0-9a-f]{64}", value[field]) is None:
            raise ValueError(f"invalid {field}")
    if not isinstance(value["selected_configuration"], dict):
        raise ValueError("selected configuration must be an object")
    validate_config_document("decision", value)


def _atomic_write_json(path: Path, value: object) -> None:
    atomic_write_json(
        path,
        value,
        label="decision JSON",
        fsync_directory=_fsync_directory,
    )


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(
        path,
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0),
    )
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_all(descriptor: int, value: bytes) -> None:
    offset = 0
    while offset < len(value):
        offset += os.write(descriptor, value[offset:])


def _snapshot_run(run_directory: Path) -> Path:
    snapshot = Path(tempfile.mkdtemp(prefix="meeting-copilot-promotion-"))
    run_descriptor: int | None = None
    source_descriptors: dict[str, int] = {}
    try:
        run_descriptor = os.open(
            run_directory,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0),
        )
        if not stat.S_ISDIR(os.fstat(run_descriptor).st_mode):
            raise ValueError("run directory must be a non-symlink directory")
        identities: dict[str, tuple[int, int, int, int]] = {}
        for name in _SCAN_FILES:
            descriptor = os.open(
                name,
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0),
                dir_fd=run_descriptor,
            )
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode):
                os.close(descriptor)
                raise ValueError("run directory is missing required regular report artifacts")
            source_descriptors[name] = descriptor
            identities[name] = (
                metadata.st_dev,
                metadata.st_ino,
                metadata.st_size,
                metadata.st_mtime_ns,
            )
        for name, source in source_descriptors.items():
            destination = os.open(
                snapshot / name,
                os.O_CREAT
                | os.O_EXCL
                | os.O_WRONLY
                | getattr(os, "O_CLOEXEC", 0),
                0o600,
            )
            try:
                while True:
                    block = os.read(source, 1024 * 1024)
                    if not block:
                        break
                    _write_all(destination, block)
                os.fsync(destination)
            finally:
                os.close(destination)
            final = os.fstat(source)
            final_identity = (
                final.st_dev,
                final.st_ino,
                final.st_size,
                final.st_mtime_ns,
            )
            current = os.stat(name, dir_fd=run_descriptor, follow_symlinks=False)
            current_identity = (
                current.st_dev,
                current.st_ino,
                current.st_size,
                current.st_mtime_ns,
            )
            if final_identity != identities[name] or current_identity != identities[name]:
                raise ValueError("report artifact changed while creating immutable snapshot")
        _fsync_directory(snapshot)
        return snapshot
    except BaseException:
        shutil.rmtree(snapshot, ignore_errors=True)
        raise
    finally:
        for descriptor in source_descriptors.values():
            os.close(descriptor)
        if run_descriptor is not None:
            os.close(run_descriptor)


def _copy_baseline_files(snapshot: Path, staging: Path) -> None:
    for name in _REPORT_FILES:
        destination = staging / name
        shutil.copyfile(snapshot / name, destination)
        descriptor = os.open(
            destination,
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0),
        )
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    _fsync_directory(staging)


def _rename_directory_exclusive(source: Path, target: Path) -> None:
    if sys.platform != "darwin":
        raise OSError(errno.ENOTSUP, "exclusive directory rename requires macOS")
    library = ctypes.CDLL(None, use_errno=True)
    try:
        renamex = library.renamex_np
    except AttributeError as error:
        raise OSError(errno.ENOTSUP, "renamex_np is unavailable") from error
    renamex.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    renamex.restype = ctypes.c_int
    if renamex(os.fsencode(source), os.fsencode(target), _RENAME_EXCL) == 0:
        return
    error_number = ctypes.get_errno()
    if error_number in {errno.EEXIST, errno.ENOTEMPTY}:
        raise FileExistsError(error_number, "baseline collision", target)
    raise OSError(error_number, os.strerror(error_number), target)


def promote_run(
    run_directory: Path,
    baselines_root: Path,
    decision_out: Path,
    *,
    artifact_inputs: Mapping[str, TrustedArtifactInput],
    _rename_exclusive: Callable[[Path, Path], None] | None = None,
) -> PromotionResult:
    snapshot = _snapshot_run(run_directory)
    try:
        scan_paths = [snapshot / name for name in _SCAN_FILES]
        scan_sensitive_artifacts(scan_paths)
        environment = strict_json_loads(
            (snapshot / "environment.json").read_text(encoding="utf-8")
        )
        metrics = strict_json_loads(
            (snapshot / "metrics.json").read_text(encoding="utf-8")
        )
        gate = strict_json_loads(
            (snapshot / "gate.json").read_text(encoding="utf-8")
        )
        selected = strict_json_loads(
            (snapshot / "selected-artifact.json").read_text(encoding="utf-8")
        )
        if not all(isinstance(value, dict) for value in (environment, metrics, gate, selected)):
            raise ValueError("report artifacts must be objects")
        if bind_trusted_inventory(selected, artifact_inputs) != selected:
            raise ValueError("selected artifact trusted inventory changed")
        _validate_report_values(environment, metrics, gate, selected)
        if (snapshot / "report.md").read_bytes() != render_report(gate):
            raise ValueError("report content does not match deterministic renderer")
        selected_hash = artifact_manifest_sha256(selected)
        baseline_hash = compute_baseline_sha256(
            snapshot, environment["fixture_manifest_sha256"]
        )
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
            "trusted_inventory_sha256": selected["trusted_inventory_sha256"],
            "selected_configuration": gate["selected_configuration"],
        }
        validate_decision(decision)
        baseline = baselines_root / baseline_id
        baselines_root.mkdir(parents=True, exist_ok=True)
        lock_path = baselines_root / f".{baseline_id}.lock"
        lock_descriptor = os.open(
            lock_path,
            os.O_CREAT
            | os.O_RDWR
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0),
            0o600,
        )
        if not stat.S_ISREG(os.fstat(lock_descriptor).st_mode):
            os.close(lock_descriptor)
            raise ValueError("baseline lock must be a regular non-symlink file")
        try:
            try:
                fcntl.flock(lock_descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise FileExistsError(
                    f"baseline publication already in progress: {baseline}"
                ) from error
            staging: Path | None = None
            published = False
            try:
                if baseline.exists():
                    raise FileExistsError(f"baseline collision: {baseline}")
                staging = Path(
                    tempfile.mkdtemp(prefix=f".{baseline_id}.", dir=baselines_root)
                )
                _copy_baseline_files(snapshot, staging)
                rename_exclusive = (
                    _rename_directory_exclusive
                    if _rename_exclusive is None
                    else _rename_exclusive
                )
                rename_exclusive(staging, baseline)
                staging = None
                published = True
                _fsync_directory(baselines_root)
                _atomic_write_json(decision_out, decision)
            except BaseException as error:
                if staging is not None:
                    shutil.rmtree(staging, ignore_errors=True)
                rollback_is_safe = not isinstance(error, AtomicWriteError) or error.restored
                if published and rollback_is_safe:
                    shutil.rmtree(baseline, ignore_errors=True)
                    _fsync_directory(baselines_root)
                raise
            finally:
                fcntl.flock(lock_descriptor, fcntl.LOCK_UN)
        finally:
            os.close(lock_descriptor)
        return PromotionResult(baseline_id, baseline_hash, selected_hash)
    finally:
        shutil.rmtree(snapshot, ignore_errors=True)


def _baselines_for_run(run_directory: Path) -> Path:
    reports_root = run_directory.parent
    if reports_root.name != "reports":
        raise ValueError("run directory must be directly beneath a reports directory")
    return reports_root.parent / "baselines"


def _parse_artifact_paths(values: list[str], label: str) -> dict[str, Path]:
    result: dict[str, Path] = {}
    for value in values:
        artifact_id, separator, raw_path = value.partition("=")
        if (
            not separator
            or not raw_path
            or _CLI_ARTIFACT_ID.fullmatch(artifact_id) is None
        ):
            raise ValueError(f"malformed {label} artifact input")
        if artifact_id in result:
            raise ValueError(f"duplicate {label} artifact ID")
        result[artifact_id] = Path(raw_path)
    return result


def _parse_artifact_inputs(
    archive_values: list[str], root_values: list[str]
) -> dict[str, TrustedArtifactInput]:
    archives = _parse_artifact_paths(archive_values, "archive")
    roots = _parse_artifact_paths(root_values, "root")
    if set(archives) - set(roots):
        raise ValueError("artifact archive is missing its extracted root")
    return {
        artifact_id: TrustedArtifactInput(
            archive_path=archives.get(artifact_id), extracted_root=root
        )
        for artifact_id, root in roots.items()
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m copilot_service.bench.report")
    subcommands = parser.add_subparsers(dest="command", required=True)
    promote = subcommands.add_parser("promote")
    promote.add_argument("run_directory", type=Path)
    promote.add_argument("--decision-out", type=Path, required=True)
    promote.add_argument("--artifact-archive", action="append", default=[])
    promote.add_argument("--artifact-root", action="append", default=[])
    args = parser.parse_args(argv)
    try:
        artifact_inputs = _parse_artifact_inputs(
            args.artifact_archive, args.artifact_root
        )
        promote_run(
            args.run_directory,
            _baselines_for_run(args.run_directory),
            args.decision_out,
            artifact_inputs=artifact_inputs,
        )
    except (OSError, ValueError, SensitiveArtifactError):
        parser.exit(2, "promotion failed: invalid benchmark artifact inputs\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
