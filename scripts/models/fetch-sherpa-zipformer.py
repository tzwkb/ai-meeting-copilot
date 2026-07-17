#!/usr/bin/env python3
from __future__ import annotations

import argparse
import shutil
import tempfile
import tomllib
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from _artifact import download_verified, load_lock, sha256_file, write_artifact


def fetch(lock_path: Path, output: Path) -> None:
    sources = load_lock(lock_path)["sources"]
    runtime_source = sources["sherpa_onnx"]
    model = sources["sherpa_zipformer_bilingual"]
    project_root = Path(__file__).resolve().parents[2]
    temporary = Path(tempfile.mkdtemp(prefix="meeting-copilot-sherpa-fetch-"))
    try:
        wheels = _materialize_runtime_wheels(
            project_root / "python-service/uv.lock",
            temporary,
            expected_version=runtime_source["version"],
        )
        runtime_files = _extract_wheels(wheels, temporary / "runtime")
        write_artifact(
            output / "runtime",
            role="runtime_code",
            artifact_id="sherpa-onnx-runtime",
            source_revision=runtime_source["revision"],
            recipe={
                "runtime_version": runtime_source["version"],
                "python": "cp312",
                "platform": "macosx-arm64",
            },
            files=runtime_files,
            license_value=runtime_source["license"],
            project_root=project_root,
            wheel_sha256=sorted(sha256_file(path) for path in wheels),
        )
        for variant in ("fp32", "int8"):
            variant_files = {}
            for component in ("encoder", "decoder", "joiner"):
                locked = model["files"][f"{component}_{variant}"]
                downloaded = temporary / variant / locked["path"]
                download_verified(locked, model["repository"], model["revision"], downloaded)
                variant_files[f"sherpa-{variant}/{component}.onnx"] = downloaded
            tokens = model["files"]["tokens"]
            token_path = temporary / variant / tokens["path"]
            download_verified(tokens, model["repository"], model["revision"], token_path)
            variant_files[f"sherpa-{variant}/tokens.txt"] = token_path
            write_artifact(
                output / f"models/{variant}",
                role="model_data",
                artifact_id=f"sherpa-zipformer-{variant}",
                source_revision=model["revision"],
                recipe={"variant": variant, "source_revision": model["revision"]},
                files=variant_files,
                license_value=model["license"],
                project_root=project_root,
            )
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def _materialize_runtime_wheels(
    lock_path: Path, root: Path, *, expected_version: str
) -> list[Path]:
    lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    packages = {item["name"]: item for item in lock["package"]}
    required = ("sherpa-onnx", "sherpa-onnx-core")
    if any(packages.get(name, {}).get("version") != expected_version for name in required):
        raise ValueError("uv.lock sherpa runtime versions do not match the source lock")
    pending = list(required)
    selected: set[str] = set()
    while pending:
        name = pending.pop()
        if name in selected:
            continue
        package = packages.get(name)
        if package is None:
            raise ValueError("sherpa runtime dependency is absent from uv.lock")
        selected.add(name)
        pending.extend(
            dependency["name"]
            for dependency in package.get("dependencies", [])
            if dependency["name"] in packages
        )
    wheel_root = root / "wheels"
    wheel_root.mkdir()
    materialized = []
    for name in sorted(selected):
        wheel = _select_arm64_wheel(packages[name].get("wheels", []))
        destination = wheel_root / Path(wheel["url"]).name
        _download_wheel(wheel, destination)
        materialized.append(destination)
    return materialized


def _select_arm64_wheel(wheels: list[dict[str, Any]]) -> dict[str, Any]:
    compatible = [
        wheel
        for wheel in wheels
        if wheel["url"].endswith("-py3-none-any.whl")
        or (
            ("cp312" in wheel["url"] or "py3" in wheel["url"])
            and ("macosx" in wheel["url"])
            and ("arm64" in wheel["url"] or "universal2" in wheel["url"])
        )
    ]
    exact = [wheel for wheel in compatible if "arm64" in wheel["url"]]
    if len(exact) == 1:
        return exact[0]
    if len(compatible) != 1:
        raise ValueError("uv.lock does not contain one compatible arm64 wheel")
    return compatible[0]


def _download_wheel(wheel: dict[str, Any], output: Path) -> None:
    expected = wheel["hash"].removeprefix("sha256:")
    with urllib.request.urlopen(wheel["url"], timeout=60) as source, output.open("xb") as target:
        if not source.geturl().startswith("https://"):
            raise ValueError("wheel download redirected away from HTTPS")
        shutil.copyfileobj(source, target, length=1024 * 1024)
    if output.stat().st_size != wheel["size"] or sha256_file(output) != expected:
        raise ValueError("runtime wheel does not match uv.lock")


def _extract_wheels(wheels: list[Path], root: Path) -> dict[str, Path]:
    root.mkdir()
    files: dict[str, Path] = {}
    for wheel in wheels:
        with zipfile.ZipFile(wheel) as source:
            for info in source.infolist():
                if info.is_dir():
                    continue
                relative = PurePosixPath(info.filename)
                if info.filename.startswith("/") or any(part in {"", ".", ".."} for part in relative.parts):
                    raise ValueError("wheel member path is unsafe")
                target = root / relative.as_posix()
                if target.exists():
                    raise ValueError("runtime wheels contain duplicate files")
                target.parent.mkdir(parents=True, exist_ok=True)
                with source.open(info) as input_file, target.open("xb") as output_file:
                    shutil.copyfileobj(input_file, output_file)
                files[relative.as_posix()] = target
    return files


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lock", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        fetch(args.lock.resolve(strict=True), args.output)
    except (OSError, ValueError, zipfile.BadZipFile) as error:
        parser.exit(2, f"sherpa artifact preparation failed: {type(error).__name__}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
