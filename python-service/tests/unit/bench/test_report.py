import hashlib
import json
import math
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest

from copilot_service.bench import report as report_module
from copilot_service.bench.artifacts import SensitiveArtifactError, artifact_manifest_sha256
from copilot_service.bench.report import (
    compute_baseline_sha256,
    create_report,
    promote_run,
    validate_decision,
)
from tests.unit.bench.artifact_helpers import materialize_trusted_inputs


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
        "selected_members": [
            {
                "path": "model/weights.bin",
                "size": 42,
                "sha256": "4" * 64,
                "provenance_type": "model_data",
                "artifact_id": "asr-model",
                "distribution_zip_sha256": "3" * 64,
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
        "evaluated_sample_ids": ["sample-017", "sample-018"],
        "candidates": [
            {
                "name": "winner",
                "timings": {
                    "first_partial_ms": {"p50": 50.0, "p95": 90.0, "p99": 100.0}
                },
                "quality_metrics": {"term_recall_percent": 92.0},
                "resource_metrics": {"rss_mb": 800.0},
                "failing_sample_ids": ["sample-017"],
            }
        ],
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
            "runtime_variant": "metal",
            "first_usable_partial_p95_ms": 90.0,
            "endpoint_silence_ms": 500,
            "minimum_speech_ms": 200,
            "confidence_threshold": 0.7,
            "reset_policy": "discard_pending",
        },
    }
    return environment, metrics, gate, _selected_artifact()


def test_report_uses_utc_start_directory_and_never_overwrites(tmp_path: Path) -> None:
    values = _report_values()
    inputs = materialize_trusted_inputs(tmp_path / "trusted", values[-1])
    started = datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC)
    run = create_report(tmp_path, started, *values, artifact_inputs=inputs)
    assert run == tmp_path / "20260717-010203"
    assert {path.name for path in run.iterdir()} == {
        "environment.json",
        "metrics.json",
        "gate.json",
        "selected-artifact.json",
        "report.md",
    }
    with pytest.raises(FileExistsError):
        create_report(tmp_path, started, *values, artifact_inputs=inputs)


def test_report_binds_real_trusted_inventory_without_serializing_paths(tmp_path: Path) -> None:
    environment, metrics, gate, selected = _report_values()
    inputs = materialize_trusted_inputs(tmp_path / "trusted", selected)
    run = create_report(
        tmp_path / "reports",
        datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
        environment,
        metrics,
        gate,
        selected,
        artifact_inputs=inputs,
    )
    persisted = json.loads((run / "selected-artifact.json").read_text())
    assert len(persisted["trusted_inventory_sha256"]) == 64
    assert str(tmp_path) not in json.dumps(persisted)


@pytest.mark.parametrize(
    ("mutation", "value"),
    [
        ("natural_language", "ordinary private meeting body"),
        ("invalid_time", "2026-99-99T25:61:61Z"),
        ("noncanonical_time", "2026-07-17T01:02:03+00:00"),
        ("mismatched_time", "2026-07-17T01:02:04Z"),
    ],
)
def test_report_rejects_free_text_and_invalid_or_mismatched_utc_time(
    tmp_path: Path, mutation: str, value: str
) -> None:
    environment, metrics, gate, selected = _report_values()
    if mutation == "natural_language":
        environment["os_build"] = value
    else:
        environment["started_at_utc"] = value
    inputs = materialize_trusted_inputs(tmp_path / "trusted", selected)
    with pytest.raises(ValueError, match="environment|timestamp|UTC|schema"):
        create_report(
            tmp_path / "reports",
            datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
            environment,
            metrics,
            gate,
            selected,
            artifact_inputs=inputs,
        )
    assert not (tmp_path / "reports").exists()


@pytest.mark.parametrize("nonfinite", [math.nan, math.inf, -math.inf])
def test_nonfinite_asr_configuration_never_creates_report_or_decision(
    tmp_path: Path, nonfinite: float
) -> None:
    environment, metrics, gate, selected = _report_values()
    gate["selected_configuration"]["first_usable_partial_p95_ms"] = nonfinite
    inputs = materialize_trusted_inputs(tmp_path / "trusted", selected)
    with pytest.raises(ValueError, match="finite|JSON|number|schema"):
        create_report(
            tmp_path / "reports",
            datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
            environment,
            metrics,
            gate,
            selected,
            artifact_inputs=inputs,
        )
    assert not (tmp_path / "reports").exists()
    assert not (tmp_path / "decision.json").exists()


def test_promotion_rejects_plain_text_appended_to_deterministic_report(tmp_path: Path) -> None:
    environment, metrics, gate, selected = _report_values()
    inputs = materialize_trusted_inputs(tmp_path / "trusted", selected)
    run = create_report(
        tmp_path / "reports",
        datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
        environment,
        metrics,
        gate,
        selected,
        artifact_inputs=inputs,
    )
    with (run / "report.md").open("a", encoding="utf-8") as output:
        output.write("\nordinary private meeting body\n")
    with pytest.raises(ValueError, match="report|renderer|content"):
        promote_run(
            run,
            tmp_path / "baselines",
            tmp_path / "decision.json",
            artifact_inputs=inputs,
        )
    assert not (tmp_path / "baselines").exists()
    assert not (tmp_path / "decision.json").exists()


def test_promotion_copies_only_safe_files_and_stages_decision(tmp_path: Path) -> None:
    environment, metrics, gate, selected = _report_values()
    inputs = materialize_trusted_inputs(tmp_path / "trusted", selected)
    run = create_report(
        tmp_path / "reports",
        datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
        environment,
        metrics,
        gate,
        selected,
        artifact_inputs=inputs,
    )
    decision_path = tmp_path / "config/decisions/asr.json"
    result = promote_run(
        run, tmp_path / "baselines", decision_path, artifact_inputs=inputs
    )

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
    persisted_selected = json.loads((run / "selected-artifact.json").read_text())
    assert decision["selected_artifact_sha256"] == artifact_manifest_sha256(
        persisted_selected
    )
    assert decision["status"] == "selected"


def test_scanner_failure_leaves_existing_decision_and_no_baseline(tmp_path: Path) -> None:
    values = _report_values()
    inputs = materialize_trusted_inputs(tmp_path / "trusted", values[-1])
    run = create_report(
        tmp_path / "reports",
        datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
        *values,
        artifact_inputs=inputs,
    )
    metrics_path = run / "metrics.json"
    metrics = json.loads(metrics_path.read_text())
    metrics["candidates"] = [{"source_text": "TRANSCRIPT_CANARY"}]
    metrics_path.write_text(json.dumps(metrics))
    decision = tmp_path / "decision.json"
    decision.write_text("previous\n")
    with pytest.raises(SensitiveArtifactError):
        promote_run(run, tmp_path / "baselines", decision, artifact_inputs=inputs)
    assert decision.read_text() == "previous\n"
    assert not (tmp_path / "baselines").exists()


def test_decision_failure_removes_staged_and_final_baseline(tmp_path: Path) -> None:
    values = _report_values()
    inputs = materialize_trusted_inputs(tmp_path / "trusted", values[-1])
    run = create_report(
        tmp_path / "reports",
        datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
        *values,
        artifact_inputs=inputs,
    )
    decision_directory = tmp_path / "decision-is-a-directory"
    decision_directory.mkdir()
    baselines = tmp_path / "baselines"
    with pytest.raises(OSError):
        promote_run(run, baselines, decision_directory, artifact_inputs=inputs)
    assert [path for path in baselines.iterdir() if not path.name.endswith(".lock")] == []


def test_rejects_blocked_decision_with_winner_and_report_without_percentiles(
    tmp_path: Path,
) -> None:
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
        "trusted_inventory_sha256": "d" * 64,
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
    inputs = materialize_trusted_inputs(tmp_path / "trusted", selected)
    with pytest.raises(ValueError, match="p50/p95/p99"):
        create_report(
            Path("unused"),
            datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
            environment,
            metrics,
            gate,
            selected,
            artifact_inputs=inputs,
        )


def test_decision_runtime_schema_rejects_boolean_version_and_unknown_configuration() -> None:
    decision = {
        "schema_version": True,
        "protocol_version": 1,
        "stage": "vector-store",
        "status": "selected",
        "winner": "qdrant-client-local",
        "reasons": [],
        "baseline_id": "a" * 12,
        "baseline_sha256": "b" * 64,
        "selected_artifact_sha256": "c" * 64,
        "trusted_inventory_sha256": "d" * 64,
        "selected_configuration": {
            "provider": "qdrant-client-local",
            "index_schema_version": 1,
        },
    }
    with pytest.raises(ValueError, match="schema|version"):
        validate_decision(decision)
    decision["schema_version"] = 1
    decision["selected_configuration"]["unknown"] = "closed"
    with pytest.raises(ValueError, match="schema|configuration"):
        validate_decision(decision)


def test_promotion_revalidates_forged_run_before_mutating(tmp_path: Path) -> None:
    values = _report_values()
    inputs = materialize_trusted_inputs(tmp_path / "trusted", values[-1])
    run = create_report(
        tmp_path / "reports",
        datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
        *values,
        artifact_inputs=inputs,
    )
    gate_path = run / "gate.json"
    gate = json.loads(gate_path.read_text())
    gate.update(status="invented_block", winner=None, reasons=["invented"])
    gate_path.write_text(json.dumps(gate))
    with pytest.raises(ValueError, match="status"):
        promote_run(
            run,
            tmp_path / "baselines",
            tmp_path / "decision.json",
            artifact_inputs=inputs,
        )
    assert not (tmp_path / "baselines").exists()
    assert not (tmp_path / "decision.json").exists()


@pytest.mark.parametrize("mutation", ["unknown_winner", "unbacked_sample", "nonopaque_sample", "unknown_reason"])
def test_report_rejects_unbound_identities_and_unknown_reason(
    tmp_path: Path, mutation: str
) -> None:
    environment, metrics, gate, selected = _report_values()
    inputs = materialize_trusted_inputs(tmp_path / "trusted", selected)
    if mutation == "unknown_winner":
        gate["winner"] = "not-a-candidate"
    elif mutation == "unbacked_sample":
        metrics["failing_sample_ids"] = ["sample-999"]
    elif mutation == "nonopaque_sample":
        metrics["evaluated_sample_ids"] = ["meeting body text"]
    else:
        gate.update(status="blocked_local_asr", winner=None, reasons=["free form body"])
    with pytest.raises((ValueError, SensitiveArtifactError)):
        create_report(
            tmp_path,
            datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
            environment,
            metrics,
            gate,
            selected,
            artifact_inputs=inputs,
        )


def test_promotion_scans_report_markdown(tmp_path: Path) -> None:
    values = _report_values()
    inputs = materialize_trusted_inputs(tmp_path / "trusted", values[-1])
    run = create_report(
        tmp_path / "reports",
        datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
        *values,
        artifact_inputs=inputs,
    )
    (run / "report.md").write_text("# Report\n\nTRANSCRIPT CANARY", encoding="utf-8")
    with pytest.raises(SensitiveArtifactError):
        promote_run(
            run,
            tmp_path / "baselines",
            tmp_path / "decision.json",
            artifact_inputs=inputs,
        )
    assert not (tmp_path / "baselines").exists()


def test_report_and_promotion_require_complete_selected_member_inventory(
    tmp_path: Path,
) -> None:
    environment, metrics, gate, selected = _report_values()
    inputs = materialize_trusted_inputs(tmp_path / "trusted-invalid", selected)
    del selected["selected_members"]
    with pytest.raises(ValueError, match="selected member|unknown or missing"):
        create_report(
            tmp_path / "reports",
            datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
            environment,
            metrics,
            gate,
            selected,
            artifact_inputs=inputs,
        )

    environment, metrics, gate, selected = _report_values()
    environment["started_at_utc"] = "2026-07-17T01:02:04Z"
    inputs = materialize_trusted_inputs(tmp_path / "trusted", selected)
    run = create_report(
        tmp_path / "reports",
        datetime(2026, 7, 17, 1, 2, 4, tzinfo=UTC),
        environment,
        metrics,
        gate,
        selected,
        artifact_inputs=inputs,
    )
    manifest_path = run / "selected-artifact.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["selected_members"] = []
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises((ValueError, SensitiveArtifactError), match="selected member"):
        promote_run(
            run,
            tmp_path / "baselines",
            tmp_path / "decision.json",
            artifact_inputs=inputs,
        )


def test_report_schemas_are_closed_and_stage_discriminated() -> None:
    root = Path(__file__).parents[4] / "benchmarks/schemas"
    for name in ("environment", "metrics", "gate"):
        schema = json.loads((root / f"{name}.schema.json").read_text())
        assert schema["additionalProperties"] is False
        assert len(schema["oneOf"]) >= 3


def test_promotion_publishes_only_the_scanned_immutable_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment, metrics, gate, selected = _report_values()
    inputs = materialize_trusted_inputs(tmp_path / "trusted", selected)
    run = create_report(
        tmp_path / "reports",
        datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
        environment,
        metrics,
        gate,
        selected,
        artifact_inputs=inputs,
    )
    original_bytes = {
        name: (run / name).read_bytes()
        for name in ("environment.json", "metrics.json", "gate.json", "selected-artifact.json")
    }
    original_scan = __import__(
        "copilot_service.bench.report", fromlist=["scan_sensitive_artifacts"]
    ).scan_sensitive_artifacts
    mutated = False

    def mutate_after_scan(paths: list[Path]) -> None:
        nonlocal mutated
        original_scan(paths)
        if not mutated:
            mutated = True
            changed = json.loads((run / "metrics.json").read_text())
            changed["quality_metrics"]["term_recall_percent"] = 0.0
            (run / "metrics.json").write_text(json.dumps(changed), encoding="utf-8")

    monkeypatch.setattr(
        "copilot_service.bench.report.scan_sensitive_artifacts", mutate_after_scan
    )
    result = promote_run(
        run,
        tmp_path / "baselines",
        tmp_path / "decision.json",
        artifact_inputs=inputs,
    )
    baseline = tmp_path / "baselines" / result.baseline_id
    assert {
        name: (baseline / name).read_bytes() for name in original_bytes
    } == original_bytes
    assert compute_baseline_sha256(
        baseline, environment["fixture_manifest_sha256"]
    ) == result.baseline_sha256
    assert json.loads((tmp_path / "decision.json").read_text())[
        "baseline_sha256"
    ] == result.baseline_sha256


def test_unlocked_stale_lock_file_does_not_block_promotion(tmp_path: Path) -> None:
    environment, metrics, gate, selected = _report_values()
    inputs = materialize_trusted_inputs(tmp_path / "trusted", selected)
    run = create_report(
        tmp_path / "reports",
        datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
        environment,
        metrics,
        gate,
        selected,
        artifact_inputs=inputs,
    )
    baseline_hash = compute_baseline_sha256(
        run, environment["fixture_manifest_sha256"]
    )
    baselines = tmp_path / "baselines"
    baselines.mkdir()
    (baselines / f".{baseline_hash[:12]}.lock").write_text("stale\n")
    result = promote_run(
        run,
        baselines,
        tmp_path / "decision.json",
        artifact_inputs=inputs,
    )
    assert (baselines / result.baseline_id).is_dir()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS publication primitive")
def test_macos_exclusive_directory_rename_never_replaces_empty_target(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "source-marker").write_text("source\n")
    with pytest.raises(FileExistsError):
        report_module._rename_directory_exclusive(source, target)
    assert (source / "source-marker").read_text() == "source\n"
    assert target.is_dir()
    assert list(target.iterdir()) == []


def test_promotion_target_created_at_publish_boundary_is_never_overwritten(
    tmp_path: Path,
) -> None:
    environment, metrics, gate, selected = _report_values()
    inputs = materialize_trusted_inputs(tmp_path / "trusted", selected)
    run = create_report(
        tmp_path / "reports",
        datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
        environment,
        metrics,
        gate,
        selected,
        artifact_inputs=inputs,
    )
    baseline_hash = compute_baseline_sha256(
        run, environment["fixture_manifest_sha256"]
    )
    baseline = tmp_path / "baselines" / baseline_hash[:12]

    def create_racing_target(source: Path, target: Path) -> None:
        del source
        assert target == baseline
        target.mkdir()
        raise FileExistsError("racing target")

    with pytest.raises(FileExistsError):
        promote_run(
            run,
            tmp_path / "baselines",
            tmp_path / "decision.json",
            artifact_inputs=inputs,
            _rename_exclusive=create_racing_target,
        )
    assert baseline.is_dir()
    assert list(baseline.iterdir()) == []
    assert not (tmp_path / "decision.json").exists()


@pytest.mark.parametrize("existing_decision", [False, True])
def test_decision_parent_fsync_failure_restores_previous_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    existing_decision: bool,
) -> None:
    environment, metrics, gate, selected = _report_values()
    inputs = materialize_trusted_inputs(tmp_path / "trusted", selected)
    run = create_report(
        tmp_path / "reports",
        datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
        environment,
        metrics,
        gate,
        selected,
        artifact_inputs=inputs,
    )
    decision = tmp_path / "config/decision.json"
    if existing_decision:
        decision.parent.mkdir(parents=True)
        decision.write_bytes(b"previous\n")
    original_fsync_directory = report_module._fsync_directory
    failed = False

    def fail_first_decision_parent_fsync(path: Path) -> None:
        nonlocal failed
        if path == decision.parent and not failed:
            failed = True
            raise OSError("injected decision parent fsync failure")
        original_fsync_directory(path)

    monkeypatch.setattr(
        report_module, "_fsync_directory", fail_first_decision_parent_fsync
    )
    with pytest.raises(OSError, match="fsync"):
        promote_run(
            run,
            tmp_path / "baselines",
            decision,
            artifact_inputs=inputs,
        )
    if existing_decision:
        assert decision.read_bytes() == b"previous\n"
    else:
        assert not decision.exists()
    assert not [
        path
        for path in (tmp_path / "baselines").iterdir()
        if not path.name.endswith(".lock")
    ]


def test_failed_decision_restore_keeps_published_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment, metrics, gate, selected = _report_values()
    inputs = materialize_trusted_inputs(tmp_path / "trusted", selected)
    run = create_report(
        tmp_path / "reports",
        datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
        environment,
        metrics,
        gate,
        selected,
        artifact_inputs=inputs,
    )
    decision = tmp_path / "config/decision.json"
    decision.parent.mkdir(parents=True)
    decision.write_bytes(b"previous\n")
    original_fsync_directory = report_module._fsync_directory
    fsync_failed = False

    def fail_first_decision_parent_fsync(path: Path) -> None:
        nonlocal fsync_failed
        if path == decision.parent and not fsync_failed:
            fsync_failed = True
            raise OSError("injected decision parent fsync failure")
        original_fsync_directory(path)

    original_replace = report_module.os.replace
    decision_replace_count = 0

    def fail_restore_replace(source: object, target: object) -> None:
        nonlocal decision_replace_count
        if Path(target) == decision:
            decision_replace_count += 1
            if decision_replace_count == 2:
                raise OSError("injected restore failure")
        original_replace(source, target)

    monkeypatch.setattr(
        report_module, "_fsync_directory", fail_first_decision_parent_fsync
    )
    monkeypatch.setattr(report_module.os, "replace", fail_restore_replace)
    with pytest.raises(OSError, match="restore|fsync"):
        promote_run(
            run,
            tmp_path / "baselines",
            decision,
            artifact_inputs=inputs,
        )
    published = [
        path
        for path in (tmp_path / "baselines").iterdir()
        if not path.name.endswith(".lock")
    ]
    assert len(published) == 1
    staged_decision = json.loads(decision.read_text())
    assert published[0].name == staged_decision["baseline_id"]


def test_concurrent_promotion_never_removes_another_publishers_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    values = _report_values()
    inputs = materialize_trusted_inputs(tmp_path / "trusted", values[-1])
    run = create_report(
        tmp_path / "reports",
        datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC),
        *values,
        artifact_inputs=inputs,
    )
    first_copy_started = threading.Event()
    release_first = threading.Event()
    copy_lock = threading.Lock()
    original_copyfile = __import__("shutil").copyfile
    first_copy = True

    def controlled_copyfile(source: object, destination: object) -> object:
        nonlocal first_copy
        with copy_lock:
            should_pause = first_copy
            first_copy = False
        if should_pause:
            first_copy_started.set()
            assert release_first.wait(timeout=5)
        return original_copyfile(source, destination)

    monkeypatch.setattr("copilot_service.bench.report.shutil.copyfile", controlled_copyfile)
    baselines = tmp_path / "baselines"
    decisions = [tmp_path / "decision-1.json", tmp_path / "decision-2.json"]
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(
            promote_run, run, baselines, decisions[0], artifact_inputs=inputs
        )
        assert first_copy_started.wait(timeout=5)
        second = executor.submit(
            promote_run, run, baselines, decisions[1], artifact_inputs=inputs
        )
        second_error: BaseException | None = None
        try:
            second_result = second.result(timeout=5)
        except BaseException as error:
            second_error = error
            second_result = None
        finally:
            release_first.set()
        first_error: BaseException | None = None
        try:
            first_result = first.result(timeout=5)
        except BaseException as error:
            first_error = error
            first_result = None

    results = [result for result in (first_result, second_result) if result is not None]
    errors = [error for error in (first_error, second_error) if error is not None]
    assert len(results) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], FileExistsError)
    baseline = baselines / results[0].baseline_id
    assert baseline.is_dir()
    written_decisions = [path for path in decisions if path.is_file()]
    assert len(written_decisions) == 1
    assert json.loads(written_decisions[0].read_text())["baseline_id"] == baseline.name
