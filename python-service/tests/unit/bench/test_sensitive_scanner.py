import json
from pathlib import Path

import pytest

from copilot_service.bench.artifacts import SensitiveArtifactError, scan_sensitive_artifacts


def _write_environment(path: Path, **extra: object) -> None:
    value = {
        "protocol_version": 1,
        "stage": "asr",
        "started_at_utc": "2026-07-17T00:00:00Z",
        "os": "macOS",
        "os_build": "23C71",
        "chip": "arm64",
        "model_revisions": {"asr": "full-revision"},
        "fixture_manifest_sha256": "1" * 64,
        "warmup_count": 2,
        "run_count": 10,
        **extra,
    }
    path.write_text(json.dumps(value), encoding="utf-8")


def test_scanner_accepts_content_free_environment(tmp_path: Path) -> None:
    environment = tmp_path / "environment.json"
    _write_environment(environment)
    scan_sensitive_artifacts([environment])


def test_scanner_rejects_nested_lowercase_content_canary(tmp_path: Path) -> None:
    environment = tmp_path / "environment.json"
    _write_environment(environment, model_revisions={"asr": "transcript canary"})
    with pytest.raises(SensitiveArtifactError, match="meeting-content canary"):
        scan_sensitive_artifacts([environment])


def test_scanner_rejects_unknown_nested_candidate_field(tmp_path: Path) -> None:
    metrics = tmp_path / "metrics.json"
    metrics.write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "stage": "asr",
                "timings": {"partial_ms": {"p50": 1.0, "p95": 2.0, "p99": 3.0}},
                "quality_metrics": {"score": 100.0},
                "resource_metrics": {"rss_mb": 1.0},
                "failing_sample_ids": [],
                "evaluated_sample_ids": ["sample-001"],
                "candidates": [
                    {
                        "name": "candidate",
                        "timings": {},
                        "quality_metrics": {},
                        "resource_metrics": {},
                        "failing_sample_ids": [],
                        "unknown": "safe-looking",
                    }
                ],
            }
        )
    )
    with pytest.raises(SensitiveArtifactError, match="unknown candidate fields"):
        scan_sensitive_artifacts([metrics])


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("api_key", "sk-example-secret-value", "sensitive key"),
        ("notes", "meeting transcript canary", "unknown fields"),
        ("os_build", "/Users/private/work", "absolute workstation path"),
        ("os_build", "/private/var/folders/private-run", "absolute workstation path"),
        ("os_build", "ghp_abcdefghijklmnopqrstuvwxyz1234567890", "secret value"),
        ("os_build", "private/meeting.wav", "content-bearing path"),
    ],
)
def test_scanner_rejects_secrets_content_fields_paths_and_unknowns(
    tmp_path: Path, field: str, value: str, match: str
) -> None:
    environment = tmp_path / "environment.json"
    _write_environment(environment, **{field: value})
    with pytest.raises(SensitiveArtifactError, match=match):
        scan_sensitive_artifacts([environment])


def test_scanner_rejects_unknown_deep_percentile_field(tmp_path: Path) -> None:
    metrics = tmp_path / "metrics.json"
    metrics.write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "stage": "asr",
                "timings": {
                    "partial_ms": {"p50": 1.0, "p95": 2.0, "p99": 3.0, "body": 4.0}
                },
                "quality_metrics": {"score": 100.0},
                "resource_metrics": {"rss_mb": 1.0},
                "failing_sample_ids": [],
                "evaluated_sample_ids": ["sample-001"],
                "candidates": [],
            }
        )
    )
    with pytest.raises(SensitiveArtifactError, match="unknown|schema"):
        scan_sensitive_artifacts([metrics])
