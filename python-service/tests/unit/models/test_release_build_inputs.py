from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest


def _run(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
    )


def _build_repository(tmp_path: Path, *, calibration_status: str) -> tuple[Path, dict[str, Path]]:
    repository = tmp_path / "repository"
    script = repository / "scripts/package/build-service.sh"
    script.parent.mkdir(parents=True)
    source_script = Path(__file__).parents[4] / "scripts/package/build-service.sh"
    shutil.copyfile(source_script, script)
    paths = {
        "script": script,
        "source": repository / "packaging/source.json",
        "runtime": repository / "packaging/runtime.json",
        "model": repository / "packaging/model.json",
        "profile": repository / "config/runtime.json",
        "lock": repository / "python-service/uv.lock",
        "calibration": repository / "packaging/adaptive-quality-calibration.json",
    }
    for name, path in paths.items():
        if name in {"script", "calibration"}:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n", encoding="utf-8")
    paths["profile"].write_text(
        json.dumps(
            {
                "embedding": {
                    "model_id": "model",
                    "revision": "revision",
                }
            }
        ),
        encoding="utf-8",
    )
    paths["calibration"].write_text(
        json.dumps(
            {
                "schema_version": 1,
                "validation_status": calibration_status,
                "comparator_version": "normalized_answer_cosine_v1:model@revision",
                "material_change_threshold": 0.91,
            }
        ),
        encoding="utf-8",
    )
    assert _run("git", "init", "-q", cwd=repository).returncode == 0
    assert _run("git", "config", "user.email", "test@example.invalid", cwd=repository).returncode == 0
    assert _run("git", "config", "user.name", "Test", cwd=repository).returncode == 0
    assert _run("git", "add", ".", cwd=repository).returncode == 0
    assert _run("git", "commit", "-qm", "baseline", cwd=repository).returncode == 0
    return repository, paths


def test_build_service_rejects_staged_new_release_input(tmp_path: Path) -> None:
    repository, paths = _build_repository(tmp_path, calibration_status="final_validated")
    paths["runtime"].write_text('{"staged":true}\n', encoding="utf-8")
    assert _run("git", "add", str(paths["runtime"]), cwd=repository).returncode == 0

    result = _run(
        "bash",
        str(paths["script"]),
        "--runtime-manifest",
        str(paths["runtime"]),
        "--source-manifest",
        str(paths["source"]),
        "--model-manifest",
        str(paths["model"]),
        "--runtime-profile",
        str(paths["profile"]),
        "--dist",
        str(repository / "dist"),
        cwd=repository,
    )

    assert result.returncode == 2
    assert result.stderr == "error: release input is dirty\n"


def test_build_service_rejects_provisional_quality_calibration(tmp_path: Path) -> None:
    repository, paths = _build_repository(
        tmp_path,
        calibration_status="provisional_unvalidated",
    )

    result = _run(
        "bash",
        str(paths["script"]),
        "--runtime-manifest",
        str(paths["runtime"]),
        "--source-manifest",
        str(paths["source"]),
        "--model-manifest",
        str(paths["model"]),
        "--runtime-profile",
        str(paths["profile"]),
        "--quality-calibration",
        str(paths["calibration"]),
        "--dist",
        str(repository / "dist"),
        cwd=repository,
    )

    assert result.returncode == 2
    assert result.stderr == "error: quality calibration is not final\n"


def test_build_service_rejects_unbound_comparator_identity(tmp_path: Path) -> None:
    repository, paths = _build_repository(tmp_path, calibration_status="final_validated")
    calibration = json.loads(paths["calibration"].read_text(encoding="utf-8"))
    calibration["comparator_version"] = "mutable-model"
    paths["calibration"].write_text(json.dumps(calibration), encoding="utf-8")
    assert _run("git", "add", str(paths["calibration"]), cwd=repository).returncode == 0
    assert _run("git", "commit", "-qm", "invalid calibration", cwd=repository).returncode == 0

    result = _run(
        "bash",
        str(paths["script"]),
        "--runtime-manifest",
        str(paths["runtime"]),
        "--source-manifest",
        str(paths["source"]),
        "--model-manifest",
        str(paths["model"]),
        "--runtime-profile",
        str(paths["profile"]),
        "--quality-calibration",
        str(paths["calibration"]),
        cwd=repository,
    )

    assert result.returncode == 2
    assert result.stderr == "error: quality calibration is invalid\n"


@pytest.mark.parametrize(
    ("model_id", "revision"),
    (
        ("other/model", "revision"),
        ("model", "other-revision"),
    ),
)
def test_build_service_rejects_well_formed_calibration_for_wrong_embedding(
    tmp_path: Path,
    model_id: str,
    revision: str,
) -> None:
    repository, paths = _build_repository(tmp_path, calibration_status="final_validated")
    profile = json.loads(paths["profile"].read_text(encoding="utf-8"))
    profile["embedding"] = {
        "model_id": model_id,
        "revision": revision,
    }
    paths["profile"].write_text(json.dumps(profile), encoding="utf-8")
    assert _run("git", "add", str(paths["profile"]), cwd=repository).returncode == 0
    assert _run("git", "commit", "-qm", "mismatched profile", cwd=repository).returncode == 0

    result = _run(
        "bash",
        str(paths["script"]),
        "--runtime-manifest",
        str(paths["runtime"]),
        "--source-manifest",
        str(paths["source"]),
        "--model-manifest",
        str(paths["model"]),
        "--runtime-profile",
        str(paths["profile"]),
        "--quality-calibration",
        str(paths["calibration"]),
        cwd=repository,
    )

    assert result.returncode == 2
    assert result.stderr == "error: quality calibration does not match runtime profile\n"


def test_pyinstaller_spec_bundles_the_bound_quality_calibration() -> None:
    spec = (Path(__file__).parents[4] / "packaging/MeetingCopilot.spec").read_text(
        encoding="utf-8"
    )

    assert 'quality_calibration = Path(os.environ["AMC_QUALITY_CALIBRATION"])' in spec
    assert '(str(quality_calibration), ".")' in spec
