from __future__ import annotations

from pathlib import Path
import subprocess


def _repository_root() -> Path:
    return next(
        parent
        for parent in Path(__file__).resolve().parents
        if (parent / "Makefile").is_file() and (parent / "native").is_dir()
    )


REPOSITORY_ROOT = _repository_root()


def test_python_service_is_the_only_python_project_root() -> None:
    service = REPOSITORY_ROOT / "python-service"

    assert (service / "pyproject.toml").is_file()
    assert (service / "uv.lock").is_file()
    assert (service / "src" / "copilot_service" / "__main__.py").is_file()
    assert (service / "tests").is_dir()
    assert not (REPOSITORY_ROOT / "pyproject.toml").exists()
    assert not (REPOSITORY_ROOT / "uv.lock").exists()
    assert not (REPOSITORY_ROOT / "src").exists()
    assert not (REPOSITORY_ROOT / "tests").exists()


def test_models_package_and_tests_are_present_not_ignored_and_tracked() -> None:
    paths = (
        "python-service/src/copilot_service/models/manifest.py",
        "python-service/tests/unit/models/test_manifest.py",
    )

    for relative in paths:
        assert (REPOSITORY_ROOT / relative).is_file()
        ignored = subprocess.run(
            ["git", "check-ignore", "--quiet", relative],
            cwd=REPOSITORY_ROOT,
            check=False,
        )
        assert ignored.returncode == 1
        tracked = subprocess.run(
            ["git", "ls-files", "--error-unmatch", relative],
            cwd=REPOSITORY_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert tracked.returncode == 0, tracked.stderr


def test_parallel_python_cli_is_absent() -> None:
    package = REPOSITORY_ROOT / "python-service" / "src" / "copilot_service"

    assert not (package / "cli").exists()
    assert not (package / "audio" / "capture.py").exists()


def test_repository_layout_validator_accepts_the_worktree() -> None:
    result = subprocess.run(
        ["python3", "scripts/validation/check-repository-layout.py"],
        cwd=REPOSITORY_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
