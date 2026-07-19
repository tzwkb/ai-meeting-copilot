#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
import zipfile
from pathlib import Path
from typing import Any

from copilot_service.providers._embedding_runtime import tokenizer_fingerprint
from copilot_service.providers.bge_m3_onnx import (
    BGE_M3_MODEL_ID,
    BGE_M3_REVISION,
    bge_m3_chunk_schema_spec,
)


_SHA256 = re.compile(r"[0-9a-f]{64}")
_IMMUTABLE_REVISION = re.compile(r"[0-9a-f]{40,64}")
_NATIVE_SUFFIX = re.compile(r"(?:\.dylib|\.so(?:\.\d+)*|\.pyd|\.dll|\.exe)$", re.I)
_EXPORTER_PACKAGES = ("optimum", "transformers", "torch")
_RUNTIME_ASSET_SUFFIXES = (".onnx", ".onnx_data", ".json", ".txt", ".model")
_NATIVE_MAGICS = {
    b"\x7fELF",
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _load_entry(path: Path, key: str) -> dict[str, Any]:
    lock = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(lock, dict)
        or set(lock) != {"schema_version", "sources"}
        or lock.get("schema_version") != 1
        or not isinstance(lock.get("sources"), dict)
    ):
        raise ValueError("model source lock must use schema version 1")
    candidate = lock["sources"].get(key)
    if isinstance(candidate, dict):
        return candidate
    raise ValueError("BGE-M3 model key is absent from source lock")


def _locked_license(entry: dict[str, Any]) -> dict[str, str]:
    value = entry.get("license")
    if not isinstance(value, dict) or set(value) != {"id", "text_sha256", "url"}:
        raise ValueError("BGE-M3 model license provenance is incomplete")
    identifier = value.get("id")
    text_sha256 = value.get("text_sha256")
    url = value.get("url")
    if (
        identifier != "MIT"
        or not isinstance(text_sha256, str)
        or _SHA256.fullmatch(text_sha256) is None
        or not isinstance(url, str)
        or not url.startswith("https://")
    ):
        raise ValueError("BGE-M3 MIT model license provenance is invalid")
    return {"id": identifier, "text_sha256": text_sha256, "url": url}


def _exporter_versions(lock_path: Path) -> dict[str, str]:
    lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    packages = lock.get("package")
    if not isinstance(packages, list):
        raise ValueError("uv.lock has no package inventory")
    locked = {
        package.get("name"): package.get("version")
        for package in packages
        if isinstance(package, dict)
    }
    versions: dict[str, str] = {}
    for package in _EXPORTER_PACKAGES:
        locked_version = locked.get(package)
        if not isinstance(locked_version, str):
            raise ValueError(f"exporter package {package} is absent from uv.lock")
        try:
            installed_version = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError as error:
            raise ValueError(f"exporter package {package} is not installed") from error
        if installed_version != locked_version:
            raise ValueError(f"exporter package {package} does not match uv.lock")
        versions[package] = installed_version
    return versions


def _deterministic_zip(files_root: Path, destination: Path) -> None:
    with zipfile.ZipFile(
        destination,
        "w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=9,
    ) as archive:
        for path in sorted(item for item in files_root.rglob("*") if item.is_file()):
            relative = path.relative_to(files_root).as_posix()
            with path.open("rb") as stream:
                magic = stream.read(4)
            if (
                _NATIVE_SUFFIX.search(relative) is not None
                or magic in _NATIVE_MAGICS
                or magic[:2] == b"MZ"
            ):
                raise ValueError("BGE-M3 model-data export contains native code")
            info = zipfile.ZipInfo(relative, (1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(
                info,
                path.read_bytes(),
                compress_type=zipfile.ZIP_DEFLATED,
                compresslevel=9,
            )


def _run(lock_path: Path, model_key: str, output: Path) -> None:
    entry = _load_entry(lock_path, model_key)
    required = {"model_id", "repository", "revision", "tokenizer_revision", "license"}
    if not required <= set(entry):
        raise ValueError("BGE-M3 model source lock entry is incomplete")
    model_id = entry.get("model_id", entry.get("repository"))
    revision = entry.get("revision")
    if (
        model_id != BGE_M3_MODEL_ID
        or entry.get("repository") != f"https://huggingface.co/{BGE_M3_MODEL_ID}"
        or revision != BGE_M3_REVISION
    ):
        raise ValueError("BGE-M3 source lock does not match the pinned candidate")
    license_value = _locked_license(entry)
    project_root = Path(__file__).resolve().parents[2]
    exporter_versions = _exporter_versions(project_root / "python-service/uv.lock")
    if output.exists():
        raise FileExistsError("BGE-M3 output already exists")
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.", dir=output.parent))
    export_root = staging / "export"
    files_root = staging / "files"
    files_root.mkdir()
    command = [
        "optimum-cli",
        "export",
        "onnx",
        "--model",
        model_id,
        "--revision",
        revision,
        "--task",
        "feature-extraction",
        "--opset",
        "17",
        str(export_root),
    ]
    environment = dict(os.environ)
    environment["HF_HOME"] = str(staging / "hf-home")
    environment["TRANSFORMERS_CACHE"] = str(staging / "hf-home" / "transformers")
    try:
        subprocess.run(command, check=True, env=environment)
        onnx_files = sorted(export_root.glob("*.onnx"))
        if len(onnx_files) != 1 or not (export_root / "tokenizer.json").is_file():
            raise ValueError("BGE-M3 export must produce one ONNX file and tokenizer.json")
        for source in sorted(item for item in export_root.iterdir() if item.is_file()):
            if _NATIVE_SUFFIX.search(source.name) is not None:
                raise ValueError("BGE-M3 exporter emitted native code in model data")
            if source.name.endswith(_RUNTIME_ASSET_SUFFIXES):
                shutil.copy2(source, files_root / source.name)
        from tokenizers import Tokenizer  # type: ignore[import-untyped]

        tokenizer = Tokenizer.from_file(str(files_root / "tokenizer.json"))
        tokenizer_hash = tokenizer_fingerprint(tokenizer)
        tokenizer_revision = entry.get("tokenizer_revision", revision)
        if (
            not isinstance(tokenizer_revision, str)
            or _IMMUTABLE_REVISION.fullmatch(tokenizer_revision) is None
        ):
            raise ValueError("BGE-M3 tokenizer revision must be immutable")
        schema = bge_m3_chunk_schema_spec(
            revision=revision,
            tokenizer_revision=tokenizer_revision,
            tokenizer_config_sha256=tokenizer_hash,
        )
        archive = staging / "model-data.zip"
        _deterministic_zip(files_root, archive)
        files = [
            {
                "path": path.relative_to(files_root).as_posix(),
                "size": path.stat().st_size,
                "sha256": _sha256(path),
            }
            for path in sorted(item for item in files_root.rglob("*") if item.is_file())
        ]
        recipe = {
            "command": command[:-1] + ["<output>"],
            "exporter_versions": exporter_versions,
            "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        }
        manifest = {
            "schema_version": 1,
            "provenance_type": "model_data",
            "logical_artifact_id": "embedding-bge-m3-model",
            "model_id": model_id,
            "source_revision": revision,
            "tokenizer_revision": tokenizer_revision,
            "tokenizer_config_sha256": tokenizer_hash,
            "chunk_schema_id": schema.chunk_schema_id,
            "dimension": 1024,
            "onnx_path": onnx_files[0].name,
            "tokenizer_path": "tokenizer.json",
            "opset": 17,
            "export_command": recipe["command"],
            "exporter_versions": exporter_versions,
            "export_recipe_sha256": hashlib.sha256(
                json.dumps(
                    recipe,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
            ).hexdigest(),
            "distribution_zip": {
                "path": archive.name,
                "size": archive.stat().st_size,
                "sha256": _sha256(archive),
            },
            "files": files,
            "license": license_value,
        }
        (staging / "artifact-manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
            + "\n",
            encoding="utf-8",
        )
        shutil.rmtree(export_root)
        shutil.rmtree(staging / "hf-home", ignore_errors=True)
        if output.exists():
            raise FileExistsError("BGE-M3 output already exists")
        os.replace(staging, output)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lock", type=Path, required=True)
    parser.add_argument("--model-key", required=True)
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    try:
        _run(arguments.lock, arguments.model_key, arguments.output)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(2, f"BGE-M3 export failed: {type(error).__name__}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
