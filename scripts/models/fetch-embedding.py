#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

import httpx

from copilot_service.providers._embedding_runtime import tokenizer_fingerprint
from copilot_service.providers.e5_onnx import E5_MODEL_ID, e5_chunk_schema_spec


_MAX_DOWNLOAD_CONCURRENCY = 4
_MUTABLE_REVISIONS = {"main", "master", "latest"}
_SHA256 = re.compile(r"[0-9a-f]{64}")
_IMMUTABLE_REVISION = re.compile(r"[0-9a-f]{40,64}")
_NATIVE_SUFFIX = re.compile(r"(?:\.dylib|\.so(?:\.\d+)*|\.pyd|\.dll|\.exe)$", re.I)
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


def _load_lock(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "sources"}
        or value.get("schema_version") != 1
        or not isinstance(value.get("sources"), dict)
    ):
        raise ValueError("model source lock must use schema version 1")
    return value


def _model_entry(lock: dict[str, Any], key: str) -> dict[str, Any]:
    group = lock["sources"]
    candidate = group.get(key)
    if isinstance(candidate, dict):
        return candidate
    raise ValueError("embedding model key is absent from source lock")


def _locked_files(entry: dict[str, Any]) -> list[dict[str, Any]]:
    raw = entry.get("files")
    if isinstance(raw, dict):
        files = [
            {"path": path, **value}
            for path, value in raw.items()
            if isinstance(path, str) and isinstance(value, dict)
        ]
    elif isinstance(raw, list):
        files = [dict(item) for item in raw if isinstance(item, dict)]
    else:
        raise ValueError("embedding source lock requires a files inventory")
    normalized: list[dict[str, Any]] = []
    model_id = entry.get("model_id", entry.get("repository"))
    revision = entry.get("revision")
    for item in files:
        path = item.get("path")
        sha256 = item.get("sha256")
        size = item.get("size")
        url = item.get("url")
        if not isinstance(path, str):
            raise ValueError("locked embedding member path is unsafe")
        member = PurePosixPath(path)
        if (
            not path
            or path.startswith("/")
            or "\\" in path
            or any(part in {"", ".", ".."} for part in path.split("/"))
            or member.is_absolute()
        ):
            raise ValueError("locked embedding member path is unsafe")
        if not isinstance(sha256, str) or _SHA256.fullmatch(sha256) is None:
            raise ValueError("locked embedding member requires SHA-256")
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            raise ValueError("locked embedding member requires a positive size")
        if url is None and isinstance(model_id, str) and isinstance(revision, str):
            url = f"https://huggingface.co/{model_id}/resolve/{revision}/{path}"
        if not isinstance(url, str) or not url.startswith("https://"):
            raise ValueError("locked embedding member requires HTTPS URL")
        normalized.append({"path": path, "sha256": sha256, "size": size, "url": url})
    paths = [item["path"] for item in normalized]
    if len(set(paths)) != len(paths):
        raise ValueError("locked embedding member paths must be unique")
    if sum(path.endswith(".onnx") for path in paths) != 1 or "tokenizer.json" not in paths:
        raise ValueError("embedding lock must include ONNX and tokenizer.json assets")
    allowed_suffixes = (".onnx", ".onnx_data", ".json", ".txt", ".model")
    if any(not path.endswith(allowed_suffixes) for path in paths):
        raise ValueError("embedding lock contains a non-model/tokenizer asset")
    return sorted(normalized, key=lambda item: item["path"])


async def _download_files(files: list[dict[str, Any]], destination: Path) -> None:
    semaphore = asyncio.Semaphore(_MAX_DOWNLOAD_CONCURRENCY)
    timeout = httpx.Timeout(120.0, connect=20.0)
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
        async def download(item: dict[str, Any]) -> None:
            async with semaphore:
                target = destination / item["path"]
                target.parent.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha256()
                size = 0
                async with client.stream("GET", item["url"]) as response:
                    response.raise_for_status()
                    if not str(response.url).startswith("https://"):
                        raise ValueError("embedding download redirected away from HTTPS")
                    with target.open("wb") as stream:
                        async for block in response.aiter_bytes(1024 * 1024):
                            size += len(block)
                            if size > item["size"]:
                                raise ValueError("embedding download exceeds locked size")
                            digest.update(block)
                            stream.write(block)
                if size != item["size"]:
                    raise ValueError("embedding download size does not match lock")
                if digest.hexdigest() != item["sha256"]:
                    raise ValueError("downloaded embedding member hash does not match lock")

        await asyncio.gather(*(download(item) for item in files))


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
                raise ValueError("E5 model-data artifact contains native code")
            info = zipfile.ZipInfo(relative, (1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(
                info,
                path.read_bytes(),
                compress_type=zipfile.ZIP_DEFLATED,
                compresslevel=9,
            )


def _locked_license(entry: dict[str, Any]) -> dict[str, str]:
    value = entry.get("license")
    if not isinstance(value, dict) or set(value) != {"id", "text_sha256", "url"}:
        raise ValueError("model source lock requires exact license provenance")
    identifier = value.get("id")
    text_sha256 = value.get("text_sha256")
    url = value.get("url")
    if (
        not isinstance(identifier, str)
        or not identifier
        or not isinstance(text_sha256, str)
        or _SHA256.fullmatch(text_sha256) is None
        or not isinstance(url, str)
        or not url.startswith("https://")
    ):
        raise ValueError("model source lock contains invalid license provenance")
    return {"id": identifier, "text_sha256": text_sha256, "url": url}


def _manifest(
    *,
    entry: dict[str, Any],
    files_root: Path,
    archive: Path,
    tokenizer_hash: str,
) -> dict[str, Any]:
    revision = entry["revision"]
    tokenizer_revision = entry.get("tokenizer_revision", revision)
    if not isinstance(tokenizer_revision, str):
        raise ValueError("tokenizer revision is missing from source lock")
    schema = e5_chunk_schema_spec(
        revision=revision,
        tokenizer_revision=tokenizer_revision,
        tokenizer_config_sha256=tokenizer_hash,
    )
    members: list[dict[str, Any]] = [
        {
            "path": path.relative_to(files_root).as_posix(),
            "size": path.stat().st_size,
            "sha256": _sha256(path),
        }
        for path in sorted(item for item in files_root.rglob("*") if item.is_file())
    ]
    onnx = next(item["path"] for item in members if item["path"].endswith(".onnx"))
    recipe_hash = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    license_value = _locked_license(entry)
    return {
        "schema_version": 1,
        "provenance_type": "model_data",
        "logical_artifact_id": "embedding-e5-model",
        "model_id": E5_MODEL_ID,
        "source_revision": revision,
        "tokenizer_revision": tokenizer_revision,
        "tokenizer_config_sha256": tokenizer_hash,
        "chunk_schema_id": schema.chunk_schema_id,
        "dimension": 384,
        "onnx_path": onnx,
        "tokenizer_path": "tokenizer.json",
        "export_recipe_sha256": recipe_hash,
        "distribution_zip": {
            "path": archive.name,
            "size": archive.stat().st_size,
            "sha256": _sha256(archive),
        },
        "files": members,
        "license": license_value,
    }


async def _run(lock_path: Path, model_key: str, output: Path) -> None:
    lock = _load_lock(lock_path)
    entry = _model_entry(lock, model_key)
    required = {"model_id", "repository", "revision", "tokenizer_revision", "files", "license"}
    if not required <= set(entry):
        raise ValueError("embedding model source lock entry is incomplete")
    model_id = entry.get("model_id", entry.get("repository"))
    revision = entry.get("revision")
    if (
        model_id != E5_MODEL_ID
        or entry.get("repository") != f"https://huggingface.co/{E5_MODEL_ID}"
    ):
        raise ValueError("model key does not resolve to multilingual-e5-small")
    if (
        not isinstance(revision, str)
        or revision.casefold() in _MUTABLE_REVISIONS
        or _IMMUTABLE_REVISION.fullmatch(revision) is None
    ):
        raise ValueError("embedding source revision must be a full immutable revision")
    files = _locked_files(entry)
    if output.exists():
        raise FileExistsError("embedding output already exists")
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.", dir=output.parent))
    try:
        files_root = staging / "files"
        files_root.mkdir()
        await _download_files(files, files_root)
        from tokenizers import Tokenizer  # type: ignore[import-untyped]

        tokenizer = Tokenizer.from_file(str(files_root / "tokenizer.json"))
        tokenizer_hash = tokenizer_fingerprint(tokenizer)
        archive = staging / "model-data.zip"
        _deterministic_zip(files_root, archive)
        manifest = _manifest(
            entry=entry,
            files_root=files_root,
            archive=archive,
            tokenizer_hash=tokenizer_hash,
        )
        (staging / "artifact-manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
            + "\n",
            encoding="utf-8",
        )
        if output.exists():
            raise FileExistsError("embedding output already exists")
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
        asyncio.run(_run(arguments.lock, arguments.model_key, arguments.output))
    except (OSError, ValueError, httpx.HTTPError) as error:
        parser.exit(2, f"embedding fetch failed: {type(error).__name__}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
