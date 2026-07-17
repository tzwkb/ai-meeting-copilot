import json
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from copilot_service.metrics.logger import MetricsLogger
from copilot_service.metrics.schema import MetricRecord


def _record(index: int = 1) -> MetricRecord:
    return MetricRecord(
        request_id=f"r{index}",
        provider_id="provider-1",
        model_id="model-1",
        stage="retrieval",
        monotonic_ns=index,
        duration_ms=42.0,
        item_count=3,
        status="ok",
        degraded=False,
    )


def test_metric_schema_cannot_accept_content_fields() -> None:
    allowed = _record()
    assert "text" not in allowed.model_dump()
    for forbidden in ("transcript", "suggestion", "prompt", "path", "response", "audio"):
        with pytest.raises(ValidationError):
            MetricRecord.model_validate({**allowed.model_dump(), forbidden: "secret"})


def test_metric_schema_requires_normalized_codes_and_finite_numbers() -> None:
    with pytest.raises(ValidationError):
        MetricRecord.model_validate({**_record().model_dump(), "status": "user said secret"})
    with pytest.raises(ValidationError):
        MetricRecord.model_validate({**_record().model_dump(), "duration_ms": float("nan")})
    with pytest.raises(ValidationError):
        MetricRecord.model_validate({**_record().model_dump(), "item_count": -1})


def test_logger_accepts_only_typed_records_and_writes_canonical_jsonl(tmp_path: Path) -> None:
    path = tmp_path / "metrics.jsonl"
    logger = MetricsLogger(path, queue_capacity=8)
    with pytest.raises(TypeError):
        logger.record_nowait(_record().model_dump())  # type: ignore[arg-type]

    assert logger.record_nowait(_record()) is True
    logger.close()

    lines = path.read_text("utf-8").splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["request_id"] == "r1"
    assert not ({"text", "transcript", "path", "prompt"} & payload.keys())
    assert path.stat().st_mode & 0o777 == 0o600


def test_logger_rotates_and_retains_only_three_files(tmp_path: Path) -> None:
    path = tmp_path / "metrics.jsonl"
    logger = MetricsLogger(path, max_bytes=240, retained_files=3, queue_capacity=64)
    for index in range(20):
        assert logger.record_nowait(_record(index)) is True
    logger.close()

    files = sorted(tmp_path.glob("metrics.jsonl*"))
    assert 1 < len(files) <= 3
    for file in files:
        for line in file.read_text("utf-8").splitlines():
            MetricRecord.model_validate_json(line)


def test_queue_overflow_is_counted_without_blocking(tmp_path: Path) -> None:
    logger = MetricsLogger(tmp_path / "metrics.jsonl", queue_capacity=1)
    records = [_record(index) for index in range(20_000)]
    started = time.monotonic()
    accepted = [logger.record_nowait(record) for record in records]
    elapsed = time.monotonic() - started
    logger.close()

    assert any(not value for value in accepted)
    assert logger.dropped_count == accepted.count(False)
    assert elapsed < 1.0
