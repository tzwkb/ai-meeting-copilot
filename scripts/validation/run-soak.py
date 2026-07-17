#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml

_VALIDATION_ROOT = Path(__file__).resolve().parent
if str(_VALIDATION_ROOT) not in sys.path:
    sys.path.insert(0, str(_VALIDATION_ROOT))

from acceptance_schema import AcceptanceSchemaError, validate_integration_report


class SoakValidationError(ValueError):
    pass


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
    samples: list[dict[str, Any]] = []
    expected = {"monotonic_nanos", "rss_mib", "queue_depth", "orphan_connections"}
    for item in value:
        if not isinstance(item, dict) or set(item) != expected:
            raise SoakValidationError("resource_sample_invalid")
        monotonic = _nonnegative_integer(item["monotonic_nanos"])
        queue = _nonnegative_integer(item["queue_depth"])
        orphan = _nonnegative_integer(item["orphan_connections"])
        rss = item["rss_mib"]
        if (
            not isinstance(rss, (int, float))
            or isinstance(rss, bool)
            or not math.isfinite(float(rss))
            or float(rss) < 0
        ):
            raise SoakValidationError("resource_sample_invalid")
        samples.append(
            {
                "monotonic_nanos": monotonic,
                "rss_mib": float(rss),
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


def evaluate_soak(
    samples: Sequence[Mapping[str, Any]],
    *,
    required_duration_seconds: float,
    rss_slope_max_mib_min: float,
) -> dict[str, Any]:
    if len(samples) < 2:
        raise SoakValidationError("resource_samples_insufficient")
    elapsed_seconds = (
        samples[-1]["monotonic_nanos"] - samples[0]["monotonic_nanos"]
    ) / 1_000_000_000
    elapsed_minutes = elapsed_seconds / 60.0
    rss_slope = (
        float(samples[-1]["rss_mib"]) - float(samples[0]["rss_mib"])
    ) / elapsed_minutes
    queue_growth = int(samples[-1]["queue_depth"]) - int(samples[0]["queue_depth"])
    orphan_connections = max(int(item["orphan_connections"]) for item in samples)
    reasons: list[str] = []
    if elapsed_seconds < required_duration_seconds:
        reasons.append("soak_duration_incomplete")
    if rss_slope > rss_slope_max_mib_min:
        reasons.append("rss_slope_above_gate")
    if queue_growth > 0:
        reasons.append("queue_growth_detected")
    if orphan_connections > 0:
        reasons.append("orphan_connections_detected")
    return {
        "schema_version": 1,
        "status": "passed_soak" if not reasons else "failed",
        "reasons": reasons,
        "fake": True,
        "release_latency_eligible": False,
        "elapsed_seconds": elapsed_seconds,
        "rss_slope_mib_min": rss_slope,
        "queue_growth": queue_growth,
        "orphan_connections": orphan_connections,
        "sample_count": len(samples),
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
        "--fixture-manifest",
        str(fixture_manifest),
        "--report",
        str(report),
    ]


def _nonnegative_integer(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise SoakValidationError("resource_sample_invalid")
    return value


def _write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=True, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the deterministic two-hour soak gate")
    parser.add_argument("--duration", required=True)
    parser.add_argument("--config", type=Path, default=Path("benchmarks/config/e2e.yaml"))
    parser.add_argument("--output", type=Path)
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
        native_report = output / "native.json"
        started = time.monotonic()
        samples: list[dict[str, Any]] = []
        iteration = 0
        while time.monotonic() - started < required_seconds:
            result = subprocess.run(
                _driver_command(root, config, native_report),
                cwd=root,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if result.returncode != 0:
                raise SoakValidationError("native_driver_failed")
            value = json.loads(native_report.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise SoakValidationError("native_soak_report_invalid")
            turn_count = value.get("turn_count", value.get("turnCount"))
            if not isinstance(turn_count, int) or isinstance(turn_count, bool):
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
            resource_samples = value.get(
                "resource_samples", value.get("resourceSamples")
            )
            samples.extend(validate_resource_samples(resource_samples))
            iteration += 1
        gates = config.get("hard_gates")
        if not isinstance(gates, dict):
            raise SoakValidationError("hard_gates_invalid")
        gate = evaluate_soak(
            samples,
            required_duration_seconds=required_seconds,
            rss_slope_max_mib_min=float(gates["rss_slope_max_mib_min"]),
        )
        gate["iteration_count"] = iteration
        _write(output / "samples.json", {"schema_version": 1, "samples": samples})
        _write(output / "gate.json", gate)
        return 0 if gate["status"] == "passed_soak" else 1
    except (KeyError, OSError, UnicodeError, json.JSONDecodeError, SoakValidationError):
        return 2


if __name__ == "__main__":
    sys.exit(main())
