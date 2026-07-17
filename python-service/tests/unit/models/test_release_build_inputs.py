from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


def _run(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
    )


def test_build_service_rejects_staged_new_release_input(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    script = repository / "scripts/package/build-service.sh"
    script.parent.mkdir(parents=True)
    source_script = Path(__file__).parents[4] / "scripts/package/build-service.sh"
    shutil.copyfile(source_script, script)

    committed_inputs = (
        repository / "packaging/source.json",
        repository / "packaging/model.json",
        repository / "config/runtime.json",
        repository / "python-service/uv.lock",
    )
    for path in committed_inputs:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n", encoding="utf-8")

    assert _run("git", "init", "-q", cwd=repository).returncode == 0
    assert _run("git", "config", "user.email", "test@example.invalid", cwd=repository).returncode == 0
    assert _run("git", "config", "user.name", "Test", cwd=repository).returncode == 0
    assert _run("git", "add", ".", cwd=repository).returncode == 0
    assert _run("git", "commit", "-qm", "baseline", cwd=repository).returncode == 0

    staged_new = repository / "packaging/runtime.json"
    staged_new.write_text("{}\n", encoding="utf-8")
    assert _run("git", "add", str(staged_new), cwd=repository).returncode == 0

    result = _run(
        "bash",
        str(script),
        "--runtime-manifest",
        str(staged_new),
        "--source-manifest",
        str(committed_inputs[0]),
        "--model-manifest",
        str(committed_inputs[1]),
        "--runtime-profile",
        str(committed_inputs[2]),
        "--dist",
        str(repository / "dist"),
        cwd=repository,
    )

    assert result.returncode == 2
    assert result.stderr == "error: release input is dirty\n"
