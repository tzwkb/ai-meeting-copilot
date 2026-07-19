#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence, cast

import yaml

_VALIDATION_ROOT = Path(__file__).resolve().parent
if str(_VALIDATION_ROOT) not in sys.path:
    sys.path.insert(0, str(_VALIDATION_ROOT))

from acceptance_schema import (  # noqa: E402
    AcceptanceSchemaError,
    validate_integration_report,
)


class E2EValidationError(ValueError):
    pass


class Job:
    def __init__(self, identifier: str, command: Sequence[str], report: Path | None = None):
        self.identifier = identifier
        self.command = tuple(command)
        self.report = report


class E2EConfig:
    def __init__(
        self,
        *,
        root: Path,
        native_driver: Path,
        service_root: Path,
        fixture_manifest: Path,
        python_fixture_tests: tuple[str, ...],
        max_concurrency: int,
        provider_ids: dict[str, str],
        model_ids: dict[str, str],
        hard_gates: dict[str, float],
    ) -> None:
        self.root = root
        self.native_driver = native_driver
        self.service_root = service_root
        self.fixture_manifest = fixture_manifest
        self.python_fixture_tests = python_fixture_tests
        self.max_concurrency = max_concurrency
        self.provider_ids = provider_ids
        self.model_ids = model_ids
        self.hard_gates = hard_gates

    @classmethod
    def load(cls, path: Path) -> E2EConfig:
        try:
            value = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError) as error:
            raise E2EValidationError("config_unreadable") from error
        if not isinstance(value, Mapping):
            raise E2EValidationError("config_not_mapping")
        expected = {
            "schema_version",
            "fake",
            "max_concurrency",
            "native_driver",
            "service_root",
            "fixture_manifest",
            "python_fixture_tests",
            "provider_ids",
            "model_ids",
            "hard_gates",
        }
        if set(value) != expected or value.get("schema_version") != 1:
            raise E2EValidationError("config_schema_invalid")
        if value.get("fake") is not True:
            raise E2EValidationError("deterministic_e2e_must_be_fake")
        root = path.resolve().parent.parent.parent
        max_concurrency = value.get("max_concurrency")
        if (
            not isinstance(max_concurrency, int)
            or isinstance(max_concurrency, bool)
            or not 1 <= max_concurrency <= 8
        ):
            raise E2EValidationError("max_concurrency_invalid")
        tests = value.get("python_fixture_tests")
        if not isinstance(tests, list) or not tests or not all(
            isinstance(item, str) and item.startswith("tests/") for item in tests
        ):
            raise E2EValidationError("python_fixture_tests_invalid")
        provider_ids = _string_map(value.get("provider_ids"), "provider_ids")
        model_ids = _string_map(value.get("model_ids"), "model_ids")
        hard_gates = _validate_hard_gates(value.get("hard_gates"))
        fixture_manifest = _path(value.get("fixture_manifest"), root)
        _validate_deterministic_manifest(
            fixture_manifest,
            provider_ids=provider_ids,
            model_ids=model_ids,
        )
        return cls(
            root=root,
            native_driver=_path(value.get("native_driver"), root),
            service_root=_path(value.get("service_root"), root),
            fixture_manifest=fixture_manifest,
            python_fixture_tests=tuple(tests),
            max_concurrency=max_concurrency,
            provider_ids=provider_ids,
            model_ids=model_ids,
            hard_gates=hard_gates,
        )

    def jobs(self, runs: int, output: Path) -> tuple[Job, ...]:
        native_report = output / "native.json"
        return (
            Job(
                "native-full-stack-fixture",
                (
                    str(self.native_driver),
                    "--service-root",
                    str(self.service_root),
                    "--scenario",
                    "full-stack-fixture",
                    "--repetitions",
                    str(runs),
                    "--fixture-manifest",
                    str(self.fixture_manifest),
                    "--report",
                    str(native_report),
                ),
                native_report,
            ),
            Job(
                "python-full-stack-fixture",
                (
                    "uv",
                    "run",
                    "--project",
                    str(self.service_root),
                    "pytest",
                    "-q",
                    *(str(self.service_root / item) for item in self.python_fixture_tests),
                ),
            ),
        )


async def run_jobs(
    jobs: Sequence[Job],
    *,
    cwd: Path,
    concurrency: int,
) -> list[dict[str, Any]]:
    semaphore = asyncio.Semaphore(concurrency)

    async def run(job: Job) -> dict[str, Any]:
        async with semaphore:
            start = time.monotonic_ns()
            try:
                process = await asyncio.create_subprocess_exec(
                    *job.command,
                    cwd=cwd,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=_content_free_environment(),
                )
                return_code = await process.wait()
            except OSError:
                return_code = 127
            end = time.monotonic_ns()
            return {
                "correlation_id": job.identifier,
                "monotonic_start_nanos": start,
                "monotonic_end_nanos": end,
                "stage_durations_ms": {"process": (end - start) / 1_000_000},
                "status": "complete" if return_code == 0 else "failed",
                "degraded": return_code != 0,
                "exit_code": return_code,
            }

    return await asyncio.gather(*(run(job) for job in jobs))


def build_gate(
    results: Sequence[Mapping[str, Any]],
    *,
    runs: int,
    request_records: Sequence[Mapping[str, Any]],
    hard_gates: Mapping[str, float],
    provider_ids: Mapping[str, str],
    model_ids: Mapping[str, str],
) -> dict[str, Any]:
    failed = [str(result["correlation_id"]) for result in results if result["status"] != "complete"]
    reasons = ["deterministic_job_failed"] if failed else []
    if len(request_records) != runs:
        reasons.append("native_request_timing_records_missing_or_invalid")
    elif any(
        not _request_passes_correctness_gate(
            item,
            provider_ids=provider_ids,
            model_ids=model_ids,
        )
        for item in request_records
    ):
        reasons.append("deterministic_request_correctness_failed")
    performance = _evaluate_diagnostic_performance(request_records, hard_gates)
    reasons.extend(performance["regressions"])
    return {
        "schema_version": 1,
        "status": "passed_deterministic" if not reasons else "failed",
        "reasons": reasons,
        "failed_job_ids": failed,
        "fake": True,
        "release_latency_eligible": False,
        "release_latency_status": "ineligible_fake",
        "measured_repetitions": runs,
        "diagnostic_performance": performance,
    }


def _request_passes_correctness_gate(
    item: Mapping[str, Any],
    *,
    provider_ids: Mapping[str, str],
    model_ids: Mapping[str, str],
) -> bool:
    counts = item.get("counts")
    if not isinstance(counts, Mapping):
        return False
    return (
        item.get("status") == "complete"
        and item.get("degraded") is False
        and item.get("fabricated_citation_count") == 0
        and item.get("scanner_finding_count") == 0
        and item.get("provider_ids") == dict(provider_ids)
        and item.get("model_ids") == dict(model_ids)
        and counts.get("query_embedding_calls") == 1
        and counts.get("retrieval_generations") == 1
        and counts.get("citation_integrity_checks") == 1
        and counts.get("stale_ui_updates") == 0
        and counts.get("external_source_count")
        == counts.get("evidence_detail_count")
        and counts.get("evidence_detail_count")
        == counts.get("rendered_evidence_detail_count")
    )


def _evaluate_diagnostic_performance(
    requests: Sequence[Mapping[str, Any]], gates: Mapping[str, float]
) -> dict[str, Any]:
    if not requests:
        return {
            "status": "incomplete",
            "gaps": ["native_request_timing_missing"],
            "regressions": [],
            "timing_origin": "swift_native",
        }
    totals = [
        (
            item["first_complete_speakable_sentence_nanos"]
            - item["last_valid_remote_sample_nanos"]
        )
        / 1_000_000
        for item in requests
    ]
    stages: dict[str, list[float]] = {}
    for item in requests:
        for name, duration in item["stage_durations_ms"].items():
            stages.setdefault(name, []).append(float(duration))
    gaps: list[str] = []
    regressions: list[str] = []
    stage_gates = {
        "query_embedding": "query_embedding_p95_max_ms",
        "qdrant": "qdrant_p95_max_ms",
        "meeting_memory_45m": "meeting_memory_p95_max_ms",
        "meeting_memory_2h": "meeting_memory_p95_max_ms",
        "context_assembly": "context_assembly_p95_max_ms",
        "ipc_recovery": "ipc_recovery_p95_max_ms",
        "model_readiness": "model_readiness_p95_max_ms",
        "incremental_update": "incremental_update_p95_max_ms",
    }
    stage_p95: dict[str, float] = {}
    for stage, gate_name in stage_gates.items():
        values = stages.get(stage)
        if not values:
            gaps.append(f"diagnostic_stage_missing:{stage}")
            continue
        stage_p95[stage] = _percentile(values, 0.95)
        if stage_p95[stage] > gates[gate_name]:
            regressions.append(f"diagnostic_stage_above_gate:{stage}")
    success = sum(item["status"] == "complete" for item in requests) * 100.0 / len(
        requests
    )
    if success < gates["deadline_success_min_percent"]:
        regressions.append("deadline_success_below_gate")
    full_path_p50 = _percentile(totals, 0.50)
    full_path_p95 = _percentile(totals, 0.95)
    if full_path_p50 > gates["full_path_p50_max_ms"]:
        regressions.append("diagnostic_full_path_p50_above_gate")
    if full_path_p95 > gates["full_path_p95_max_ms"]:
        regressions.append("diagnostic_full_path_p95_above_gate")
    return {
        "status": "failed" if regressions else ("incomplete" if gaps else "complete"),
        "gaps": gaps,
        "regressions": regressions,
        "timing_origin": "swift_native",
        "full_path_p50_ms": full_path_p50,
        "full_path_p95_ms": full_path_p95,
        "deadline_success_percent": success,
        "stage_p95_ms": stage_p95,
    }


def extract_native_request_records(path: Path, *, expected: int) -> list[dict[str, Any]]:
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise E2EValidationError("native_report_unreadable") from error
    try:
        validated = validate_integration_report(
            report,
            scenario="full-stack-fixture",
            fake=True,
            expected_requests=expected,
        )
    except AcceptanceSchemaError as error:
        raise E2EValidationError(str(error)) from error
    return cast(list[dict[str, Any]], validated["requests"])


def _content_free_environment() -> dict[str, str]:
    allowed = {
        "PATH",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "SDKROOT",
        "DEVELOPER_DIR",
        "SYSTEM_VERSION_COMPAT",
    }
    return {key: value for key, value in os.environ.items() if key in allowed}


def _path(value: object, root: Path) -> Path:
    if not isinstance(value, str) or not value:
        raise E2EValidationError("config_path_invalid")
    path = Path(value)
    return path if path.is_absolute() else (root / path).resolve()


def _string_map(value: object, name: str) -> dict[str, str]:
    if not isinstance(value, Mapping) or not value:
        raise E2EValidationError(f"{name}_invalid")
    result: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key or not isinstance(item, str) or not item:
            raise E2EValidationError(f"{name}_invalid")
        result[key] = item
    return result


def _validate_hard_gates(value: object) -> dict[str, float]:
    expected = {
        "full_path_p50_max_ms",
        "full_path_p95_max_ms",
        "query_embedding_p95_max_ms",
        "qdrant_p95_max_ms",
        "meeting_memory_p95_max_ms",
        "context_assembly_p95_max_ms",
        "deadline_success_min_percent",
        "ipc_recovery_p95_max_ms",
        "model_readiness_p95_max_ms",
        "rss_slope_max_mib_min",
        "soak_duration_min_seconds",
        "soak_sample_interval_seconds",
        "soak_sample_tolerance_fraction",
        "soak_smoke_tolerance_min_seconds",
        "incremental_update_p95_max_ms",
    }
    if not isinstance(value, Mapping) or set(value) != expected:
        raise E2EValidationError("hard_gates_invalid")
    if not all(
        isinstance(item, (int, float))
        and not isinstance(item, bool)
        and float(item) >= 0
        for item in value.values()
    ):
        raise E2EValidationError("hard_gates_invalid")
    normalized = {str(key): float(item) for key, item in value.items()}
    if (
        normalized["soak_duration_min_seconds"] < 7_200.0
        or not math.isclose(normalized["soak_sample_interval_seconds"], 30.0)
        or not math.isclose(normalized["soak_sample_tolerance_fraction"], 0.1)
        or not math.isclose(normalized["soak_smoke_tolerance_min_seconds"], 0.05)
    ):
        raise E2EValidationError("hard_gates_invalid")
    return normalized


def _validate_deterministic_manifest(
    path: Path,
    *,
    provider_ids: Mapping[str, str],
    model_ids: Mapping[str, str],
) -> None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise E2EValidationError("deterministic_fixture_manifest_unreadable") from error
    expected = {"schema_version", "fixture_kind", "provider_ids", "model_ids"}
    if (
        not isinstance(value, Mapping)
        or set(value) != expected
        or value.get("schema_version") != 1
        or value.get("fixture_kind") != "native_full_stack_fake_v1"
    ):
        raise E2EValidationError("deterministic_fixture_manifest_invalid")
    if value.get("provider_ids") != dict(provider_ids):
        raise E2EValidationError("deterministic_fixture_provider_ids_mismatch")
    if value.get("model_ids") != dict(model_ids):
        raise E2EValidationError("deterministic_fixture_model_ids_mismatch")


def _percentile(values: Sequence[float], quantile: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, math.ceil(len(ordered) * quantile) - 1)
    return ordered[index]


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=True, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


def _write_json_lines(path: Path, values: Sequence[Mapping[str, Any]]) -> None:
    path.write_text(
        "".join(
            json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
            + "\n"
            for value in values
        ),
        encoding="utf-8",
    )


def _timestamped_output(root: Path) -> Path:
    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return root / "benchmarks" / "reports" / timestamp / "e2e"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run deterministic full-stack acceptance")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--output", type=Path)
    return parser


async def async_main(arguments: argparse.Namespace) -> int:
    if arguments.runs <= 0:
        return 2
    try:
        config = E2EConfig.load(arguments.config)
        output = arguments.output or _timestamped_output(config.root)
        output.mkdir(parents=True, exist_ok=False)
        results = await run_jobs(
            config.jobs(arguments.runs, output),
            cwd=config.root,
            concurrency=config.max_concurrency,
        )
        try:
            request_records = extract_native_request_records(
                output / "native.json", expected=arguments.runs
            )
        except E2EValidationError:
            request_records = []
        run_report = {
            "schema_version": 1,
            "fake": True,
            "provider_ids": config.provider_ids,
            "model_ids": config.model_ids,
            "counts": {"jobs": len(results), "runs": arguments.runs},
            "jobs": results,
        }
        gate = build_gate(
            results,
            runs=arguments.runs,
            request_records=request_records,
            hard_gates=config.hard_gates,
            provider_ids=config.provider_ids,
            model_ids=config.model_ids,
        )
        _write_json(output / "run.json", run_report)
        if request_records:
            _write_json_lines(output / "requests.jsonl", request_records)
        _write_json(output / "gate.json", gate)
        return 0 if gate["status"] == "passed_deterministic" else 1
    except (E2EValidationError, OSError):
        return 2


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(async_main(_parser().parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
