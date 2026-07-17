#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from _artifact import load_lock, verify_license, write_artifact


def export(lock_path: Path, output: Path) -> None:
    lock = load_lock(lock_path)["sources"]
    whisper = lock["whisper_cpp"]
    model = lock["whisper_large_v3_turbo_q5_0"]
    ane = lock["ml_ane_transformers"]
    project_root = Path(__file__).resolve().parents[2]
    temporary = Path(tempfile.mkdtemp(prefix="meeting-copilot-coreml-export-"))
    try:
        verify_license(ane["license"])
        whisper_root = temporary / "whisper.cpp"
        ane_root = temporary / "ml-ane-transformers"
        _checkout(whisper["repository"], whisper["revision"], whisper_root)
        _checkout(ane["repository"], ane["revision"], ane_root)
        environment = os.environ.copy()
        environment["PYTHONPATH"] = os.pathsep.join(
            item for item in (str(ane_root), environment.get("PYTHONPATH", "")) if item
        )
        subprocess.run(
            [
                str(whisper_root / "models/generate-coreml-model.sh"),
                "large-v3-turbo",
            ],
            cwd=whisper_root,
            env=environment,
            check=True,
        )
        generated = sorted(whisper_root.rglob("*.mlmodelc"))
        if len(generated) != 1 or not generated[0].is_dir():
            raise ValueError("whisper Core ML export did not produce one compiled encoder")
        files = {
            f"whisper-coreml/encoder.mlmodelc/{path.relative_to(generated[0]).as_posix()}": path
            for path in sorted(generated[0].rglob("*"))
            if path.is_file()
        }
        write_artifact(
            output / "encoder",
            role="model_data",
            artifact_id="whisper-coreml-encoder",
            source_revision=model["revision"],
            recipe={
                "whisper_cpp_revision": whisper["revision"],
                "ml_ane_transformers_revision": ane["revision"],
                "coremltools_major_range": ">=8,<10",
                "model": "large-v3-turbo",
            },
            files=files,
            license_value=model["license"],
            project_root=project_root,
        )
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def _checkout(repository: str, revision: str, output: Path) -> None:
    subprocess.run(
        ["git", "clone", "--filter=blob:none", "--no-checkout", repository, str(output)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        ["git", "-C", str(output), "checkout", "--detach", revision],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    completed = subprocess.run(
        ["git", "-C", str(output), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    if completed.stdout.strip() != revision:
        raise ValueError("checked-out conversion source revision does not match lock")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lock", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        export(args.lock.resolve(strict=True), args.output)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(2, f"Core ML export failed: {type(error).__name__}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
