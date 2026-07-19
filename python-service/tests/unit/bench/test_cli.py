import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from copilot_service.bench import profile, report, runner
from copilot_service.bench.fixtures import fixture_gate_path
from copilot_service.bench.report import create_report
from copilot_service.bench.trusted_artifacts import TrustedArtifactInput
from tests.unit.bench.test_profile import (
    _configuration,
    _selected_artifact,
    build_promoted_decisions,
)
from tests.unit.bench.artifact_helpers import materialize_trusted_inputs


def test_validate_fixtures_blocked_gate_has_fixed_discoverable_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "benchmarks/fixtures"
    with pytest.raises(SystemExit) as raised:
        runner.main(["validate-fixtures", "--root", str(root)])
    assert raised.value.code == 2
    gate = fixture_gate_path(root)
    assert gate == root / "private/fixture-gate.json"
    assert json.loads(gate.read_text()) == {
        "status": "blocked_fixtures",
        "missing_counts": {"asr_manifest": 1, "retrieval_questions": 1},
        "manifest_sha256": {},
    }
    assert str(gate) in capsys.readouterr().err
    assert not (tmp_path / "config/decisions").exists()
    assert not (tmp_path / "config/runtime-profile.json").exists()


def test_run_stage_lazy_registry_prints_exact_created_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    called: list[str] = []

    def stub(stage: str) -> Callable[[Path, Path], Path]:
        def run(config: Path, output_root: Path) -> Path:
            assert config.read_text() == "runs: 1\n"
            called.append(stage)
            created = output_root / f"{stage}-run"
            created.mkdir(parents=True)
            return created

        return run

    monkeypatch.setattr(runner, "STAGE_REGISTRY", {stage: stub(stage) for stage in runner.STAGE_REGISTRY})
    config = tmp_path / "benchmark.yaml"
    config.write_text("runs: 1\n")
    for stage in runner.STAGE_REGISTRY:
        output = tmp_path / stage
        assert (
            runner.main(
                [
                    "run-stage",
                    stage,
                    "--config",
                    str(config),
                    "--output-root",
                    str(output),
                    "--print-run-dir",
                ]
            )
            == 0
        )
        assert capsys.readouterr().out == f"{output / f'{stage}-run'}\n"
    assert called == list(runner.STAGE_REGISTRY)


def test_stage_unavailable_and_unknown_arguments_exit_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "benchmark.yaml"
    config.write_text("runs: 1\n")
    monkeypatch.setitem(runner.STAGE_REGISTRY, "asr", "not_installed.module:run")
    with pytest.raises(SystemExit) as unavailable:
        runner.main(
            ["run-stage", "asr", "--config", str(config), "--output-root", str(tmp_path)]
        )
    assert unavailable.value.code == 2
    assert "stage_unavailable" in capsys.readouterr().err
    with pytest.raises(SystemExit) as unknown:
        runner.main(["run-stage", "unknown"])
    assert unknown.value.code == 2


def test_run_stage_promotes_with_in_memory_artifact_inputs_without_printing_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run, inputs = _cli_report_run(tmp_path)
    config = tmp_path / "benchmark.yaml"
    config.write_text("runs: 1\n")
    monkeypatch.setitem(
        runner.STAGE_REGISTRY,
        "asr",
        lambda _config, _output: runner.StageRunResult(run, inputs),
    )
    decision = tmp_path / "config/decisions/asr.json"
    assert (
        runner.main(
            [
                "run-stage",
                "asr",
                "--config",
                str(config),
                "--output-root",
                str(tmp_path / "benchmarks/reports"),
                "--decision-out",
                str(decision),
            ]
        )
        == 0
    )
    assert decision.is_file()
    captured = capsys.readouterr()
    for trusted in inputs.values():
        assert str(trusted.archive_path) not in captured.out + captured.err
        assert str(trusted.extracted_root) not in captured.out + captured.err


def test_stage_result_uses_one_stable_module_identity() -> None:
    from copilot_service.bench.stage_result import StageRunResult

    assert runner.StageRunResult is StageRunResult


def test_module_runner_promotes_canonical_stage_result_in_same_process(
    tmp_path: Path,
) -> None:
    run, inputs = _cli_report_run(tmp_path)
    artifact_id, trusted = next(iter(inputs.items()))
    assert trusted.archive_path is not None
    repository = Path(__file__).parents[4]
    copied_project = tmp_path / "subprocess-project"
    copied_source = copied_project / "python-service/src"
    source_package = repository / "python-service/src/copilot_service"
    shutil.copytree(
        source_package,
        copied_source / "copilot_service",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copytree(
        repository / "benchmarks/schemas", copied_project / "benchmarks/schemas"
    )
    (copied_project / "config").mkdir()
    for schema in (repository / "config").glob("*.schema.json"):
        shutil.copy2(schema, copied_project / "config" / schema.name)
    (copied_source / "copilot_service/bench/asr.py").write_text(
        """import os
from pathlib import Path

from copilot_service.bench.stage_result import StageRunResult
from copilot_service.bench.trusted_artifacts import TrustedArtifactInput


def run(_config: Path, _output_root: Path) -> StageRunResult:
    return StageRunResult(
        Path(os.environ["TEST_STAGE_RUN"]),
        {
            os.environ["TEST_ARTIFACT_ID"]: TrustedArtifactInput(
                Path(os.environ["TEST_ARTIFACT_ARCHIVE"]),
                Path(os.environ["TEST_ARTIFACT_ROOT"]),
            )
        },
    )
"""
    )
    config = tmp_path / "benchmark.yaml"
    config.write_text("runs: 1\n")
    decision = tmp_path / "config/decisions/asr.json"
    environment = os.environ.copy()
    environment.update(
        {
            "PYTHONPATH": str(copied_source),
            "TEST_STAGE_RUN": str(run),
            "TEST_ARTIFACT_ID": artifact_id,
            "TEST_ARTIFACT_ARCHIVE": str(trusted.archive_path),
            "TEST_ARTIFACT_ROOT": str(trusted.extracted_root),
        }
    )
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "copilot_service.bench.runner",
            "run-stage",
            "asr",
            "--config",
            str(config),
            "--output-root",
            str(tmp_path / "benchmarks/reports"),
            "--decision-out",
            str(decision),
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert decision.is_file()
    for path in (trusted.archive_path, trusted.extracted_root):
        assert str(path) not in completed.stdout + completed.stderr


def test_canonical_plan_uses_in_process_winner_artifact_promotion() -> None:
    plan = (
        Path(__file__).parents[4]
        / "docs/development-history/plans/2026-07-17-ai-meeting-copilot-mvp.md"
    ).read_text()
    assert "StageRunResult" in plan
    assert "Mapping[str, TrustedArtifactInput]" in plan
    assert "persistent absolute-path sidecar" in plan
    for stage, decision in (
        ("asr", "asr.json"),
        ("retrieval", "retrieval.json"),
        ("vector-store", "vector-store.json"),
    ):
        command = (
            f"run-stage {stage} --config ../benchmarks/config/"
            f"{'vector-store' if stage == 'vector-store' else stage}.yaml "
            "--output-root ../benchmarks/reports "
            f"--decision-out ../config/decisions/{decision}"
        )
        assert command in plan
    assert "bench.report promote \"$AMC_" not in plan


def _cli_report_run(tmp_path: Path) -> tuple[Path, dict[str, TrustedArtifactInput]]:
    stage = "asr"
    fixture_hash = "9" * 64
    environment = {
        "protocol_version": 1,
        "stage": stage,
        "started_at_utc": "2026-07-17T00:00:09Z",
        "os": "macOS",
        "os_build": "23C71",
        "chip": "arm64",
        "model_revisions": {stage: "asr-full-revision"},
        "fixture_manifest_sha256": fixture_hash,
        "warmup_count": 1,
        "run_count": 1,
    }
    metrics = {
        "protocol_version": 1,
        "stage": stage,
        "timings": {"partial": {"p50": 1.0, "p95": 2.0, "p99": 3.0}},
        "quality_metrics": {"score": 100.0},
        "resource_metrics": {"rss_mb": 10.0},
        "failing_sample_ids": [],
        "evaluated_sample_ids": ["sample-001"],
        "candidates": [
            {
                "name": "whisper-cpp",
                "timings": {"partial": {"p50": 1.0, "p95": 2.0, "p99": 3.0}},
                "quality_metrics": {"score": 100.0},
                "resource_metrics": {"rss_mb": 10.0},
                "failing_sample_ids": [],
            }
        ],
    }
    gate = {
        "protocol_version": 1,
        "stage": stage,
        "status": "selected",
        "winner": "whisper-cpp",
        "reasons": [],
        "fixture_manifest_sha256": fixture_hash,
        "selected_configuration": _configuration(stage),
    }
    selected = _selected_artifact(stage)
    inputs = materialize_trusted_inputs(tmp_path / "trusted", selected)
    run = create_report(
        tmp_path / "benchmarks/reports",
        datetime(2026, 7, 17, 0, 0, 9, tzinfo=UTC),
        environment,
        metrics,
        gate,
        selected,
        artifact_inputs=inputs,
    )
    return run, inputs


def test_report_promote_cli_shape(tmp_path: Path) -> None:
    run, inputs = _cli_report_run(tmp_path)
    artifact_id, trusted = next(iter(inputs.items()))
    decision = tmp_path / "config/decisions/asr.json"
    assert (
        report.main(
            [
                "promote",
                str(run),
                "--decision-out",
                str(decision),
                "--artifact-archive",
                f"{artifact_id}={trusted.archive_path}",
                "--artifact-root",
                f"{artifact_id}={trusted.extracted_root}",
            ]
        )
        == 0
    )
    assert decision.is_file()
    with pytest.raises(SystemExit):
        report.main(["promote-latest"])


@pytest.mark.parametrize("mutation", ["missing", "extra", "malformed", "duplicate"])
def test_report_promote_cli_rejects_invalid_runtime_artifact_inputs_without_paths(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    mutation: str,
) -> None:
    run, inputs = _cli_report_run(tmp_path)
    artifact_id, trusted = next(iter(inputs.items()))
    values = [
        "promote",
        str(run),
        "--decision-out",
        str(tmp_path / "decision.json"),
    ]
    if mutation == "missing":
        values += ["--artifact-archive", f"{artifact_id}={trusted.archive_path}"]
    elif mutation == "extra":
        values += [
            "--artifact-archive",
            f"{artifact_id}={trusted.archive_path}",
            "--artifact-root",
            f"{artifact_id}={trusted.extracted_root}",
            "--artifact-root",
            f"extra-id={trusted.extracted_root}",
        ]
    elif mutation == "malformed":
        values += ["--artifact-root", "missing-separator"]
    else:
        values += [
            "--artifact-archive",
            f"{artifact_id}={trusted.archive_path}",
            "--artifact-root",
            f"{artifact_id}={trusted.extracted_root}",
            "--artifact-root",
            f"{artifact_id}={trusted.extracted_root}",
        ]
    with pytest.raises(SystemExit) as raised:
        report.main(values)
    assert raised.value.code == 2
    captured = capsys.readouterr()
    assert str(trusted.extracted_root) not in captured.out + captured.err
    assert str(trusted.archive_path) not in captured.out + captured.err
    assert not (tmp_path / "decision.json").exists()


def test_profile_finalize_cli_shape_and_strict_arguments(tmp_path: Path) -> None:
    decisions, _ = build_promoted_decisions(tmp_path)
    output = tmp_path / "config/runtime-profile.json"
    assert (
        profile.main(["finalize", "--decisions", str(decisions), "--output", str(output)]) == 0
    )
    assert output.is_file()
    with pytest.raises(SystemExit):
        profile.main(["finalize", "--decisions", str(decisions), "--output", str(output), "extra"])
