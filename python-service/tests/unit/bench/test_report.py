import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from copilot_service.bench.artifacts import SensitiveArtifactError, artifact_manifest_sha256
from copilot_service.bench.report import create_report, promote_run, validate_decision


def _selected_artifact() -> dict[str, object]:
    return {
        "schema_version": 1,
        "artifacts": [
            {
                "provenance_type": "model_data",
                "logical_artifact_id": "asr-model",
                "source_revision": "full-model-revision",
                "export_recipe_sha256": "2" * 64,
                "distribution_zip": {"size": 100, "sha256": "3" * 64},
                "files": [{"path": "model/weights.bin", "size": 42, "sha256": "4" * 64}],
                "license": {
                    "id": "Apache-2.0",
                    "text_sha256": "5" * 64,
                    "url": "https://www.apache.org/licenses/LICENSE-2.0.txt",
                },
            }
        ],
    }


def _report_values() -> tuple[dict[str, object], ...]:
    fixture_hash = "1" * 64
    environment = {
        "protocol_version": 1,
        "stage": "asr",
        "started_at_utc": "2026-07-17T01:02:03Z",
        "os": "macOS",
        "os_build": "23C71",
        "chip": "arm64",
        "model_revisions": {"winner": "full-model-revision"},
        "fixture_manifest_sha256": fixture_hash,
        "warmup_count": 2,
        "run_count": 10,
    }
    metrics = {
        "protocol_version": 1,
        "stage": "asr",
        "timings": {"first_partial_ms": {"p50": 50.0, "p95": 90.0, "p99": 100.0}},
        "quality_metrics": {"term_recall_percent": 92.0},
        "resource_metrics": {"rss_mb": 800.0},
        "failing_sample_ids": ["sample-017"],
        "candidates": ["winner"],
    }
    gate = {
        "protocol_version": 1,
        "stage": "asr",
        "status": "selected",
        "winner": "winner",
        "reasons": [],
        "fixture_manifest_sha256": fixture_hash,
        "selected_configuration": {
            "provider": "whisper-cpp",
            "model_id": "tiny",
            "revision": "full-model-revision",
        },
    }
    return environment, metrics, gate, _selected_artifact()


def test_report_uses_utc_start_directory_and_never_overwrites(tmp_path: Path) -> None:
    values = _report_values()
    started = datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC)
    run = create_report(tmp_path, started, *values)
    assert run == tmp_path / "20260717-010203"
    assert {path.name for path in run.iterdir()} == {
        "environment.json",
        "metrics.json",
        "gate.json",
        "selected-artifact.json",
        "report.md",
    }
    with pytest.raises(FileExistsError):
        create_report(tmp_path, started, *values)


def test_promotion_copies_only_safe_files_and_stages_decision(tmp_path: Path) -> None:
    environment, metrics, gate, selected = _report_values()
    run = create_report(
        tmp_path / "reports",
        datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
        environment,
        metrics,
        gate,
        selected,
    )
    decision_path = tmp_path / "config/decisions/asr.json"
    result = promote_run(run, tmp_path / "baselines", decision_path)

    fixture_hash = environment["fixture_manifest_sha256"]
    combined = (
        (run / "gate.json").read_bytes()
        + (run / "environment.json").read_bytes()
        + (run / "selected-artifact.json").read_bytes()
        + str(fixture_hash).encode()
    )
    assert result.baseline_id == hashlib.sha256(combined).hexdigest()[:12]
    baseline = tmp_path / "baselines" / result.baseline_id
    assert {path.name for path in baseline.iterdir()} == {
        "environment.json",
        "metrics.json",
        "gate.json",
        "selected-artifact.json",
    }
    decision = json.loads(decision_path.read_text())
    assert decision["baseline_id"] == result.baseline_id
    assert decision["selected_artifact_sha256"] == artifact_manifest_sha256(selected)
    assert decision["status"] == "selected"


def test_scanner_failure_leaves_existing_decision_and_no_baseline(tmp_path: Path) -> None:
    run = create_report(
        tmp_path / "reports",
        datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
        *_report_values(),
    )
    metrics_path = run / "metrics.json"
    metrics = json.loads(metrics_path.read_text())
    metrics["candidates"] = [{"source_text": "TRANSCRIPT_CANARY"}]
    metrics_path.write_text(json.dumps(metrics))
    decision = tmp_path / "decision.json"
    decision.write_text("previous\n")
    with pytest.raises(SensitiveArtifactError):
        promote_run(run, tmp_path / "baselines", decision)
    assert decision.read_text() == "previous\n"
    assert not (tmp_path / "baselines").exists()


def test_decision_failure_removes_staged_and_final_baseline(tmp_path: Path) -> None:
    run = create_report(
        tmp_path / "reports",
        datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
        *_report_values(),
    )
    decision_directory = tmp_path / "decision-is-a-directory"
    decision_directory.mkdir()
    baselines = tmp_path / "baselines"
    with pytest.raises(OSError):
        promote_run(run, baselines, decision_directory)
    assert list(baselines.iterdir()) == []


def test_rejects_blocked_decision_with_winner_and_report_without_percentiles() -> None:
    decision = {
        "schema_version": 1,
        "protocol_version": 1,
        "stage": "asr",
        "status": "blocked_local_asr",
        "winner": "must-not-win",
        "reasons": ["failed"],
        "baseline_id": "a" * 12,
        "baseline_sha256": "b" * 64,
        "selected_artifact_sha256": "c" * 64,
        "selected_configuration": {},
    }
    with pytest.raises(ValueError, match="blocked decision cannot have a winner"):
        validate_decision(decision)
    decision["winner"] = None
    decision["status"] = "invented_block"
    with pytest.raises(ValueError, match="status does not match stage"):
        validate_decision(decision)

    environment, metrics, gate, selected = _report_values()
    metrics["timings"] = {"partial_ms": {"p50": 1.0, "p95": 2.0}}
    with pytest.raises(ValueError, match="p50/p95/p99"):
        create_report(
            Path("unused"),
            datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
            environment,
            metrics,
            gate,
            selected,
        )


def test_promotion_revalidates_forged_run_before_mutating(tmp_path: Path) -> None:
    run = create_report(
        tmp_path / "reports",
        datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
        *_report_values(),
    )
    gate_path = run / "gate.json"
    gate = json.loads(gate_path.read_text())
    gate.update(status="invented_block", winner=None, reasons=["invented"])
    gate_path.write_text(json.dumps(gate))
    with pytest.raises(ValueError, match="status"):
        promote_run(run, tmp_path / "baselines", tmp_path / "decision.json")
    assert not (tmp_path / "baselines").exists()
    assert not (tmp_path / "decision.json").exists()
