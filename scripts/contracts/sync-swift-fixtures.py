#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
SOURCE_ROOT = REPOSITORY_ROOT / "contracts/fixtures/control-v1"
MIRROR_ROOT = (
    REPOSITORY_ROOT
    / "native/Packages/MeetingCopilotKit/Tests/CopilotIPCTests/Resources/control-v1"
)
MANIFEST_NAME = "manifest.sha256"


def fixture_files() -> list[Path]:
    return sorted(SOURCE_ROOT.glob("*.json"))


def manifest_bytes(files: list[Path]) -> bytes:
    lines = [f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}" for path in files]
    return ("\n".join(lines) + "\n").encode()


def validate_known_files(files: list[Path]) -> list[str]:
    expected_names = {path.name for path in files} | {MANIFEST_NAME}
    if not MIRROR_ROOT.exists():
        return [f"missing mirror directory: {MIRROR_ROOT}"]
    actual_names = {path.name for path in MIRROR_ROOT.iterdir() if path.is_file()}
    errors = [f"unlisted mirror fixture: {name}" for name in sorted(actual_names - expected_names)]
    errors.extend(f"missing mirror fixture: {name}" for name in sorted(expected_names - actual_names))
    return errors


def check(files: list[Path]) -> list[str]:
    errors = validate_known_files(files)
    for source in files:
        target = MIRROR_ROOT / source.name
        if target.exists() and target.read_bytes() != source.read_bytes():
            errors.append(f"stale mirror fixture: {source.name}")
    manifest = MIRROR_ROOT / MANIFEST_NAME
    if manifest.exists() and manifest.read_bytes() != manifest_bytes(files):
        errors.append(f"stale mirror manifest: {MANIFEST_NAME}")
    return errors


def sync(files: list[Path]) -> list[str]:
    MIRROR_ROOT.mkdir(parents=True, exist_ok=True)
    actual_names = {path.name for path in MIRROR_ROOT.iterdir() if path.is_file()}
    expected_names = {path.name for path in files} | {MANIFEST_NAME}
    unexpected = sorted(actual_names - expected_names)
    if unexpected:
        return [f"unlisted mirror fixture: {name}" for name in unexpected]
    for source in files:
        shutil.copyfile(source, MIRROR_ROOT / source.name)
    (MIRROR_ROOT / MANIFEST_NAME).write_bytes(manifest_bytes(files))
    return check(files)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    files = fixture_files()
    if not files:
        print(f"no canonical fixtures found in {SOURCE_ROOT}", file=sys.stderr)
        return 1
    errors = check(files) if args.check else sync(files)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    action = "validated" if args.check else "synchronized"
    print(f"{action} {len(files)} Swift control fixtures")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
