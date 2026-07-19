#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import uuid


APP_NAME = "MeetingCopilot-Debug.app"
MARKER_KEY = "AIMeetingCopilotDebugRepositoryRootV1"


class PackageError(Exception):
    pass


class ContentFreeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        del message
        raise PackageError


def validate_regular_directory(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        raise PackageError


def validate_regular_file(path: Path) -> None:
    if path.is_symlink() or not path.is_file():
        raise PackageError


def validate_executable(path: Path) -> None:
    if not path.is_file():
        raise PackageError
    if not os.access(path, os.X_OK):
        raise PackageError


def ensure_only_expected_app(delivery_directory: Path, expected_name: str) -> None:
    for app in delivery_directory.glob("*.app"):
        if app.name != expected_name:
            raise PackageError


def run(command: list[str], *, require_zero_findings: bool = False) -> None:
    result = subprocess.run(
        command,
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        if require_zero_findings:
            raise PackageError
        raise PackageError


def update_plist(path: Path, repository_root: Path) -> None:
    validate_regular_file(path)
    with path.open("rb") as source:
        info = plistlib.load(source)
    if not isinstance(info, dict) or MARKER_KEY in info:
        raise PackageError
    info[MARKER_KEY] = str(repository_root)
    with path.open("wb") as destination:
        plistlib.dump(info, destination)


def backup_existing_destination(destination: Path, backup_root: Path) -> Path | None:
    if not destination.exists():
        return None
    validate_regular_directory(destination)
    backup_root.mkdir(parents=True, exist_ok=True)
    validate_regular_directory(backup_root)
    backup = backup_root / f"MeetingCopilot-Debug-{uuid.uuid4().hex}.app"
    shutil.move(str(destination), str(backup))
    return backup


def package_local_debug_app(
    source_app: Path,
    repository_root: Path,
    delivery_directory: Path,
    backup_root: Path,
) -> tuple[Path, Path | None]:
    validate_regular_directory(source_app)
    validate_regular_directory(repository_root)
    validate_executable(repository_root / "python-service/.venv/bin/python")
    validate_regular_file(repository_root / "config/debug-runtime-profile.json")
    validate_regular_directory(delivery_directory)
    ensure_only_expected_app(delivery_directory, APP_NAME)
    destination = delivery_directory / APP_NAME

    with tempfile.TemporaryDirectory(
        prefix=".meeting-copilot-local-", dir=delivery_directory
    ) as stage:
        staged_app = Path(stage) / APP_NAME
        run(["/usr/bin/ditto", str(source_app), str(staged_app)])
        update_plist(staged_app / "Contents/Info.plist", repository_root.resolve())
        run(["/usr/bin/codesign", "--force", "--deep", "--sign", "-", str(staged_app)])
        run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(staged_app)])
        run(
            [
                str(repository_root / "python-service/.venv/bin/python"),
                "-I",
                "-B",
                str(repository_root / "scripts/validation/scan-sensitive-artifacts.py"),
                str(staged_app),
            ],
            require_zero_findings=True,
        )
        backup = backup_existing_destination(destination, backup_root)
        shutil.move(str(staged_app), str(destination))

    return destination, backup


def parser() -> argparse.ArgumentParser:
    result = ContentFreeArgumentParser(add_help=True)
    result.add_argument("--source-app", required=True, type=Path)
    result.add_argument("--repository-root", required=True, type=Path)
    result.add_argument("--delivery-directory", required=True, type=Path)
    result.add_argument("--backup-root", type=Path)
    return result


def main(argv: list[str] | None = None) -> int:
    try:
        args = parser().parse_args(argv)
        backup_root = args.backup_root or args.delivery_directory / ".debug-app-backups"
        destination, backup = package_local_debug_app(
            args.source_app,
            args.repository_root,
            args.delivery_directory,
            backup_root,
        )
    except (OSError, plistlib.InvalidFileException, PackageError):
        print("local_debug_package_failed", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {"destination": str(destination), "backup": str(backup) if backup else None},
            ensure_ascii=True,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
