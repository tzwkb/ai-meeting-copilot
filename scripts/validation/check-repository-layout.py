#!/usr/bin/env python3
from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tomllib


ROOT = Path(__file__).resolve().parents[2]


def _ignored(relative: str) -> bool:
    result = subprocess.run(
        ["git", "check-ignore", "--quiet", relative],
        cwd=ROOT,
        check=False,
    )
    return result.returncode == 0


def _tracked(relative: str) -> bool:
    result = subprocess.run(
        ["git", "ls-files", "--error-unmatch", relative],
        cwd=ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return result.returncode == 0


def main() -> int:
    errors: list[str] = []
    required = (
        "python-service/pyproject.toml",
        "python-service/uv.lock",
        "python-service/src/copilot_service/__main__.py",
        "python-service/src/copilot_service/models/manifest.py",
        "python-service/tests/e2e/native_driver_fixture.py",
        "python-service/tests/unit/models/test_manifest.py",
    )
    forbidden = (
        "pyproject.toml",
        "uv.lock",
        "src",
        "tests",
        "python-service/src/copilot_service/cli",
        "python-service/src/copilot_service/audio/capture.py",
    )

    for relative in required:
        if not (ROOT / relative).exists():
            errors.append(f"missing: {relative}")
    for relative in forbidden:
        if (ROOT / relative).exists():
            errors.append(f"unexpected: {relative}")

    for relative in (
        "python-service/src/copilot_service/models/manifest.py",
        "python-service/tests/unit/models/test_manifest.py",
    ):
        if _ignored(relative):
            errors.append(f"ignored: {relative}")
        if not _tracked(relative):
            errors.append(f"untracked: {relative}")

    pyproject_path = ROOT / "python-service" / "pyproject.toml"
    if pyproject_path.is_file():
        project = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))["project"]
        if project.get("name") != "ai-meeting-copilot-service":
            errors.append("python package name must be ai-meeting-copilot-service")
        if project.get("version") != "0.1.0":
            errors.append("python package version must be 0.1.0")
        if project.get("requires-python") != ">=3.12,<3.13":
            errors.append("python runtime must remain on the locked Python 3.12 contract")

    consumers = {
        "Makefile": "python-service",
        "packaging/MeetingCopilot.spec": "python-service",
        "scripts/package/build-service.sh": "python-service",
        "scripts/dev/stage-local-debug-runtime.py": "python-service",
        "native/Packages/MeetingCopilotKit/Sources/CopilotSupervisor/ServiceLaunchSpec.swift": (
            "python-service"
        ),
    }
    for relative, expected in consumers.items():
        path = ROOT / relative
        if not path.is_file() or expected not in path.read_text(encoding="utf-8"):
            errors.append(f"layout consumer does not reference python-service: {relative}")

    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print("repository layout: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
