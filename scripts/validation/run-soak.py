#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml

_VALIDATION_ROOT = Path(__file__).resolve().parent
if str(_VALIDATION_ROOT) not in sys.path:
    sys.path.insert(0, str(_VALIDATION_ROOT))

from acceptance_schema import (  # noqa: E402
    AcceptanceSchemaError,
    validate_integration_report,
)


class SoakValidationError(ValueError):
    pass


_RELEASE_SOAK_FLOOR_SECONDS = 7_200.0
_PLANNED_SAMPLE_INTERVAL_SECONDS = 30.0
_PLANNED_SAMPLE_TOLERANCE_FRACTION = 0.1
_SMOKE_TOLERANCE_FLOOR_SECONDS = 0.05
_WALL_CLOCK_TOLERANCE_SECONDS = 0.05
_RSS_SLOPE_MAX_BASELINE_MIB_MIN = 1.0
_PROCESS_GROUP_SHUTDOWN_TIMEOUT_SECONDS = 5.0
_PROCESS_GROUP_POLL_SECONDS = 0.05
_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")


def parse_duration(value: str) -> float:
    units = {"s": 1.0, "m": 60.0, "h": 3600.0}
    if len(value) < 2 or value[-1] not in units:
        raise SoakValidationError("duration_invalid")
    try:
        amount = float(value[:-1])
    except ValueError as error:
        raise SoakValidationError("duration_invalid") from error
    if not math.isfinite(amount) or amount <= 0:
        raise SoakValidationError("duration_invalid")
    return amount * units[value[-1]]


def validate_resource_samples(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        raise SoakValidationError("resource_samples_missing")
    if len(value) < 2:
        raise SoakValidationError("resource_samples_insufficient")
    samples: list[dict[str, Any]] = []
    expected = {
        "monotonic_nanos",
        "native_rss_mib",
        "service_rss_mib",
        "queue_depth",
        "orphan_connections",
    }
    for item in value:
        if not isinstance(item, dict) or set(item) != expected:
            raise SoakValidationError("resource_sample_invalid")
        monotonic = _nonnegative_integer(item["monotonic_nanos"])
        queue = _nonnegative_integer(item["queue_depth"])
        orphan = _nonnegative_integer(item["orphan_connections"])
        native_rss = _nonnegative_number(item["native_rss_mib"])
        service_rss = _nonnegative_number(item["service_rss_mib"])
        samples.append(
            {
                "monotonic_nanos": monotonic,
                "native_rss_mib": native_rss,
                "service_rss_mib": service_rss,
                "queue_depth": queue,
                "orphan_connections": orphan,
            }
        )
    if any(
        right["monotonic_nanos"] <= left["monotonic_nanos"]
        for left, right in zip(samples, samples[1:])
    ):
        raise SoakValidationError("resource_sample_clock_invalid")
    return samples


def validate_sampling_plan(
    value: object,
    *,
    duration_seconds: float,
    sample_interval_seconds: float,
    sample_tolerance_seconds: float,
) -> dict[str, float]:
    expected = {
        "duration_seconds",
        "sample_interval_seconds",
        "sample_tolerance_seconds",
    }
    if not isinstance(value, dict) or set(value) != expected:
        raise SoakValidationError("soak_sampling_plan_invalid")
    normalized: dict[str, float] = {}
    for key in expected:
        item = value[key]
        if (
            not isinstance(item, (int, float))
            or isinstance(item, bool)
            or not math.isfinite(float(item))
            or float(item) <= 0
        ):
            raise SoakValidationError("soak_sampling_plan_invalid")
        normalized[key] = float(item)
    configured = {
        "duration_seconds": duration_seconds,
        "sample_interval_seconds": sample_interval_seconds,
        "sample_tolerance_seconds": sample_tolerance_seconds,
    }
    if any(
        not math.isclose(normalized[key], expected_value, rel_tol=0, abs_tol=1e-9)
        for key, expected_value in configured.items()
    ):
        raise SoakValidationError("soak_sampling_plan_invalid")
    return normalized


def _expected_sample_count(sampling_plan: Mapping[str, float]) -> int:
    return (
        math.ceil(
            sampling_plan["duration_seconds"]
            / sampling_plan["sample_interval_seconds"]
        )
        + 2
    )


def validate_soak_workload(
    value: object,
    *,
    turn_count: int,
    expected_sample_count: int,
    observed_sample_count: int,
) -> dict[str, int]:
    expected = {
        "warmup_turn_count",
        "successful_warmup_turn_count",
        "executed_turn_count",
        "successful_turn_count",
        "retained_request_count",
    }
    if not isinstance(value, dict) or set(value) != expected:
        raise SoakValidationError("soak_workload_invalid")
    if not all(
        isinstance(value[key], int)
        and not isinstance(value[key], bool)
        and value[key] >= 0
        for key in expected
    ):
        raise SoakValidationError("soak_workload_invalid")
    normalized = {key: int(value[key]) for key in expected}
    planned_turn_count = expected_sample_count - 2
    if (
        turn_count != 1
        or normalized["warmup_turn_count"] != 5
        or normalized["successful_warmup_turn_count"] != 5
        or normalized["retained_request_count"] != 1
        or normalized["successful_turn_count"]
        != normalized["executed_turn_count"]
        or normalized["executed_turn_count"] != planned_turn_count
        or observed_sample_count != normalized["executed_turn_count"] + 2
    ):
        raise SoakValidationError("soak_workload_invalid")
    return normalized


def _rss_slope(
    samples: Sequence[Mapping[str, Any]],
    sample_minutes: Sequence[float],
    *,
    key: str,
) -> float:
    values = [float(item[key]) for item in samples]
    try:
        mean_minutes = sum(sample_minutes) / len(sample_minutes)
        mean_rss = sum(values) / len(values)
        denominator = sum((item - mean_minutes) ** 2 for item in sample_minutes)
    except OverflowError as error:
        raise SoakValidationError("resource_rss_slope_invalid") from error
    if denominator <= 0:
        raise SoakValidationError("resource_sample_clock_invalid")
    try:
        numerator = sum(
            (minute - mean_minutes) * (rss - mean_rss)
            for minute, rss in zip(sample_minutes, values, strict=True)
        )
        slope = numerator / denominator
    except OverflowError as error:
        raise SoakValidationError("resource_rss_slope_invalid") from error
    if not all(
        math.isfinite(item)
        for item in (mean_minutes, mean_rss, denominator, numerator, slope)
    ):
        raise SoakValidationError("resource_rss_slope_invalid")
    return slope


def _validate_sample_cadence(
    samples: Sequence[Mapping[str, Any]],
    sampling_plan: Mapping[str, float],
) -> None:
    duration_seconds = sampling_plan["duration_seconds"]
    interval_seconds = sampling_plan["sample_interval_seconds"]
    tolerance_seconds = sampling_plan["sample_tolerance_seconds"]
    first_nanos = int(samples[0]["monotonic_nanos"])
    tolerance_nanos = round(tolerance_seconds * 1_000_000_000)
    for index, sample in enumerate(samples[1:-1], start=1):
        target_seconds = min(index * interval_seconds, duration_seconds)
        target_nanos = round(target_seconds * 1_000_000_000)
        observed_nanos = int(sample["monotonic_nanos"]) - first_nanos
        if abs(observed_nanos - target_nanos) > tolerance_nanos:
            raise SoakValidationError("resource_sample_cadence_invalid")
    teardown_nanos = int(samples[-1]["monotonic_nanos"]) - first_nanos
    duration_nanos = round(duration_seconds * 1_000_000_000)
    maximum_teardown_gap_nanos = round(
        (interval_seconds + tolerance_seconds) * 1_000_000_000
    )
    teardown_gap_nanos = int(samples[-1]["monotonic_nanos"]) - int(
        samples[-2]["monotonic_nanos"]
    )
    if (
        teardown_nanos < duration_nanos
        or teardown_gap_nanos > maximum_teardown_gap_nanos
    ):
        raise SoakValidationError("resource_sample_cadence_invalid")


def evaluate_soak(
    samples: Sequence[Mapping[str, Any]],
    *,
    sampling_plan: Mapping[str, float],
    release_soak_min_duration_seconds: float,
    required_duration_seconds: float,
    wall_clock_elapsed_seconds: float,
    rss_slope_max_mib_min: float,
) -> dict[str, Any]:
    if (
        release_soak_min_duration_seconds != _RELEASE_SOAK_FLOOR_SECONDS
        or not math.isfinite(rss_slope_max_mib_min)
        or rss_slope_max_mib_min < 0
        or rss_slope_max_mib_min > _RSS_SLOPE_MAX_BASELINE_MIB_MIN
    ):
        raise SoakValidationError("hard_gates_invalid")
    if len(samples) < 2:
        raise SoakValidationError("resource_samples_insufficient")
    expected_sample_count = _expected_sample_count(sampling_plan)
    if len(samples) != expected_sample_count:
        raise SoakValidationError("resource_sample_count_invalid")
    _validate_sample_cadence(samples, sampling_plan)
    try:
        elapsed_seconds = (
            samples[-1]["monotonic_nanos"] - samples[0]["monotonic_nanos"]
        ) / 1_000_000_000
        sample_minutes = [
            (item["monotonic_nanos"] - samples[0]["monotonic_nanos"])
            / 60_000_000_000
            for item in samples
        ]
    except OverflowError as error:
        raise SoakValidationError("resource_sample_clock_invalid") from error
    if not math.isfinite(elapsed_seconds) or not all(
        math.isfinite(item) for item in sample_minutes
    ):
        raise SoakValidationError("resource_sample_clock_invalid")
    native_rss_slope = _rss_slope(samples, sample_minutes, key="native_rss_mib")
    service_rss_slope = _rss_slope(samples, sample_minutes, key="service_rss_mib")
    wall_clock_elapsed_seconds = _nonnegative_number(wall_clock_elapsed_seconds)
    queue_growth = int(samples[-1]["queue_depth"]) - int(samples[0]["queue_depth"])
    orphan_connections = max(int(item["orphan_connections"]) for item in samples)
    reasons: list[str] = []
    if elapsed_seconds < required_duration_seconds:
        reasons.append("soak_duration_incomplete")
    if (
        wall_clock_elapsed_seconds + _WALL_CLOCK_TOLERANCE_SECONDS
        < required_duration_seconds
    ):
        reasons.append("wall_clock_duration_incomplete")
    release_duration = required_duration_seconds >= _RELEASE_SOAK_FLOOR_SECONDS
    if release_duration and native_rss_slope > rss_slope_max_mib_min:
        reasons.append("native_rss_slope_above_gate")
    if release_duration and service_rss_slope > rss_slope_max_mib_min:
        reasons.append("service_rss_slope_above_gate")
    if queue_growth > 0:
        reasons.append("queue_growth_detected")
    if orphan_connections > 0:
        reasons.append("orphan_connections_detected")
    release_soak_eligible = (
        not reasons
        and release_duration
        and elapsed_seconds >= release_soak_min_duration_seconds
        and wall_clock_elapsed_seconds + _WALL_CLOCK_TOLERANCE_SECONDS
        >= release_soak_min_duration_seconds
    )
    status = (
        "failed"
        if reasons
        else "passed_soak"
        if release_soak_eligible
        else "passed_smoke"
    )
    return {
        "schema_version": 1,
        "status": status,
        "reasons": reasons,
        "fake": True,
        "release_latency_eligible": False,
        "release_soak_eligible": release_soak_eligible,
        "elapsed_seconds": elapsed_seconds,
        "wall_clock_elapsed_seconds": wall_clock_elapsed_seconds,
        "native_rss_slope_mib_min": native_rss_slope,
        "service_rss_slope_mib_min": service_rss_slope,
        "queue_growth": queue_growth,
        "orphan_connections": orphan_connections,
        "sample_count": len(samples),
        "expected_sample_count": expected_sample_count,
        "observed_sample_count": len(samples),
        "sampling_plan": dict(sampling_plan),
    }


def _load_config(path: Path) -> tuple[Path, dict[str, Any]]:
    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as error:
        raise SoakValidationError("config_unreadable") from error
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise SoakValidationError("config_invalid")
    root = path.resolve().parent.parent.parent
    return root, value


def _driver_command(
    root: Path,
    config: Mapping[str, Any],
    report: Path,
    *,
    duration_seconds: float,
    sample_interval_seconds: float,
    sample_tolerance_seconds: float,
) -> list[str]:
    values: list[Path] = []
    for key in ("native_driver", "service_root", "fixture_manifest"):
        raw = config.get(key)
        if not isinstance(raw, str) or not raw:
            raise SoakValidationError(f"{key}_invalid")
        path = Path(raw)
        values.append(path if path.is_absolute() else (root / path).resolve())
    driver, service_root, fixture_manifest = values
    return [
        str(driver),
        "--service-root",
        str(service_root),
        "--scenario",
        "full-stack-fixture",
        "--repetitions",
        "1",
        "--soak-duration-seconds",
        str(duration_seconds),
        "--soak-sample-interval-seconds",
        str(sample_interval_seconds),
        "--soak-sample-tolerance-seconds",
        str(sample_tolerance_seconds),
        "--fixture-manifest",
        str(fixture_manifest),
        "--report",
        str(report),
    ]


def validate_soak_process_identity(
    value: object,
    *,
    expected_native_process_id: int,
) -> dict[str, int | bool]:
    expected = {
        "native_process_id",
        "service_process_id",
        "service_process_generation",
        "service_start_count",
        "service_exit_attested",
    }
    if not isinstance(value, dict) or set(value) != expected:
        raise SoakValidationError("soak_process_identity_invalid")
    integer_keys = expected - {"service_exit_attested"}
    try:
        normalized: dict[str, int | bool] = {
            key: _nonnegative_integer(value[key]) for key in integer_keys
        }
    except SoakValidationError as error:
        raise SoakValidationError("soak_process_identity_invalid") from error
    normalized["service_exit_attested"] = value["service_exit_attested"]
    if (
        expected_native_process_id <= 0
        or normalized["native_process_id"] != expected_native_process_id
        or normalized["service_process_id"] == 0
        or normalized["service_process_id"] == normalized["native_process_id"]
        or normalized["service_process_generation"] == 0
        or normalized["service_start_count"] != 1
        or normalized["service_exit_attested"] is not True
    ):
        raise SoakValidationError("soak_process_identity_invalid")
    return normalized


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_driver_hash_pin(
    value: object,
    *,
    actual_sha256: str,
    required_duration_seconds: float,
) -> str:
    if value is None and required_duration_seconds < _RELEASE_SOAK_FLOOR_SECONDS:
        return actual_sha256
    if (
        not isinstance(value, str)
        or _SHA256_PATTERN.fullmatch(value) is None
        or value != actual_sha256
    ):
        raise SoakValidationError("driver_hash_pin_invalid")
    return value


def _verify_driver_hash_after_exit(path: Path, expected_sha256: str) -> None:
    if _sha256_file(path) != expected_sha256:
        raise SoakValidationError("driver_hash_changed")


def _attest_service_process_exit(process_id: int) -> None:
    try:
        os.kill(process_id, 0)
    except ProcessLookupError:
        return
    except PermissionError as error:
        raise SoakValidationError("service_exit_unconfirmed") from error
    except OSError as error:
        raise SoakValidationError("service_exit_unconfirmed") from error
    except (OverflowError, ValueError) as error:
        raise SoakValidationError("service_exit_unconfirmed") from error
    raise SoakValidationError("service_process_still_alive")


def _validate_soak_hard_gates(value: object) -> dict[str, float]:
    expected = {
        "rss_slope_max_mib_min",
        "soak_duration_min_seconds",
        "soak_sample_interval_seconds",
        "soak_sample_tolerance_fraction",
        "soak_smoke_tolerance_min_seconds",
    }
    if not isinstance(value, Mapping) or not expected <= set(value):
        raise SoakValidationError("hard_gates_invalid")
    normalized: dict[str, float] = {}
    for key in expected:
        item = value[key]
        if (
            not isinstance(item, (int, float))
            or isinstance(item, bool)
            or not math.isfinite(float(item))
            or float(item) < 0
        ):
            raise SoakValidationError("hard_gates_invalid")
        normalized[key] = float(item)
    if (
        normalized["rss_slope_max_mib_min"] > _RSS_SLOPE_MAX_BASELINE_MIB_MIN
        or normalized["soak_duration_min_seconds"] != _RELEASE_SOAK_FLOOR_SECONDS
        or not math.isclose(
            normalized["soak_sample_interval_seconds"],
            _PLANNED_SAMPLE_INTERVAL_SECONDS,
        )
        or not math.isclose(
            normalized["soak_sample_tolerance_fraction"],
            _PLANNED_SAMPLE_TOLERANCE_FRACTION,
        )
        or not math.isclose(
            normalized["soak_smoke_tolerance_min_seconds"],
            _SMOKE_TOLERANCE_FLOOR_SECONDS,
        )
    ):
        raise SoakValidationError("hard_gates_invalid")
    return normalized


def _nonnegative_integer(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise SoakValidationError("resource_sample_invalid")
    return value


def _nonnegative_number(value: object) -> float:
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(float(value))
        or float(value) < 0
    ):
        raise SoakValidationError("resource_sample_invalid")
    return float(value)


def _write(path: Path, value: object) -> None:
    try:
        payload = json.dumps(
            value,
            allow_nan=False,
            ensure_ascii=True,
            sort_keys=True,
            indent=2,
        ) + "\n"
    except ValueError as error:
        raise SoakValidationError("report_non_finite") from error
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _commit_artifacts(
    output: Path,
    *,
    samples: Mapping[str, Any],
    gate: Mapping[str, Any],
    workload: Mapping[str, Any],
) -> None:
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=output))
    ready_gate = output / ".gate.json.ready"
    final_gate = output / "gate.json"
    committed = False
    try:
        staged_samples = staging / "samples.json"
        staged_workload = staging / "workload.json"
        staged_gate = staging / "gate.json"
        _write(staged_samples, samples)
        _write(staged_workload, workload)
        _write(staged_gate, gate)
        _fsync_directory(staging)
        os.replace(staged_samples, output / "samples.json")
        os.replace(staged_workload, output / "workload.json")
        os.replace(staged_gate, ready_gate)
        staging.rmdir()
        _fsync_directory(output)
        os.replace(ready_gate, final_gate)
        _fsync_directory(output)
        committed = True
    finally:
        if not committed:
            for path in (final_gate, ready_gate):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            try:
                _fsync_directory(output)
            except BaseException:
                pass
        shutil.rmtree(staging, ignore_errors=True)


def _gate_exit_code(status: object, *, required_duration_seconds: float) -> int:
    expected_status = (
        "passed_soak"
        if required_duration_seconds >= _RELEASE_SOAK_FLOOR_SECONDS
        else "passed_smoke"
    )
    return 0 if status == expected_status else 1


def _terminate_unbound_driver(process: subprocess.Popen[bytes]) -> None:
    try:
        process.terminate()
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=_PROCESS_GROUP_SHUTDOWN_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        process.wait(timeout=_PROCESS_GROUP_SHUTDOWN_TIMEOUT_SECONDS)


def _bind_driver_process_group(process: subprocess.Popen[bytes]) -> int:
    try:
        process_group_id = os.getpgid(process.pid)
        current_process_group_id = os.getpgrp()
    except (OSError, OverflowError, ValueError) as error:
        _terminate_unbound_driver(process)
        raise SoakValidationError("driver_process_group_invalid") from error
    if (
        process.pid <= 0
        or process_group_id != process.pid
        or process_group_id == current_process_group_id
    ):
        _terminate_unbound_driver(process)
        raise SoakValidationError("driver_process_group_invalid")
    return process_group_id


def _validate_process_group_target(
    process: subprocess.Popen[bytes],
    process_group_id: int,
) -> None:
    if (
        process.pid <= 0
        or process_group_id != process.pid
        or process_group_id == os.getpgrp()
    ):
        raise SoakValidationError("driver_process_group_invalid")


def _process_group_exists(
    process: subprocess.Popen[bytes],
    process_group_id: int,
) -> bool:
    _validate_process_group_target(process, process_group_id)
    try:
        os.killpg(process_group_id, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError, OverflowError, ValueError) as error:
        raise SoakValidationError("driver_process_group_unconfirmed") from error
    return True


def _signal_process_group(
    process: subprocess.Popen[bytes],
    process_group_id: int,
    signal_number: int,
) -> None:
    _validate_process_group_target(process, process_group_id)
    try:
        os.killpg(process_group_id, signal_number)
    except ProcessLookupError:
        return
    except (PermissionError, OSError, OverflowError, ValueError) as error:
        raise SoakValidationError("driver_process_group_cleanup_failed") from error


def _wait_for_process_group_exit(
    process: subprocess.Popen[bytes],
    process_group_id: int,
) -> bool:
    deadline = time.monotonic() + _PROCESS_GROUP_SHUTDOWN_TIMEOUT_SECONDS
    while True:
        process.poll()
        if not _process_group_exists(process, process_group_id):
            return True
        remaining_seconds = deadline - time.monotonic()
        if remaining_seconds <= 0:
            return False
        time.sleep(min(_PROCESS_GROUP_POLL_SECONDS, remaining_seconds))


def _terminate_driver_process_group(
    process: subprocess.Popen[bytes],
    process_group_id: int,
) -> None:
    _signal_process_group(process, process_group_id, signal.SIGTERM)
    if _wait_for_process_group_exit(process, process_group_id):
        return
    _signal_process_group(process, process_group_id, signal.SIGKILL)
    if not _wait_for_process_group_exit(process, process_group_id):
        raise SoakValidationError("driver_process_group_not_drained")


def _wait_for_driver(
    process: subprocess.Popen[bytes],
    process_group_id: int | None = None,
) -> int:
    bound_process_group_id = (
        _bind_driver_process_group(process)
        if process_group_id is None
        else process_group_id
    )
    _validate_process_group_target(process, bound_process_group_id)
    try:
        return_code = process.wait()
    except BaseException:
        _terminate_driver_process_group(process, bound_process_group_id)
        raise
    if _process_group_exists(process, bound_process_group_id):
        _terminate_driver_process_group(process, bound_process_group_id)
        raise SoakValidationError("driver_process_group_not_drained")
    return return_code


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the deterministic two-hour soak gate")
    parser.add_argument("--duration", required=True)
    parser.add_argument("--config", type=Path, default=Path("benchmarks/config/e2e.yaml"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--expected-driver-sha256")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        required_seconds = parse_duration(arguments.duration)
        root, config = _load_config(arguments.config)
        output = arguments.output or (
            root
            / "benchmarks"
            / "reports"
            / datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
            / "soak"
        )
        output.mkdir(parents=True, exist_ok=False)
        gates = _validate_soak_hard_gates(config.get("hard_gates"))
        sample_interval_seconds = min(
            gates["soak_sample_interval_seconds"],
            required_seconds / 4.0,
        )
        sample_tolerance_seconds = max(
            sample_interval_seconds * gates["soak_sample_tolerance_fraction"],
            gates["soak_smoke_tolerance_min_seconds"],
        )
        with tempfile.TemporaryDirectory(prefix="meeting-copilot-soak-") as raw_dir:
            native_report = Path(raw_dir) / "native.json"
            command = _driver_command(
                root,
                config,
                native_report,
                duration_seconds=required_seconds,
                sample_interval_seconds=sample_interval_seconds,
                sample_tolerance_seconds=sample_tolerance_seconds,
            )
            driver_path = Path(command[0])
            driver_sha256 = _sha256_file(driver_path)
            pinned_driver_sha256 = _resolve_driver_hash_pin(
                arguments.expected_driver_sha256,
                actual_sha256=driver_sha256,
                required_duration_seconds=required_seconds,
            )
            started = time.monotonic()
            process = subprocess.Popen(
                command,
                cwd=root,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            process_group_id = _bind_driver_process_group(process)
            return_code = _wait_for_driver(process, process_group_id)
            wall_clock_elapsed_seconds = time.monotonic() - started
            _verify_driver_hash_after_exit(driver_path, pinned_driver_sha256)
            if return_code != 0:
                raise SoakValidationError("native_driver_failed")
            value = json.loads(native_report.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise SoakValidationError("native_soak_report_invalid")
            process_identity = validate_soak_process_identity(
                value.get("soak_process_identity", value.get("soakProcessIdentity")),
                expected_native_process_id=process.pid,
            )
            service_process_id = process_identity["service_process_id"]
            if not isinstance(service_process_id, int) or isinstance(
                service_process_id, bool
            ):
                raise SoakValidationError("soak_process_identity_invalid")
            _attest_service_process_exit(service_process_id)
            turn_count = value.get("turn_count", value.get("turnCount"))
            if (
                not isinstance(turn_count, int)
                or isinstance(turn_count, bool)
                or turn_count != 1
            ):
                raise SoakValidationError("native_soak_turn_count_invalid")
            try:
                validate_integration_report(
                    value,
                    scenario="full-stack-fixture",
                    fake=True,
                    expected_requests=turn_count,
                )
            except AcceptanceSchemaError as error:
                raise SoakValidationError(str(error)) from error
            samples = validate_resource_samples(
                value.get("resource_samples", value.get("resourceSamples"))
            )
            sampling_plan = validate_sampling_plan(
                value.get("soak_sampling_plan", value.get("soakSamplingPlan")),
                duration_seconds=required_seconds,
                sample_interval_seconds=sample_interval_seconds,
                sample_tolerance_seconds=sample_tolerance_seconds,
            )
            expected_sample_count = _expected_sample_count(sampling_plan)
            workload = validate_soak_workload(
                value.get("soak_workload", value.get("soakWorkload")),
                turn_count=turn_count,
                expected_sample_count=expected_sample_count,
                observed_sample_count=len(samples),
            )
            gate = evaluate_soak(
                samples,
                sampling_plan=sampling_plan,
                release_soak_min_duration_seconds=gates["soak_duration_min_seconds"],
                required_duration_seconds=required_seconds,
                wall_clock_elapsed_seconds=wall_clock_elapsed_seconds,
                rss_slope_max_mib_min=gates["rss_slope_max_mib_min"],
            )
        gate["driver_invocation_count"] = 1
        gate["native_driver_sha256"] = pinned_driver_sha256
        gate["driver_hash_pin_enforced"] = (
            arguments.expected_driver_sha256 is not None
        )
        gate["process_identity"] = process_identity
        gate["enforced_hard_gates"] = gates
        gate["content_safe"] = True
        _commit_artifacts(
            output,
            samples={"schema_version": 1, "samples": samples},
            gate=gate,
            workload={"schema_version": 1, "turn_count": turn_count, **workload},
        )
        return _gate_exit_code(
            gate["status"],
            required_duration_seconds=required_seconds,
        )
    except (KeyError, OSError, UnicodeError, json.JSONDecodeError, SoakValidationError):
        return 2


if __name__ == "__main__":
    sys.exit(main())
