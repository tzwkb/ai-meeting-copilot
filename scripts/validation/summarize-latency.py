#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence


class LatencySchemaError(ValueError):
    pass


_ALLOWED_FIELDS = {
    "correlation_id",
    "last_valid_remote_sample_nanos",
    "first_complete_speakable_sentence_nanos",
    "timing_origin",
    "stage_durations_ms",
    "provider_ids",
    "model_ids",
    "counts",
    "fake",
    "status",
    "degraded",
    "fabricated_citation_count",
    "scanner_finding_count",
}


def load_records(paths: Iterable[Path]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for path in paths:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError) as error:
            raise LatencySchemaError("latency_input_unreadable") from error
        for line_number, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as error:
                raise LatencySchemaError(
                    f"latency_input_invalid_json:{path.name}:{line_number}"
                ) from error
            records.append(validate_record(value))
    if not records:
        raise LatencySchemaError("latency_input_empty")
    identifiers = [record["correlation_id"] for record in records]
    if len(set(identifiers)) != len(identifiers):
        raise LatencySchemaError("correlation_id_duplicate")
    return records


def validate_record(value: object) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != _ALLOWED_FIELDS:
        raise LatencySchemaError("latency_record_fields_invalid")
    identifier = value["correlation_id"]
    if not isinstance(identifier, str) or not identifier or len(identifier) > 128:
        raise LatencySchemaError("correlation_id_invalid")
    start = _nonnegative_integer(value["last_valid_remote_sample_nanos"], "start")
    end = _nonnegative_integer(
        value["first_complete_speakable_sentence_nanos"], "end"
    )
    if end < start or value["timing_origin"] != "swift_native":
        raise LatencySchemaError("authoritative_timing_invalid")
    if value["status"] not in {"complete", "failed", "cancelled"}:
        raise LatencySchemaError("status_invalid")
    if not isinstance(value["fake"], bool) or not isinstance(value["degraded"], bool):
        raise LatencySchemaError("boolean_field_invalid")
    stages = _numeric_map(value["stage_durations_ms"], "stage_durations_ms")
    counts = _integer_map(value["counts"], "counts")
    providers = _string_map(value["provider_ids"], "provider_ids")
    models = _string_map(value["model_ids"], "model_ids")
    fabricated = _nonnegative_integer(
        value["fabricated_citation_count"], "fabricated_citation_count"
    )
    scanner = _nonnegative_integer(
        value["scanner_finding_count"], "scanner_finding_count"
    )
    return {
        **value,
        "last_valid_remote_sample_nanos": start,
        "first_complete_speakable_sentence_nanos": end,
        "stage_durations_ms": stages,
        "counts": counts,
        "provider_ids": providers,
        "model_ids": models,
        "fabricated_citation_count": fabricated,
        "scanner_finding_count": scanner,
    }


def summarize(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    if not records:
        raise LatencySchemaError("latency_input_empty")
    total_ms = [
        (
            record["first_complete_speakable_sentence_nanos"]
            - record["last_valid_remote_sample_nanos"]
        )
        / 1_000_000
        for record in records
    ]
    by_stage: dict[str, list[float]] = defaultdict(list)
    for record in records:
        for stage, duration in record["stage_durations_ms"].items():
            by_stage[stage].append(float(duration))
    complete = sum(record["status"] == "complete" for record in records)
    return {
        "schema_version": 1,
        "timing_origin": "swift_native",
        "fake": all(bool(record["fake"]) for record in records),
        "request_count": len(records),
        "complete_suggestion_success_percent": complete * 100.0 / len(records),
        "full_path_ms": {
            "p50": percentile(total_ms, 0.50),
            "p95": percentile(total_ms, 0.95),
        },
        "diagnostic_stage_ms": {
            stage: {
                "p50": percentile(values, 0.50),
                "p95": percentile(values, 0.95),
            }
            for stage, values in sorted(by_stage.items())
        },
        "stale_ui_updates": sum(
            int(record["counts"].get("stale_ui_updates", 0)) for record in records
        ),
        "query_embedding_calls": sum(
            int(record["counts"].get("query_embedding_calls", 0)) for record in records
        ),
        "retrieval_generations": sum(
            int(record["counts"].get("retrieval_generations", 0)) for record in records
        ),
        "degraded_count": sum(bool(record["degraded"]) for record in records),
        "fabricated_citation_count": sum(
            int(record["fabricated_citation_count"]) for record in records
        ),
        "scanner_finding_count": sum(
            int(record["scanner_finding_count"]) for record in records
        ),
    }


def percentile(values: Sequence[float], quantile: float) -> float:
    if not values:
        raise LatencySchemaError("percentile_input_empty")
    ordered = sorted(values)
    index = min(len(ordered) - 1, math.ceil(len(ordered) * quantile) - 1)
    return float(ordered[index])


def _numeric_map(value: object, name: str) -> dict[str, float]:
    if not isinstance(value, dict):
        raise LatencySchemaError(f"{name}_invalid")
    result: dict[str, float] = {}
    for key, item in value.items():
        if (
            not isinstance(key, str)
            or not key
            or not isinstance(item, (int, float))
            or isinstance(item, bool)
            or not math.isfinite(float(item))
            or float(item) < 0
        ):
            raise LatencySchemaError(f"{name}_invalid")
        result[key] = float(item)
    return result


def _integer_map(value: object, name: str) -> dict[str, int]:
    if not isinstance(value, dict):
        raise LatencySchemaError(f"{name}_invalid")
    result: dict[str, int] = {}
    for key, item in value.items():
        if (
            not isinstance(key, str)
            or not key
            or not isinstance(item, int)
            or isinstance(item, bool)
            or item < 0
        ):
            raise LatencySchemaError(f"{name}_invalid")
        result[key] = item
    return result


def _string_map(value: object, name: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise LatencySchemaError(f"{name}_invalid")
    result: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key or not isinstance(item, str) or not item:
            raise LatencySchemaError(f"{name}_invalid")
        result[key] = item
    return result


def _nonnegative_integer(value: object, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise LatencySchemaError(f"{name}_invalid")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Summarize content-free native latency rows")
    parser.add_argument("inputs", nargs="+", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    return parser


def main() -> int:
    arguments = _parser().parse_args()
    try:
        summary = summarize(load_records(arguments.inputs))
        arguments.output.parent.mkdir(parents=True, exist_ok=True)
        arguments.output.write_text(
            json.dumps(summary, ensure_ascii=True, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
    except (LatencySchemaError, OSError):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
