import asyncio
import json
import math
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from copilot_service.bench import profile as profile_module
from copilot_service.bench.profile import ProfileFinalizationError, finalize_profile
from copilot_service.bench.report import compute_baseline_sha256, create_report, promote_run
from tests.fakes.clock import FakeClock
from tests.unit.bench.artifact_helpers import materialize_trusted_inputs


def _selected_artifact(stage: str) -> dict[str, object]:
    return {
        "schema_version": 1,
        "artifacts": [
            {
                "provenance_type": "model_data",
                "logical_artifact_id": f"{stage}-artifact",
                "source_revision": f"{stage}-full-revision",
                "export_recipe_sha256": "2" * 64,
                "distribution_zip": {"size": 100, "sha256": "3" * 64},
                "files": [
                    {"path": f"{stage}/member.bin", "size": 42, "sha256": "4" * 64}
                ],
                "license": {
                    "id": "Apache-2.0",
                    "text_sha256": "5" * 64,
                    "url": "https://www.apache.org/licenses/LICENSE-2.0.txt",
                },
            }
        ],
        "selected_members": [
            {
                "path": f"{stage}/member.bin",
                "size": 42,
                "sha256": "4" * 64,
                "provenance_type": "model_data",
                "artifact_id": f"{stage}-artifact",
                "distribution_zip_sha256": "3" * 64,
            }
        ],
    }


def _configuration(stage: str) -> dict[str, object]:
    if stage == "asr":
        return {
            "provider": "whisper-cpp",
            "model_id": "tiny",
            "revision": "asr-full-revision",
            "runtime_variant": "metal",
            "first_usable_partial_p95_ms": 90.0,
            "endpoint_silence_ms": 500,
            "minimum_speech_ms": 200,
            "confidence_threshold": 0.7,
            "reset_policy": "discard_pending",
        }
    if stage == "retrieval":
        return {
            "provider": "e5-hybrid",
            "model_id": "multilingual-e5-small",
            "revision": "retrieval-full-revision",
            "dense_dimension": 384,
            "tokenizer_revision": "tokenizer-full-revision",
            "document_normalization_schema_id": "normalized-document-v1",
            "chunk_schema_id": "chunk-v1",
            "sparse_encoder": "bm25",
            "sparse_schema_version": 1,
            "evidence_threshold": 0.75,
        }
    return {"provider": "qdrant-client-local", "index_schema_version": 1}


def build_promoted_decisions(root: Path) -> tuple[Path, Path]:
    decisions = root / "config/decisions"
    reports = root / "benchmarks/reports"
    baselines = root / "benchmarks/baselines"
    for second, stage in enumerate(("asr", "retrieval", "vector-store"), start=1):
        fixture_hash = str(second) * 64
        environment: dict[str, Any] = {
            "protocol_version": 1,
            "stage": stage,
            "started_at_utc": f"2026-07-17T00:00:0{second}Z",
            "os": "macOS",
            "os_build": "23C71",
            "chip": "arm64",
            "model_revisions": {stage: f"{stage}-full-revision"},
            "fixture_manifest_sha256": fixture_hash,
            "warmup_count": 2,
            "run_count": 10,
        }
        metrics = {
            "protocol_version": 1,
            "stage": stage,
            "timings": {"query_ms": {"p50": 1.0, "p95": 2.0, "p99": 3.0}},
            "quality_metrics": {"score": 100.0},
            "resource_metrics": {"rss_mb": 100.0},
            "failing_sample_ids": [],
            "evaluated_sample_ids": [f"{stage}-sample"],
            "candidates": [
                {
                    "name": _configuration(stage)["provider"],
                    "timings": {
                        "query_ms": {"p50": 1.0, "p95": 2.0, "p99": 3.0}
                    },
                    "quality_metrics": {"score": 100.0},
                    "resource_metrics": {"rss_mb": 100.0},
                    "failing_sample_ids": [],
                }
            ],
        }
        gate = {
            "protocol_version": 1,
            "stage": stage,
            "status": "selected",
            "winner": _configuration(stage)["provider"],
            "reasons": [],
            "fixture_manifest_sha256": fixture_hash,
            "selected_configuration": _configuration(stage),
        }
        selected = _selected_artifact(stage)
        inputs = materialize_trusted_inputs(
            root / "benchmarks/trusted" / stage, selected
        )
        run = create_report(
            reports,
            datetime(2026, 7, 17, 0, 0, second, tzinfo=UTC),
            environment,
            metrics,
            gate,
            selected,
            artifact_inputs=inputs,
        )
        promote_run(
            run,
            baselines,
            decisions / f"{stage}.json",
            artifact_inputs=inputs,
        )
    return decisions, baselines


def test_finalizes_only_exact_three_selected_verified_decisions(tmp_path: Path) -> None:
    decisions, _ = build_promoted_decisions(tmp_path)
    output = tmp_path / "config/runtime-profile.json"
    finalize_profile(decisions, output)
    profile = json.loads(output.read_text())
    assert profile["protocol_version"] == 1
    assert profile["asr"] == _configuration("asr")
    assert profile["embedding"] == _configuration("retrieval")
    assert profile["vector_store"] == _configuration("vector-store")
    assert set(profile["baseline_ids"]) == {"asr", "retrieval", "vector-store"}
    assert set(profile["selected_artifact_sha256"]) == {"asr", "retrieval", "vector-store"}
    assert set(profile["trusted_inventory_sha256"]) == {"asr", "retrieval", "vector-store"}


def test_tampered_trusted_inventory_hash_preserves_previous_profile(tmp_path: Path) -> None:
    decisions, _ = build_promoted_decisions(tmp_path)
    output = tmp_path / "config/runtime-profile.json"
    output.write_text("previous\n")
    decision_path = decisions / "asr.json"
    decision = json.loads(decision_path.read_text())
    decision["trusted_inventory_sha256"] = "0" * 64
    decision_path.write_text(json.dumps(decision), encoding="utf-8")
    with pytest.raises(ProfileFinalizationError, match="trusted|artifact|decision"):
        finalize_profile(decisions, output)
    assert output.read_text() == "previous\n"
    assert not list(output.parent.glob(".runtime-profile.json.*"))


@pytest.mark.parametrize("nonfinite", [math.nan, math.inf, -math.inf])
def test_nonfinite_profile_configuration_preserves_previous_profile(
    tmp_path: Path, nonfinite: float
) -> None:
    decisions, baselines = build_promoted_decisions(tmp_path)
    output = tmp_path / "config/runtime-profile.json"
    output.write_text("previous\n")
    decision_path = decisions / "asr.json"
    decision = json.loads(decision_path.read_text())
    baseline = baselines / decision["baseline_id"]
    gate_path = baseline / "gate.json"
    gate = json.loads(gate_path.read_text())
    gate["selected_configuration"]["first_usable_partial_p95_ms"] = nonfinite
    gate_path.write_text(json.dumps(gate, allow_nan=True), encoding="utf-8")
    environment = json.loads((baseline / "environment.json").read_text())
    digest = compute_baseline_sha256(baseline, environment["fixture_manifest_sha256"])
    renamed = baselines / digest[:12]
    baseline.rename(renamed)
    decision["baseline_id"] = digest[:12]
    decision["baseline_sha256"] = digest
    decision["selected_configuration"]["first_usable_partial_p95_ms"] = nonfinite
    decision_path.write_text(json.dumps(decision, allow_nan=True), encoding="utf-8")
    with pytest.raises(ProfileFinalizationError, match="finite|constant|JSON|decision"):
        finalize_profile(decisions, output)
    assert output.read_text() == "previous\n"
    assert not list(output.parent.glob(".runtime-profile.json.*"))


@pytest.mark.parametrize("existing_profile", [False, True])
def test_profile_parent_fsync_failure_restores_previous_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    existing_profile: bool,
) -> None:
    decisions, _ = build_promoted_decisions(tmp_path)
    output = tmp_path / "config/runtime-profile.json"
    if existing_profile:
        output.write_bytes(b"previous\n")
    original_fsync = profile_module.os.fsync
    failed = False

    def fail_first_parent_fsync(descriptor: int) -> None:
        nonlocal failed
        if stat.S_ISDIR(os.fstat(descriptor).st_mode) and not failed:
            failed = True
            raise OSError("injected profile parent fsync failure")
        original_fsync(descriptor)

    monkeypatch.setattr(profile_module.os, "fsync", fail_first_parent_fsync)
    with pytest.raises(ProfileFinalizationError, match="finalize|fsync|profile"):
        finalize_profile(decisions, output)
    if existing_profile:
        assert output.read_bytes() == b"previous\n"
    else:
        assert not output.exists()
    assert not list(output.parent.glob(".runtime-profile.json.*"))


def test_decision_and_runtime_profile_schemas_are_closed(tmp_path: Path) -> None:
    root = Path(__file__).parents[4] / "config"
    decision = json.loads((root / "decision.schema.json").read_text())
    runtime = json.loads((root / "runtime-profile.schema.json").read_text())
    assert decision["additionalProperties"] is False
    assert runtime["additionalProperties"] is False
    assert runtime["properties"]["asr"]["additionalProperties"] is False
    assert runtime["properties"]["embedding"]["additionalProperties"] is False
    assert len(decision["oneOf"]) == 6


@pytest.mark.parametrize(
    "mutation",
    ["missing", "extra", "blocked", "hash_mismatch", "baseline_extra", "swapped"],
)
def test_failure_leaves_previous_profile_untouched(tmp_path: Path, mutation: str) -> None:
    decisions, baselines = build_promoted_decisions(tmp_path)
    output = tmp_path / "config/runtime-profile.json"
    output.write_text("previous\n")
    asr_path = decisions / "asr.json"
    asr = json.loads(asr_path.read_text())
    if mutation == "missing":
        (decisions / "retrieval.json").unlink()
    elif mutation == "extra":
        (decisions / "extra.json").write_text("{}")
    elif mutation == "blocked":
        asr["status"] = "blocked_local_asr"
        asr["winner"] = None
        asr_path.write_text(json.dumps(asr))
    elif mutation == "hash_mismatch":
        asr["baseline_sha256"] = "0" * 64
        asr_path.write_text(json.dumps(asr))
    elif mutation == "baseline_extra":
        (baselines / asr["baseline_id"] / "extra.json").write_text("{}")
    else:
        retrieval_path = decisions / "retrieval.json"
        retrieval = retrieval_path.read_text()
        retrieval_path.write_text(asr_path.read_text())
        asr_path.write_text(retrieval)
    with pytest.raises(ProfileFinalizationError):
        finalize_profile(decisions, output)
    assert output.read_text() == "previous\n"
    assert not list(output.parent.glob(".runtime-profile.json.*"))


@pytest.mark.parametrize("mutation", ["fixture_identity", "metrics_stage", "metrics_protocol"])
def test_rejects_cross_file_baseline_identity_mismatch(tmp_path: Path, mutation: str) -> None:
    decisions, baselines = build_promoted_decisions(tmp_path)
    decision_path = decisions / "asr.json"
    decision = json.loads(decision_path.read_text())
    baseline = baselines / decision["baseline_id"]
    if mutation == "fixture_identity":
        gate_path = baseline / "gate.json"
        gate = json.loads(gate_path.read_text())
        gate["fixture_manifest_sha256"] = "f" * 64
        gate_path.write_text(json.dumps(gate, sort_keys=True, indent=2) + "\n")
        environment = json.loads((baseline / "environment.json").read_text())
        digest = compute_baseline_sha256(baseline, environment["fixture_manifest_sha256"])
        renamed = baselines / digest[:12]
        baseline.rename(renamed)
        decision["baseline_id"] = digest[:12]
        decision["baseline_sha256"] = digest
        decision_path.write_text(json.dumps(decision))
    else:
        metrics_path = baseline / "metrics.json"
        metrics = json.loads(metrics_path.read_text())
        metrics["stage" if mutation == "metrics_stage" else "protocol_version"] = (
            "retrieval" if mutation == "metrics_stage" else 2
        )
        metrics_path.write_text(json.dumps(metrics))
    with pytest.raises(ProfileFinalizationError):
        finalize_profile(decisions, tmp_path / "config/runtime-profile.json")


def test_boolean_index_schema_version_preserves_previous_profile(tmp_path: Path) -> None:
    decisions, baselines = build_promoted_decisions(tmp_path)
    output = tmp_path / "config/runtime-profile.json"
    output.write_text("previous\n")
    decision_path = decisions / "vector-store.json"
    decision = json.loads(decision_path.read_text())
    baseline = baselines / decision["baseline_id"]
    gate_path = baseline / "gate.json"
    gate = json.loads(gate_path.read_text())
    gate["selected_configuration"]["index_schema_version"] = True
    gate_path.write_text(json.dumps(gate, sort_keys=True, indent=2) + "\n")
    environment = json.loads((baseline / "environment.json").read_text())
    digest = compute_baseline_sha256(baseline, environment["fixture_manifest_sha256"])
    renamed = baselines / digest[:12]
    baseline.rename(renamed)
    decision["baseline_id"] = digest[:12]
    decision["baseline_sha256"] = digest
    decision["selected_configuration"]["index_schema_version"] = True
    decision_path.write_text(json.dumps(decision))

    with pytest.raises(ProfileFinalizationError, match="schema|index"):
        finalize_profile(decisions, output)
    assert output.read_text() == "previous\n"
    assert not list(output.parent.glob(".runtime-profile.json.*"))


async def test_fake_clock_wakes_only_reached_deadlines_without_wall_sleep() -> None:
    clock = FakeClock(start_monotonic_ns=10, start_wall=datetime(2026, 7, 17, tzinfo=UTC))
    woke: list[int] = []

    async def waiter(deadline: int) -> None:
        await clock.sleep_until(deadline)
        woke.append(deadline)

    tasks = [asyncio.create_task(waiter(1_000_000_010)), asyncio.create_task(waiter(2_000_000_010))]
    await asyncio.sleep(0)
    await clock.advance_and_run(1.0)
    assert woke == [1_000_000_010]
    clock.advance_ms(999)
    await asyncio.sleep(0)
    assert woke == [1_000_000_010]
    await clock.advance_and_run(0.001)
    assert woke == [1_000_000_010, 2_000_000_010]
    assert clock.wall_now() == datetime(2026, 7, 17, 0, 0, 2, tzinfo=UTC)
    await asyncio.gather(*tasks)
