from __future__ import annotations

import hashlib
import importlib.util
import json
import signal
from pathlib import Path
from types import ModuleType

import pytest


SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "validation" / "run-soak.py"


def load_runner() -> ModuleType:
    spec = importlib.util.spec_from_file_location("run_soak", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sample(
    monotonic_nanos: int,
    native_rss_mib: float,
    service_rss_mib: float | None = None,
) -> dict[str, object]:
    return {
        "monotonic_nanos": monotonic_nanos,
        "native_rss_mib": native_rss_mib,
        "service_rss_mib": (
            native_rss_mib if service_rss_mib is None else service_rss_mib
        ),
        "queue_depth": 0,
        "orphan_connections": 0,
    }


def sampling_plan(
    *,
    duration_seconds: float,
    sample_interval_seconds: float,
    sample_tolerance_seconds: float,
) -> dict[str, float]:
    return {
        "duration_seconds": duration_seconds,
        "sample_interval_seconds": sample_interval_seconds,
        "sample_tolerance_seconds": sample_tolerance_seconds,
    }


def workload(*, executed_turn_count: int = 4) -> dict[str, int]:
    return {
        "warmup_turn_count": 5,
        "successful_warmup_turn_count": 5,
        "executed_turn_count": executed_turn_count,
        "successful_turn_count": executed_turn_count,
        "retained_request_count": 1,
    }


def request_record() -> dict[str, object]:
    return {
        "correlation_id": "turn-001",
        "last_valid_remote_sample_nanos": 1_000_000,
        "first_complete_speakable_sentence_nanos": 2_000_000,
        "timing_origin": "swift_native",
        "stage_durations_ms": {"query_embedding": 1.0},
        "provider_ids": {"llm": "scripted-streaming-fake"},
        "model_ids": {"llm": "scripted-streaming-model"},
        "counts": {
            "query_embedding_calls": 1,
            "retrieval_generations": 1,
            "citation_integrity_checks": 1,
            "stale_ui_updates": 0,
            "external_source_count": 1,
            "evidence_detail_count": 1,
            "rendered_evidence_detail_count": 1,
        },
        "fake": True,
        "status": "complete",
        "degraded": False,
        "fabricated_citation_count": 0,
        "scanner_finding_count": 0,
    }


def test_each_native_report_requires_two_strictly_ordered_samples() -> None:
    runner = load_runner()

    with pytest.raises(runner.SoakValidationError, match="resource_samples_insufficient"):
        runner.validate_resource_samples([sample(1, 10.0)])


def test_native_rss_gate_uses_all_sample_linear_regression() -> None:
    runner = load_runner()
    samples = [
        sample(index * 30_000_000_000, index * 0.25) for index in range(241)
    ]
    samples.append(sample(7_200_100_000_000, 60.000_833_333_333_33))

    gate = runner.evaluate_soak(
        samples,
        sampling_plan=sampling_plan(
            duration_seconds=7_200.0,
            sample_interval_seconds=30.0,
            sample_tolerance_seconds=3.0,
        ),
        release_soak_min_duration_seconds=7_200.0,
        required_duration_seconds=7_200.0,
        wall_clock_elapsed_seconds=7_200.0,
        rss_slope_max_mib_min=0.49,
    )

    assert gate["native_rss_slope_mib_min"] == pytest.approx(0.5)
    assert "native_rss_slope_above_gate" in gate["reasons"]


def test_service_rss_has_an_independent_release_gate() -> None:
    runner = load_runner()
    samples = [
        sample(index * 30_000_000_000, 10.0, index * 0.25)
        for index in range(241)
    ]
    samples.append(sample(7_200_100_000_000, 10.0, 60.000_833_333_333_33))

    gate = runner.evaluate_soak(
        samples,
        sampling_plan=sampling_plan(
            duration_seconds=7_200.0,
            sample_interval_seconds=30.0,
            sample_tolerance_seconds=3.0,
        ),
        release_soak_min_duration_seconds=7_200.0,
        required_duration_seconds=7_200.0,
        wall_clock_elapsed_seconds=7_200.0,
        rss_slope_max_mib_min=0.49,
    )

    assert gate["native_rss_slope_mib_min"] == pytest.approx(0.0)
    assert gate["service_rss_slope_mib_min"] == pytest.approx(0.5)
    assert "service_rss_slope_above_gate" in gate["reasons"]


def test_short_success_is_smoke_only_and_never_release_eligible() -> None:
    runner = load_runner()
    samples = [sample(index * 250_000_000, 10.0) for index in range(5)]
    samples.append(sample(1_100_000_000, 10.0))

    gate = runner.evaluate_soak(
        samples,
        sampling_plan=sampling_plan(
            duration_seconds=1.0,
            sample_interval_seconds=0.25,
            sample_tolerance_seconds=0.05,
        ),
        release_soak_min_duration_seconds=7_200.0,
        required_duration_seconds=1.0,
        wall_clock_elapsed_seconds=1.0,
        rss_slope_max_mib_min=1.0,
    )

    assert gate["status"] == "passed_smoke"
    assert gate["release_soak_eligible"] is False
    assert gate["expected_sample_count"] == 6
    assert gate["observed_sample_count"] == 6


def test_short_smoke_reports_startup_rss_slope_without_applying_release_gate() -> None:
    runner = load_runner()
    samples = [sample(index * 250_000_000, 10.0 + index) for index in range(5)]
    samples.append(sample(1_100_000_000, 15.0))

    gate = runner.evaluate_soak(
        samples,
        sampling_plan=sampling_plan(
            duration_seconds=1.0,
            sample_interval_seconds=0.25,
            sample_tolerance_seconds=0.05,
        ),
        release_soak_min_duration_seconds=7_200.0,
        required_duration_seconds=1.0,
        wall_clock_elapsed_seconds=1.0,
        rss_slope_max_mib_min=1.0,
    )

    assert gate["native_rss_slope_mib_min"] > 1.0
    assert gate["service_rss_slope_mib_min"] > 1.0
    assert gate["status"] == "passed_smoke"
    assert gate["reasons"] == []
    assert gate["release_soak_eligible"] is False


def test_complete_two_hour_plan_can_be_release_soak_eligible() -> None:
    runner = load_runner()
    samples = [sample(index * 30_000_000_000, 10.0) for index in range(241)]
    samples.append(sample(7_200_100_000_000, 10.0))

    gate = runner.evaluate_soak(
        samples,
        sampling_plan=sampling_plan(
            duration_seconds=7_200.0,
            sample_interval_seconds=30.0,
            sample_tolerance_seconds=3.0,
        ),
        release_soak_min_duration_seconds=7_200.0,
        required_duration_seconds=7_200.0,
        wall_clock_elapsed_seconds=7_200.0,
        rss_slope_max_mib_min=1.0,
    )

    assert gate["status"] == "passed_soak"
    assert gate["release_soak_eligible"] is True
    assert gate["expected_sample_count"] == 242
    assert gate["observed_sample_count"] == 242


def test_wall_clock_shorter_than_requested_duration_fails_closed() -> None:
    runner = load_runner()
    samples = [sample(index * 250_000_000, 10.0) for index in range(5)]
    samples.append(sample(1_100_000_000, 10.0))

    gate = runner.evaluate_soak(
        samples,
        sampling_plan=sampling_plan(
            duration_seconds=1.0,
            sample_interval_seconds=0.25,
            sample_tolerance_seconds=0.05,
        ),
        release_soak_min_duration_seconds=7_200.0,
        required_duration_seconds=1.0,
        wall_clock_elapsed_seconds=0.90,
        rss_slope_max_mib_min=1.0,
    )

    assert gate["status"] == "failed"
    assert gate["wall_clock_elapsed_seconds"] == pytest.approx(0.90)
    assert "wall_clock_duration_incomplete" in gate["reasons"]


def test_missing_or_late_sampling_period_fails_closed(
) -> None:
    runner = load_runner()
    samples = [
        sample(0, 10.0),
        sample(250_000_000, 10.0),
        sample(500_000_000, 10.0),
        sample(800_000_001, 10.0),
        sample(1_000_000_000, 10.0),
        sample(1_100_000_000, 10.0),
    ]

    with pytest.raises(runner.SoakValidationError, match="resource_sample_cadence_invalid"):
        runner.evaluate_soak(
            samples,
            sampling_plan=sampling_plan(
                duration_seconds=1.0,
                sample_interval_seconds=0.25,
                sample_tolerance_seconds=0.05,
            ),
            release_soak_min_duration_seconds=7_200.0,
            required_duration_seconds=1.0,
            wall_clock_elapsed_seconds=1.0,
            rss_slope_max_mib_min=1.0,
        )


def test_clustered_samples_cannot_satisfy_an_absolute_sampling_plan() -> None:
    runner = load_runner()
    samples = [
        sample(0, 10.0),
        sample(50_000_000, 10.0),
        sample(350_000_000, 10.0),
        sample(650_000_000, 10.0),
        sample(950_000_000, 10.0),
        sample(1_100_000_000, 10.0),
    ]

    with pytest.raises(runner.SoakValidationError, match="resource_sample_cadence_invalid"):
        runner.evaluate_soak(
            samples,
            sampling_plan=sampling_plan(
                duration_seconds=1.0,
                sample_interval_seconds=0.25,
                sample_tolerance_seconds=0.05,
            ),
            release_soak_min_duration_seconds=7_200.0,
            required_duration_seconds=1.0,
            wall_clock_elapsed_seconds=1.0,
            rss_slope_max_mib_min=1.0,
        )


def test_teardown_sample_cannot_precede_the_planned_duration() -> None:
    runner = load_runner()
    samples = [
        sample(0, 10.0),
        sample(250_000_000, 10.0),
        sample(500_000_000, 10.0),
        sample(750_000_000, 10.0),
        sample(950_000_000, 10.0),
        sample(980_000_000, 10.0),
    ]

    with pytest.raises(runner.SoakValidationError, match="resource_sample_cadence_invalid"):
        runner.evaluate_soak(
            samples,
            sampling_plan=sampling_plan(
                duration_seconds=1.0,
                sample_interval_seconds=0.25,
                sample_tolerance_seconds=0.05,
            ),
            release_soak_min_duration_seconds=7_200.0,
            required_duration_seconds=1.0,
            wall_clock_elapsed_seconds=1.0,
            rss_slope_max_mib_min=1.0,
        )


def test_two_hour_report_missing_one_scheduled_or_probe_sample_fails_closed() -> None:
    runner = load_runner()
    samples = [sample(index * 30_000_000_000, 10.0) for index in range(241)]

    with pytest.raises(runner.SoakValidationError, match="resource_sample_count_invalid"):
        runner.evaluate_soak(
            samples,
            sampling_plan=sampling_plan(
                duration_seconds=7_200.0,
                sample_interval_seconds=30.0,
                sample_tolerance_seconds=3.0,
            ),
            release_soak_min_duration_seconds=7_200.0,
            required_duration_seconds=7_200.0,
            wall_clock_elapsed_seconds=7_200.0,
            rss_slope_max_mib_min=1.0,
        )


def test_sampling_plan_rejects_extra_unscheduled_samples() -> None:
    runner = load_runner()
    samples = [sample(index * 250_000_000, 10.0) for index in range(7)]

    with pytest.raises(runner.SoakValidationError, match="resource_sample_count_invalid"):
        runner.evaluate_soak(
            samples,
            sampling_plan=sampling_plan(
                duration_seconds=1.0,
                sample_interval_seconds=0.25,
                sample_tolerance_seconds=0.05,
            ),
            release_soak_min_duration_seconds=7_200.0,
            required_duration_seconds=1.0,
            wall_clock_elapsed_seconds=1.5,
            rss_slope_max_mib_min=1.0,
        )


def test_soak_hard_gates_reject_an_overwide_smoke_tolerance() -> None:
    runner = load_runner()
    gates = {
        "rss_slope_max_mib_min": 1.0,
        "soak_duration_min_seconds": 7_200.0,
        "soak_sample_interval_seconds": 30.0,
        "soak_sample_tolerance_fraction": 0.1,
        "soak_smoke_tolerance_min_seconds": 1_000.0,
    }

    with pytest.raises(runner.SoakValidationError, match="hard_gates_invalid"):
        runner._validate_soak_hard_gates(gates)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("rss_slope_max_mib_min", 1.000_001),
        ("soak_duration_min_seconds", 7_199.999),
        ("soak_duration_min_seconds", 7_200.001),
    ],
)
def test_soak_hard_gates_cannot_weaken_or_move_the_fixed_release_baseline(
    field: str,
    value: float,
) -> None:
    runner = load_runner()
    gates = {
        "rss_slope_max_mib_min": 1.0,
        "soak_duration_min_seconds": 7_200.0,
        "soak_sample_interval_seconds": 30.0,
        "soak_sample_tolerance_fraction": 0.1,
        "soak_smoke_tolerance_min_seconds": 0.05,
    }
    gates[field] = value

    with pytest.raises(runner.SoakValidationError, match="hard_gates_invalid"):
        runner._validate_soak_hard_gates(gates)


def test_non_finite_rss_regression_fails_before_gate_serialization() -> None:
    runner = load_runner()
    samples = [
        sample(
            index * 250_000_000,
            1e308 if index % 2 == 0 else 0.0,
            1e308 if index % 2 == 1 else 0.0,
        )
        for index in range(5)
    ]
    samples.append(sample(1_100_000_000, 1e308, 1e308))

    with pytest.raises(runner.SoakValidationError, match="resource_rss_slope_invalid"):
        runner.evaluate_soak(
            samples,
            sampling_plan=sampling_plan(
                duration_seconds=1.0,
                sample_interval_seconds=0.25,
                sample_tolerance_seconds=0.05,
            ),
            release_soak_min_duration_seconds=7_200.0,
            required_duration_seconds=1.0,
            wall_clock_elapsed_seconds=1.0,
            rss_slope_max_mib_min=1.0,
        )


def test_content_safe_json_writer_rejects_nan(tmp_path: Path) -> None:
    runner = load_runner()
    target = tmp_path / "gate.json"

    with pytest.raises(runner.SoakValidationError, match="report_non_finite"):
        runner._write(target, {"rss_slope": float("nan")})

    assert not target.exists()


def test_artifact_commit_failure_never_publishes_a_passed_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    output = tmp_path / "output"
    output.mkdir()
    original_write = runner._write

    def fail_workload(path: Path, value: object) -> None:
        if path.name == "workload.json":
            raise OSError("injected write failure")
        original_write(path, value)

    monkeypatch.setattr(runner, "_write", fail_workload)

    with pytest.raises(OSError, match="injected write failure"):
        runner._commit_artifacts(
            output,
            samples={"schema_version": 1, "samples": []},
            gate={"schema_version": 1, "status": "passed_soak"},
            workload={"schema_version": 1, "turn_count": 1},
        )

    assert not (output / "gate.json").exists()
    assert not any(path.name.startswith(".staging-") for path in output.iterdir())


def test_interrupt_after_gate_replace_removes_the_completion_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    output = tmp_path / "output"
    output.mkdir()
    sync_count = 0

    def interrupt_post_gate_directory_sync(path: Path) -> None:
        nonlocal sync_count
        sync_count += 1
        if sync_count == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(runner, "_fsync_directory", interrupt_post_gate_directory_sync)

    with pytest.raises(KeyboardInterrupt):
        runner._commit_artifacts(
            output,
            samples={"schema_version": 1, "samples": []},
            gate={"schema_version": 1, "status": "passed_soak"},
            workload={"schema_version": 1, "turn_count": 1},
        )

    assert not (output / "gate.json").exists()


def test_exit_status_requires_release_soak_for_every_two_hour_or_longer_run() -> None:
    runner = load_runner()

    assert runner._gate_exit_code("passed_smoke", required_duration_seconds=1.0) == 0
    assert runner._gate_exit_code("passed_soak", required_duration_seconds=1.0) == 1
    assert runner._gate_exit_code("passed_soak", required_duration_seconds=7_200.0) == 0
    assert runner._gate_exit_code("passed_smoke", required_duration_seconds=7_200.0) == 1
    assert runner._gate_exit_code("passed_smoke", required_duration_seconds=8_000.0) == 1


def test_sampling_plan_metadata_must_match_the_validated_config() -> None:
    runner = load_runner()

    assert runner.validate_sampling_plan(
        sampling_plan(
            duration_seconds=1.0,
            sample_interval_seconds=0.25,
            sample_tolerance_seconds=0.05,
        ),
        duration_seconds=1.0,
        sample_interval_seconds=0.25,
        sample_tolerance_seconds=0.05,
    )["duration_seconds"] == 1.0
    with pytest.raises(runner.SoakValidationError, match="soak_sampling_plan_invalid"):
        runner.validate_sampling_plan(
            sampling_plan(
                duration_seconds=1.0,
                sample_interval_seconds=0.5,
                sample_tolerance_seconds=0.05,
            ),
            duration_seconds=1.0,
            sample_interval_seconds=0.25,
            sample_tolerance_seconds=0.05,
        )


def test_soak_workload_is_bound_to_the_sampling_plan_and_retained_request() -> None:
    runner = load_runner()

    assert runner.validate_soak_workload(
        workload(executed_turn_count=4),
        turn_count=1,
        expected_sample_count=6,
        observed_sample_count=6,
    ) == workload(executed_turn_count=4)


@pytest.mark.parametrize(
    ("value", "turn_count", "observed_sample_count"),
    [
        (workload(executed_turn_count=4), 0, 6),
        ({**workload(executed_turn_count=4), "warmup_turn_count": 0}, 1, 6),
        (
            {**workload(executed_turn_count=4), "successful_warmup_turn_count": 4},
            1,
            6,
        ),
        ({**workload(executed_turn_count=4), "retained_request_count": 0}, 1, 6),
        ({**workload(executed_turn_count=4), "successful_turn_count": 3}, 1, 6),
        (workload(executed_turn_count=3), 1, 6),
        (workload(executed_turn_count=5), 1, 6),
        (workload(executed_turn_count=5), 1, 7),
    ],
)
def test_soak_workload_rejects_zero_or_unbound_turn_counts(
    value: dict[str, int],
    turn_count: int,
    observed_sample_count: int,
) -> None:
    runner = load_runner()

    with pytest.raises(runner.SoakValidationError, match="soak_workload_invalid"):
        runner.validate_soak_workload(
            value,
            turn_count=turn_count,
            expected_sample_count=6,
            observed_sample_count=observed_sample_count,
        )


@pytest.mark.parametrize(
    "samples",
    [
        None,
        [],
        [sample(1, 1.0), sample(1, 1.0)],
        [sample(2, 1.0), sample(1, 1.0)],
        [{**sample(1, 1.0), "extra": 0}, sample(2, 1.0)],
        [
            {key: value for key, value in sample(1, 1.0).items() if key != "queue_depth"},
            sample(2, 1.0),
        ],
        [sample(1, float("nan")), sample(2, 1.0)],
        [sample(1, float("inf")), sample(2, 1.0)],
        [
            {
                "monotonic_nanos": 1,
                "rss_mib": 1.0,
                "queue_depth": 0,
                "orphan_connections": 0,
            },
            sample(2, 1.0),
        ],
    ],
)
def test_resource_sample_validation_fails_closed(samples: object) -> None:
    runner = load_runner()

    with pytest.raises(runner.SoakValidationError):
        runner.validate_resource_samples(samples)


def test_process_identity_requires_one_positive_native_and_service_process() -> None:
    runner = load_runner()

    assert runner.validate_soak_process_identity(
        {
            "native_process_id": 10,
            "service_process_id": 11,
            "service_process_generation": 1,
            "service_start_count": 1,
            "service_exit_attested": True,
        },
        expected_native_process_id=10,
    ) == {
        "native_process_id": 10,
        "service_process_id": 11,
        "service_process_generation": 1,
        "service_start_count": 1,
        "service_exit_attested": True,
    }
    with pytest.raises(runner.SoakValidationError, match="soak_process_identity_invalid"):
        runner.validate_soak_process_identity(
            {
                "native_process_id": 10,
                "service_process_id": 11,
                "service_process_generation": 1,
                "service_start_count": 2,
                "service_exit_attested": True,
            },
            expected_native_process_id=10,
        )


@pytest.mark.parametrize(
    "identity",
    [
        {
            "native_process_id": 12,
            "service_process_id": 11,
            "service_process_generation": 1,
            "service_start_count": 1,
            "service_exit_attested": True,
        },
        {
            "native_process_id": 10,
            "service_process_id": 10,
            "service_process_generation": 1,
            "service_start_count": 1,
            "service_exit_attested": True,
        },
        {
            "native_process_id": 10,
            "service_process_id": 11,
            "service_process_generation": 1,
            "service_start_count": 1,
            "service_exit_attested": False,
        },
    ],
)
def test_process_identity_is_bound_to_popen_and_attested_service_exit(
    identity: dict[str, object],
) -> None:
    runner = load_runner()

    with pytest.raises(runner.SoakValidationError, match="soak_process_identity_invalid"):
        runner.validate_soak_process_identity(
            identity,
            expected_native_process_id=10,
        )


def test_release_driver_hash_pin_is_required_and_strict() -> None:
    runner = load_runner()
    actual = "a" * 64

    assert runner._resolve_driver_hash_pin(
        None,
        actual_sha256=actual,
        required_duration_seconds=1.0,
    ) == actual
    assert runner._resolve_driver_hash_pin(
        actual,
        actual_sha256=actual,
        required_duration_seconds=7_200.0,
    ) == actual
    for value in (None, "A" * 64, "a" * 63, "b" * 64):
        with pytest.raises(runner.SoakValidationError, match="driver_hash_pin_invalid"):
            runner._resolve_driver_hash_pin(
                value,
                actual_sha256=actual,
                required_duration_seconds=7_200.0,
            )


def test_driver_hash_is_rechecked_after_process_exit(tmp_path: Path) -> None:
    runner = load_runner()
    driver = tmp_path / "driver"
    driver.write_bytes(b"before")
    pinned = hashlib.sha256(b"before").hexdigest()
    driver.write_bytes(b"after")

    with pytest.raises(runner.SoakValidationError, match="driver_hash_changed"):
        runner._verify_driver_hash_after_exit(driver, pinned)


def test_service_exit_check_fails_closed_for_alive_or_unobservable_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()

    def missing_process(pid: int, signal: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(runner.os, "kill", missing_process)
    runner._attest_service_process_exit(101)

    monkeypatch.setattr(runner.os, "kill", lambda pid, signal: None)
    with pytest.raises(runner.SoakValidationError, match="service_process_still_alive"):
        runner._attest_service_process_exit(101)

    def inaccessible_process(pid: int, signal: int) -> None:
        raise PermissionError

    monkeypatch.setattr(runner.os, "kill", inaccessible_process)
    with pytest.raises(runner.SoakValidationError, match="service_exit_unconfirmed"):
        runner._attest_service_process_exit(101)


def test_driver_interrupt_terminates_the_bound_process_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    group_signals: list[tuple[int, int]] = []
    direct_signals: list[str] = []
    group_alive = True

    class InterruptingProcess:
        pid = 321

        def wait(self, timeout: float | None = None) -> int:
            nonlocal group_alive
            if timeout is None:
                raise KeyboardInterrupt
            group_alive = False
            return 0

        def poll(self) -> int | None:
            return 0 if not group_alive else None

        def terminate(self) -> None:
            direct_signals.append("terminate")

        def kill(self) -> None:
            direct_signals.append("kill")

    def killpg(process_group_id: int, signal_number: int) -> None:
        nonlocal group_alive
        group_signals.append((process_group_id, signal_number))
        if signal_number == 0:
            if not group_alive:
                raise ProcessLookupError
            return
        if signal_number == signal.SIGTERM:
            group_alive = False

    monkeypatch.setattr(runner.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(runner.os, "getpgrp", lambda: 999)
    monkeypatch.setattr(runner.os, "killpg", killpg)

    with pytest.raises(KeyboardInterrupt):
        runner._wait_for_driver(InterruptingProcess())

    assert (321, signal.SIGTERM) in group_signals
    assert direct_signals == []


def test_driver_interrupt_escalates_a_stuck_process_group_to_sigkill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    group_signals: list[tuple[int, int]] = []
    direct_signals: list[str] = []
    group_alive = True

    class InterruptingProcess:
        pid = 321

        def wait(self, timeout: float | None = None) -> int:
            if timeout is None:
                raise KeyboardInterrupt
            raise AssertionError("group cleanup must not wait only for the leader")

        def poll(self) -> None:
            return None

        def terminate(self) -> None:
            direct_signals.append("terminate")

        def kill(self) -> None:
            direct_signals.append("kill")

    def killpg(process_group_id: int, signal_number: int) -> None:
        nonlocal group_alive
        group_signals.append((process_group_id, signal_number))
        if signal_number == 0:
            if not group_alive:
                raise ProcessLookupError
            return
        if signal_number == signal.SIGKILL:
            group_alive = False

    monkeypatch.setattr(runner.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(runner.os, "getpgrp", lambda: 999)
    monkeypatch.setattr(runner.os, "killpg", killpg)
    monkeypatch.setattr(
        runner,
        "_PROCESS_GROUP_SHUTDOWN_TIMEOUT_SECONDS",
        0.0,
        raising=False,
    )

    with pytest.raises(KeyboardInterrupt):
        runner._wait_for_driver(InterruptingProcess())

    assert (321, signal.SIGTERM) in group_signals
    assert (321, signal.SIGKILL) in group_signals
    assert direct_signals == []


def test_normal_driver_exit_with_live_descendants_cleans_group_and_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    group_signals: list[tuple[int, int]] = []
    group_alive = True

    class ExitedProcess:
        pid = 321

        def wait(self) -> int:
            return 0

        def poll(self) -> int:
            return 0

    def killpg(process_group_id: int, signal_number: int) -> None:
        nonlocal group_alive
        group_signals.append((process_group_id, signal_number))
        if signal_number == 0:
            if not group_alive:
                raise ProcessLookupError
            return
        if signal_number == signal.SIGTERM:
            group_alive = False

    monkeypatch.setattr(runner.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(runner.os, "getpgrp", lambda: 999)
    monkeypatch.setattr(runner.os, "killpg", killpg)

    with pytest.raises(runner.SoakValidationError, match="driver_process_group_not_drained"):
        runner._wait_for_driver(ExitedProcess())

    assert (321, signal.SIGTERM) in group_signals


def test_driver_process_group_binding_rejects_the_current_process_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    group_signals: list[tuple[int, int]] = []

    class Process:
        pid = 321

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

    monkeypatch.setattr(runner.os, "getpgid", lambda pid: 999)
    monkeypatch.setattr(runner.os, "getpgrp", lambda: 999)
    monkeypatch.setattr(
        runner.os,
        "killpg",
        lambda process_group_id, signal_number: group_signals.append(
            (process_group_id, signal_number)
        ),
    )

    with pytest.raises(runner.SoakValidationError, match="driver_process_group_invalid"):
        runner._wait_for_driver(Process())

    assert group_signals == []


def test_soak_main_launches_one_driver_for_the_entire_duration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    repository = tmp_path / "repository"
    config_path = repository / "benchmarks" / "config" / "e2e.yaml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        "\n".join(
            [
                "schema_version: 1",
                "native_driver: native-driver",
                "service_root: python-service",
                "fixture_manifest: fixture.json",
                "hard_gates:",
                "  rss_slope_max_mib_min: 1.0",
                "  soak_duration_min_seconds: 7200.0",
                "  soak_sample_interval_seconds: 30.0",
                "  soak_sample_tolerance_fraction: 0.1",
                "  soak_smoke_tolerance_min_seconds: 0.05",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    driver_path = repository / "native-driver"
    driver_path.write_bytes(b"driver-binary")
    driver_sha256 = hashlib.sha256(b"driver-binary").hexdigest()
    output = tmp_path / "output"
    calls: list[list[str]] = []
    popen_options: list[dict[str, object]] = []
    raw_reports: list[Path] = []
    service_exit_checks: list[int] = []
    clock_values = iter([100.0, 101.0])

    class FakePopen:
        pid = 100

        def __init__(self, command: list[str], **options: object) -> None:
            calls.append(command)
            popen_options.append(options)
            report_path = Path(command[command.index("--report") + 1])
            raw_reports.append(report_path)
            report_path.write_text(
                json.dumps({
                    "scenarios": ["full-stack-fixture"],
                    "warmup_repetitions": 5,
                    "measured_repetitions": 1,
                    "measurements": [
                        {"readyMilliseconds": 1.0, "recoveryMilliseconds": 1.0}
                    ],
                    "ready_p95_milliseconds": None,
                    "recovery_p95_milliseconds": None,
                    "provider_id": "scripted-streaming-fake",
                    "fake": True,
                    "timing_origin": "swift_native",
                    "launch_mode": "deterministic_fixture",
                    "runtime_validation_status": "provisional_unvalidated",
                    "release_eligible": False,
                    "turn_count": 1,
                    "requests": [request_record()],
                    "resource_samples": [
                        sample(1_000_000_000, 10.0),
                        sample(1_250_000_000, 10.0),
                        sample(1_500_000_000, 10.0),
                        sample(1_750_000_000, 10.0),
                        sample(2_000_000_000, 10.0),
                        sample(2_100_000_000, 10.0),
                    ],
                    "soak_sampling_plan": sampling_plan(
                        duration_seconds=1.0,
                        sample_interval_seconds=0.25,
                        sample_tolerance_seconds=0.05,
                    ),
                    "soak_process_identity": {
                        "native_process_id": 100,
                        "service_process_id": 101,
                        "service_process_generation": 1,
                        "service_start_count": 1,
                        "service_exit_attested": True,
                    },
                    "soak_workload": workload(executed_turn_count=4),
                }),
                encoding="utf-8",
            )

        def wait(self) -> int:
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(runner.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(runner.os, "getpgrp", lambda: 999)
    monkeypatch.setattr(
        runner.os,
        "killpg",
        lambda process_group_id, signal_number: (_ for _ in ()).throw(
            ProcessLookupError
        ),
    )
    monkeypatch.setattr(runner.time, "monotonic", lambda: next(clock_values))
    monkeypatch.setattr(
        runner,
        "_attest_service_process_exit",
        lambda pid: service_exit_checks.append(pid),
    )

    assert runner.main(
        ["--duration", "1s", "--config", str(config_path), "--output", str(output)]
    ) == 0
    assert len(calls) == 1
    assert popen_options[0]["start_new_session"] is True
    assert service_exit_checks == [101]
    assert calls[0][calls[0].index("--soak-duration-seconds") + 1] == "1.0"
    assert calls[0][calls[0].index("--soak-sample-interval-seconds") + 1] == "0.25"
    assert calls[0][calls[0].index("--soak-sample-tolerance-seconds") + 1] == "0.05"
    gate = json.loads((output / "gate.json").read_text(encoding="utf-8"))
    assert gate["content_safe"] is True
    assert gate["status"] == "passed_smoke"
    assert gate["release_soak_eligible"] is False
    assert gate["wall_clock_elapsed_seconds"] == pytest.approx(1.0)
    assert gate["native_driver_sha256"] == driver_sha256
    assert gate["driver_hash_pin_enforced"] is False
    assert gate["enforced_hard_gates"]["rss_slope_max_mib_min"] == 1.0
    assert not (output / "native.json").exists()
    assert raw_reports and not raw_reports[0].exists()
    assert json.loads((output / "workload.json").read_text(encoding="utf-8")) == {
        "executed_turn_count": 4,
        "retained_request_count": 1,
        "schema_version": 1,
        "successful_turn_count": 4,
        "successful_warmup_turn_count": 5,
        "turn_count": 1,
        "warmup_turn_count": 5,
    }
    assert {item.name for item in output.iterdir()} == {
        "gate.json",
        "samples.json",
        "workload.json",
    }


def test_soak_main_removes_raw_report_when_validation_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = load_runner()
    repository = tmp_path / "repository"
    config_path = repository / "benchmarks" / "config" / "e2e.yaml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        "\n".join(
            [
                "schema_version: 1",
                "native_driver: native-driver",
                "service_root: python-service",
                "fixture_manifest: fixture.json",
                "hard_gates:",
                "  rss_slope_max_mib_min: 1.0",
                "  soak_duration_min_seconds: 7200.0",
                "  soak_sample_interval_seconds: 30.0",
                "  soak_sample_tolerance_fraction: 0.1",
                "  soak_smoke_tolerance_min_seconds: 0.05",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (repository / "native-driver").write_bytes(b"driver-binary")
    output = tmp_path / "output"
    raw_reports: list[Path] = []

    class InvalidReportPopen:
        pid = 100

        def __init__(self, command: list[str], **_: object) -> None:
            report_path = Path(command[command.index("--report") + 1])
            raw_reports.append(report_path)
            report_path.write_text('{"private":"raw"}', encoding="utf-8")

        def wait(self) -> int:
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", InvalidReportPopen)
    monkeypatch.setattr(runner.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(runner.os, "getpgrp", lambda: 999)
    monkeypatch.setattr(
        runner.os,
        "killpg",
        lambda process_group_id, signal_number: (_ for _ in ()).throw(
            ProcessLookupError
        ),
    )

    assert runner.main(
        ["--duration", "1s", "--config", str(config_path), "--output", str(output)]
    ) == 2
    assert raw_reports and not raw_reports[0].exists()
    assert list(output.iterdir()) == []


def test_soak_main_refuses_an_existing_output_directory(tmp_path: Path) -> None:
    runner = load_runner()
    output = tmp_path / "existing"
    output.mkdir()
    repository = tmp_path / "repository"
    config_path = repository / "benchmarks" / "config" / "e2e.yaml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        "\n".join(
            [
                "schema_version: 1",
                "native_driver: native-driver",
                "service_root: python-service",
                "fixture_manifest: fixture.json",
                "hard_gates:",
                "  rss_slope_max_mib_min: 1.0",
                "  soak_duration_min_seconds: 7200.0",
                "  soak_sample_interval_seconds: 30.0",
                "  soak_sample_tolerance_fraction: 0.1",
                "  soak_smoke_tolerance_min_seconds: 0.05",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    assert runner.main(
        ["--duration", "1s", "--config", str(config_path), "--output", str(output)]
    ) == 2
