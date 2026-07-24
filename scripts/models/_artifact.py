#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
import zipfile
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any, Literal


_NATIVE_SUFFIX = re.compile(r"(?:\.dylib|\.so(?:\.\d+)*|\.pyd|\.dll|\.exe)$", re.I)
_MODEL_SUFFIX = re.compile(
    r"(?:\.onnx|\.bin|\.pt|\.pth|\.safetensors|\.mlmodel|\.mlpackage|\.mlmodelc)(?:/|$)",
    re.I,
)
_NATIVE_MAGICS = {
    b"\x7fELF",
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
    b"MZ\x90\x00",
}


def load_lock(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or set(value) != {"schema_version", "sources"}:
        raise ValueError("model source lock has unknown or missing fields")
    if value["schema_version"] != 1 or not isinstance(value["sources"], dict):
        raise ValueError("unsupported model source lock")
    return value


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def download_verified(source: Mapping[str, Any], repository: str, revision: str, output: Path) -> None:
    relative = source["path"]
    if not isinstance(relative, str) or not relative or relative.startswith("/"):
        raise ValueError("locked download path is invalid")
    url = f"{repository}/resolve/{revision}/{relative}"
    request = urllib.request.Request(url, headers={"User-Agent": "meeting-copilot-model-builder/1"})
    output.parent.mkdir(parents=True, exist_ok=True)
    expected_size = source["size"]
    sha256 = hashlib.sha256()
    git_sha1 = hashlib.sha1()
    git_sha1.update(f"blob {expected_size}\0".encode())
    with urllib.request.urlopen(request, timeout=60) as response, output.open("xb") as target:
        if not response.geturl().startswith("https://"):
            raise ValueError("model download redirected away from HTTPS")
        size = 0
        while block := response.read(1024 * 1024):
            size += len(block)
            if size > expected_size:
                raise ValueError("model download exceeds locked size")
            sha256.update(block)
            git_sha1.update(block)
            target.write(block)
    if size != expected_size:
        raise ValueError("model download size does not match lock")
    if "sha256" in source and sha256.hexdigest() != source["sha256"]:
        raise ValueError("model download SHA-256 does not match lock")
    if "git_blob_sha1" in source and git_sha1.hexdigest() != source["git_blob_sha1"]:
        raise ValueError("model download Git blob identity does not match lock")


def verify_license(value: Mapping[str, Any]) -> None:
    if set(value) != {"id", "text_sha256", "url"} or not str(value["url"]).startswith(
        "https://"
    ):
        raise ValueError("locked license identity is invalid")
    request = urllib.request.Request(
        str(value["url"]), headers={"User-Agent": "meeting-copilot-model-builder/1"}
    )
    digest = hashlib.sha256()
    size = 0
    with urllib.request.urlopen(request, timeout=30) as response:
        if not response.geturl().startswith("https://"):
            raise ValueError("license download redirected away from HTTPS")
        while block := response.read(64 * 1024):
            size += len(block)
            if size > 1024 * 1024:
                raise ValueError("license text exceeds fixed size limit")
            digest.update(block)
    if digest.hexdigest() != value["text_sha256"]:
        raise ValueError("license text SHA-256 does not match lock")


def deterministic_zip(root: Path, output: Path) -> list[dict[str, Any]]:
    files = sorted(path for path in root.rglob("*") if path.is_file())
    members: list[dict[str, Any]] = []
    with zipfile.ZipFile(output, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in files:
            relative = path.relative_to(root).as_posix()
            _safe_member(relative)
            os.chmod(path, 0o644)
            os.utime(path, (315_532_800, 315_532_800))
            archive.write(path, relative)
            members.append(
                {
                    "path": relative,
                    "size": path.stat().st_size,
                    "sha256": sha256_file(path),
                }
            )
    return members


def write_artifact(
    output: Path,
    *,
    role: str,
    artifact_id: str,
    source_revision: str,
    recipe: Mapping[str, Any],
    files: Mapping[str, Path],
    license_value: Mapping[str, Any],
    project_root: Path,
    wheel_sha256: list[str] | None = None,
) -> Path:
    if output.exists():
        raise FileExistsError("artifact output already exists")
    verify_license(license_value)
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.", dir=output.parent))
    try:
        extracted = staging / "extracted"
        for relative, source in files.items():
            _safe_member(relative)
            with source.open("rb") as input_file:
                magic = input_file.read(4)
            native = _NATIVE_SUFFIX.search(relative) is not None or magic in _NATIVE_MAGICS
            model = _MODEL_SUFFIX.search(relative) is not None
            if role == "model_data" and native:
                raise ValueError("model_data artifact cannot contain native code")
            if role == "runtime_code" and model:
                raise ValueError("runtime_code artifact cannot contain model data")
            target = extracted / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        archive = staging / "distribution.zip"
        members = deterministic_zip(extracted, archive)
        audit = _audit_macho(extracted, project_root) if role == "runtime_code" else []
        artifact: dict[str, Any] = {
            "provenance_type": role,
            "logical_artifact_id": artifact_id,
            "source_revision": source_revision,
            "export_recipe_sha256": hashlib.sha256(
                json.dumps(recipe, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
            ).hexdigest(),
            "distribution_zip": {
                "size": archive.stat().st_size,
                "sha256": sha256_file(archive),
            },
            "files": members,
            "license": dict(license_value),
        }
        if wheel_sha256 is not None:
            artifact["wheel_sha256"] = wheel_sha256
        (staging / "artifact-manifest.json").write_text(
            json.dumps(
                {"schema_version": 1, "artifact": artifact, "macho_audit": audit},
                sort_keys=True,
                indent=2,
                allow_nan=False,
            )
            + "\n",
            encoding="utf-8",
        )
        os.rename(staging, output)
        return output
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _safe_member(value: str) -> None:
    path = PurePosixPath(value)
    if not value or value.startswith("/") or "\\" in value or any(
        item in {"", ".", ".."} for item in path.parts
    ):
        raise ValueError("artifact member path is unsafe")


def _audit_macho(root: Path, project_root: Path) -> list[dict[str, Any]]:
    completed = subprocess.run(
        [
            str(project_root / "scripts/validation/audit-macho.sh"),
            str(root),
            "--require-arch",
            "arm64",
            "--max-minos",
            "14.2",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise ValueError("Mach-O audit failed")
    pattern = re.compile(r"^audited (.+) \(arch=arm64 minos=([0-9.]+)\)$")
    rows = []
    for line in completed.stdout.splitlines():
        match = pattern.fullmatch(line)
        if match is None:
            continue
        path = Path(match.group(1)).resolve(strict=True)
        rows.append(
            {
                "path": path.relative_to(root.resolve(strict=True)).as_posix(),
                "architectures": ["arm64"],
                "minos": match.group(2),
            }
        )
    return sorted(rows, key=lambda row: row["path"])


def _cmake_cache(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith(("#", "//")) or ":" not in line or "=" not in line:
            continue
        key_and_type, value = line.split("=", 1)
        key, _cache_type = key_and_type.split(":", 1)
        if key in values:
            raise ValueError("CMake cache contains a duplicate key")
        values[key] = value
    return values


def whisper_runtime_recipe(
    cache_path: Path,
    *,
    variant: Literal["metal", "coreml"],
    source_revision: str,
) -> dict[str, Any]:
    if variant not in {"metal", "coreml"}:
        raise ValueError("unsupported whisper runtime variant")
    values = _cmake_cache(cache_path)
    expected = {
        "CMAKE_GENERATOR": "Ninja",
        "CMAKE_BUILD_TYPE": "Release",
        "CMAKE_OSX_ARCHITECTURES": "arm64",
        "CMAKE_OSX_DEPLOYMENT_TARGET": "14.2",
        "BUILD_SHARED_LIBS": "ON",
        "GGML_METAL": "ON",
        "WHISPER_COREML": "ON" if variant == "coreml" else "OFF",
        "WHISPER_COREML_ALLOW_FALLBACK": "OFF",
        "WHISPER_BUILD_EXAMPLES": "OFF",
        "WHISPER_BUILD_TESTS": "OFF",
    }
    if any(values.get(key) != expected_value for key, expected_value in expected.items()):
        raise ValueError(f"CMake cache does not describe a strict {variant} runtime")
    return {
        "cmake_generator": values["CMAKE_GENERATOR"],
        "CMAKE_BUILD_TYPE": values["CMAKE_BUILD_TYPE"],
        "CMAKE_OSX_ARCHITECTURES": values["CMAKE_OSX_ARCHITECTURES"],
        "CMAKE_OSX_DEPLOYMENT_TARGET": values["CMAKE_OSX_DEPLOYMENT_TARGET"],
        "BUILD_SHARED_LIBS": values["BUILD_SHARED_LIBS"] == "ON",
        "GGML_METAL": values["GGML_METAL"] == "ON",
        "WHISPER_COREML": values["WHISPER_COREML"] == "ON",
        "WHISPER_COREML_ALLOW_FALLBACK": (
            values["WHISPER_COREML_ALLOW_FALLBACK"] == "ON"
        ),
        "WHISPER_BUILD_EXAMPLES": values["WHISPER_BUILD_EXAMPLES"] == "ON",
        "WHISPER_BUILD_TESTS": values["WHISPER_BUILD_TESTS"] == "ON",
        "bridge_sampling_strategy": "beam_search",
        "bridge_beam_size": 5,
        "bridge_no_context": True,
        "bridge_single_segment": True,
        "bridge_initial_prompt_schema": "knowledge-terminology-v1",
        "source_revision": source_revision,
    }


def _whisper_runtime_files(runtime_root: Path) -> dict[str, Path]:
    files = {
        f"whisper-runtime/{path.name}": path
        for path in sorted(runtime_root.rglob("*.dylib"))
    }
    if not any(path.endswith("libamc_whisper_bridge.dylib") for path in files):
        raise ValueError("whisper bridge dylib is missing")
    return files


def package_whisper_runtime(
    lock_path: Path,
    *,
    runtime_root: Path,
    cmake_cache: Path,
    variant: Literal["metal", "coreml"],
    output: Path,
    project_root: Path,
) -> None:
    source = load_lock(lock_path)["sources"]["whisper_cpp"]
    recipe = whisper_runtime_recipe(
        cmake_cache,
        variant=variant,
        source_revision=source["revision"],
    )
    write_artifact(
        output,
        role="runtime_code",
        artifact_id=(
            "whisper-cpp-runtime"
            if variant == "metal"
            else "whisper-cpp-runtime-coreml"
        ),
        source_revision=source["revision"],
        recipe=recipe,
        files=_whisper_runtime_files(runtime_root),
        license_value=source["license"],
        project_root=project_root,
    )


def package_whisper(
    lock_path: Path,
    metal_runtime_root: Path,
    metal_cmake_cache: Path,
    coreml_runtime_root: Path,
    coreml_cmake_cache: Path,
    output: Path,
    project_root: Path,
) -> None:
    lock = load_lock(lock_path)["sources"]
    source = lock["whisper_cpp"]
    if metal_runtime_root.resolve(strict=True) == coreml_runtime_root.resolve(strict=True):
        raise ValueError("whisper runtime roots must be distinct")
    metal_recipe = whisper_runtime_recipe(
        metal_cmake_cache,
        variant="metal",
        source_revision=source["revision"],
    )
    coreml_recipe = whisper_runtime_recipe(
        coreml_cmake_cache,
        variant="coreml",
        source_revision=source["revision"],
    )
    metal_runtime_files = _whisper_runtime_files(metal_runtime_root)
    coreml_runtime_files = _whisper_runtime_files(coreml_runtime_root)
    write_artifact(
        output / "runtime/libwhisper",
        role="runtime_code",
        artifact_id="whisper-cpp-runtime",
        source_revision=source["revision"],
        recipe=metal_recipe,
        files=metal_runtime_files,
        license_value=source["license"],
        project_root=project_root,
    )
    write_artifact(
        output / "runtime/libwhisper-coreml",
        role="runtime_code",
        artifact_id="whisper-cpp-runtime-coreml",
        source_revision=source["revision"],
        recipe=coreml_recipe,
        files=coreml_runtime_files,
        license_value=source["license"],
        project_root=project_root,
    )
    package_whisper_model(
        lock_path,
        model_key="whisper_large_v3_turbo_q5_0",
        output=output,
        project_root=project_root,
    )
    package_whisper_model(
        lock_path,
        model_key="whisper_large_v3_turbo",
        output=output,
        project_root=project_root,
    )


_WHISPER_MODEL_PACKAGES = {
    "whisper_large_v3_turbo_q5_0": {
        "directory": "q5_0",
        "artifact_id": "whisper-large-v3-turbo-q5-0",
        "quantization": "Q5_0",
        "runtime_path": "whisper-model/ggml-large-v3-turbo-q5_0.bin",
    },
    "whisper_large_v3_turbo": {
        "directory": "f16",
        "artifact_id": "whisper-large-v3-turbo-f16",
        "quantization": "F16",
        "runtime_path": "whisper-model/ggml-large-v3-turbo.bin",
    },
}


def package_whisper_model(
    lock_path: Path,
    *,
    model_key: str,
    output: Path,
    project_root: Path,
) -> None:
    package = _WHISPER_MODEL_PACKAGES.get(model_key)
    if package is None:
        raise ValueError("unsupported whisper model package")
    model = load_lock(lock_path)["sources"][model_key]
    temporary = Path(tempfile.mkdtemp(prefix="meeting-copilot-whisper-model-"))
    try:
        model_path = temporary / model["file"]["path"]
        download_verified(model["file"], model["repository"], model["revision"], model_path)
        write_artifact(
            output / "models" / package["directory"],
            role="model_data",
            artifact_id=package["artifact_id"],
            source_revision=model["revision"],
            recipe={
                "quantization": package["quantization"],
                "source_revision": model["revision"],
            },
            files={package["runtime_path"]: model_path},
            license_value=model["license"],
            project_root=project_root,
        )
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    subcommands = parser.add_subparsers(dest="command", required=True)
    whisper = subcommands.add_parser("package-whisper")
    whisper.add_argument("--lock", type=Path, required=True)
    whisper.add_argument("--metal-runtime-root", type=Path, required=True)
    whisper.add_argument("--metal-cmake-cache", type=Path, required=True)
    whisper.add_argument("--coreml-runtime-root", type=Path, required=True)
    whisper.add_argument("--coreml-cmake-cache", type=Path, required=True)
    whisper.add_argument("--output", type=Path, required=True)
    whisper.add_argument("--project-root", type=Path, required=True)
    model = subcommands.add_parser("package-whisper-model")
    model.add_argument("--lock", type=Path, required=True)
    model.add_argument(
        "--model-key",
        choices=sorted(_WHISPER_MODEL_PACKAGES),
        required=True,
    )
    model.add_argument("--output", type=Path, required=True)
    model.add_argument("--project-root", type=Path, required=True)
    runtime = subcommands.add_parser("package-whisper-runtime")
    runtime.add_argument("--lock", type=Path, required=True)
    runtime.add_argument("--runtime-root", type=Path, required=True)
    runtime.add_argument("--cmake-cache", type=Path, required=True)
    runtime.add_argument("--variant", choices=("metal", "coreml"), required=True)
    runtime.add_argument("--output", type=Path, required=True)
    runtime.add_argument("--project-root", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "package-whisper":
        package_whisper(
            args.lock,
            args.metal_runtime_root,
            args.metal_cmake_cache,
            args.coreml_runtime_root,
            args.coreml_cmake_cache,
            args.output,
            args.project_root,
        )
    elif args.command == "package-whisper-model":
        package_whisper_model(
            args.lock,
            model_key=args.model_key,
            output=args.output,
            project_root=args.project_root,
        )
    else:
        package_whisper_runtime(
            args.lock,
            runtime_root=args.runtime_root,
            cmake_cache=args.cmake_cache,
            variant=args.variant,
            output=args.output,
            project_root=args.project_root,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
