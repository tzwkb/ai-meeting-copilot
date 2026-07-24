from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Never, cast

from copilot_service.bench.json_safety import strict_json_dumps, strict_json_loads
from copilot_service.config import DebugRuntimeProfileSelection
from copilot_service.models.manifest import (
    ManifestError,
    VerifiedArtifact,
    VerifiedArtifactSet,
    VerifiedFile,
    sha256_file,
)


_SHA256 = re.compile(r"[0-9a-f]{64}")
_WHISPER_MODEL_ID = "whisper-large-v3-turbo"
_WHISPER_MODEL_ARTIFACT_ID = "whisper-large-v3-turbo-f16"
_WHISPER_MODEL_PATH = "whisper-model/ggml-large-v3-turbo.bin"
_WHISPER_RUNTIME_ARTIFACT_ID = "whisper-cpp-runtime"
_WHISPER_RUNTIME_DIRECTORY = "whisper-runtime"
_WHISPER_BRIDGE_NAME = "libamc_whisper_bridge.dylib"


def _fail() -> Never:
    raise ManifestError("debug_artifact_mismatch")


def _manifest_path(selection: DebugRuntimeProfileSelection, relative: str) -> Path:
    candidate = selection.repository_root / relative
    try:
        relative_path = candidate.relative_to(selection.repository_root)
        current = selection.repository_root
        for index, part in enumerate(relative_path.parts):
            current /= part
            mode = current.lstat().st_mode
            if stat.S_ISLNK(mode):
                _fail()
            if index < len(relative_path.parts) - 1 and not stat.S_ISDIR(mode):
                _fail()
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(selection.repository_root)
    except (OSError, ValueError):
        _fail()
    try:
        is_regular = stat.S_ISREG(resolved.lstat().st_mode)
    except OSError:
        _fail()
    if not is_regular:
        _fail()
    return resolved


def _load_manifest(path: Path, expected_sha256: str) -> dict[str, Any]:
    try:
        encoded = path.read_bytes()
        if hashlib.sha256(encoded).hexdigest() != expected_sha256:
            _fail()
        value = strict_json_loads(encoded.decode("utf-8"))
    except (OSError, UnicodeError, ValueError):
        _fail()
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        _fail()
    return cast(dict[str, Any], value)


def _artifact_document(value: dict[str, Any], *, nested: bool) -> dict[str, Any]:
    artifact = value.get("artifact") if nested else value
    if not isinstance(artifact, dict):
        _fail()
    return cast(dict[str, Any], artifact)


def _verified_files(
    artifact: dict[str, Any],
    root: Path,
    role_for_path: Callable[[str], tuple[str, ...]],
) -> tuple[VerifiedFile, ...]:
    values = artifact.get("files")
    if not isinstance(values, list) or not values:
        _fail()
    verified: list[VerifiedFile] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, dict) or set(value) != {"path", "size", "sha256"}:
            _fail()
        relative = value.get("path")
        size = value.get("size")
        digest = value.get("sha256")
        if (
            not isinstance(relative, str)
            or not relative
            or relative.startswith("/")
            or "\\" in relative
            or str(PurePosixPath(relative)) != relative
            or any(part in {"", ".", ".."} for part in PurePosixPath(relative).parts)
            or relative in seen
            or type(size) is not int
            or size < 0
            or not isinstance(digest, str)
            or _SHA256.fullmatch(digest) is None
        ):
            _fail()
        seen.add(relative)
        candidate = root / relative
        try:
            resolved = candidate.resolve(strict=True)
            resolved.relative_to(root)
            actual_size = resolved.stat().st_size
            actual_digest = sha256_file(resolved)
        except (OSError, ValueError, ManifestError):
            _fail()
        if candidate.is_symlink() or actual_size != size or actual_digest != digest:
            _fail()
        verified.append(
            VerifiedFile(
                path=resolved,
                size=size,
                sha256=digest,
                runtime_roles=role_for_path(relative),
            )
        )
    if seen != _regular_file_inventory(root):
        _fail()
    return tuple(verified)


def _regular_file_inventory(root: Path) -> set[str]:
    if root.is_symlink() or not root.is_dir():
        _fail()
    inventory: set[str] = set()
    for current, directories, files in os.walk(root, followlinks=False):
        current_root = Path(current)
        for name in directories:
            if (current_root / name).is_symlink():
                _fail()
        for name in files:
            path = current_root / name
            if path.is_symlink() or not path.is_file():
                _fail()
            inventory.add(path.relative_to(root).as_posix())
    return inventory


def _whisper_model_roles(relative: str) -> tuple[str, ...]:
    if relative != _WHISPER_MODEL_PATH:
        _fail()
    return ("asr_weights",)


def _whisper_runtime_roles(relative: str) -> tuple[str, ...]:
    path = PurePosixPath(relative)
    if (
        len(path.parts) != 2
        or path.parts[0] != _WHISPER_RUNTIME_DIRECTORY
        or path.suffix != ".dylib"
    ):
        _fail()
    return ("asr_runtime_file",)


def _embedding_roles(relative: str) -> tuple[str, ...]:
    if Path(relative).name == "model.onnx":
        return ("embedding_onnx",)
    if Path(relative).name == "tokenizer.json":
        return ("embedding_tokenizer",)
    return ("embedding_asset",)


def _require_asr_identity(
    artifact: dict[str, Any],
    selection: DebugRuntimeProfileSelection,
) -> None:
    profile = selection.profile.asr
    if (
        profile.provider != "whisper-cpp"
        or profile.model_id != _WHISPER_MODEL_ID
        or profile.runtime_variant != "metal"
        or artifact.get("logical_artifact_id") != _WHISPER_MODEL_ARTIFACT_ID
        or artifact.get("provenance_type") != "model_data"
        or artifact.get("source_revision") != profile.revision
    ):
        _fail()


def _whisper_runtime_recipe_sha256(source_revision: str) -> str:
    recipe = {
        "cmake_generator": "Ninja",
        "CMAKE_BUILD_TYPE": "Release",
        "CMAKE_OSX_ARCHITECTURES": "arm64",
        "CMAKE_OSX_DEPLOYMENT_TARGET": "14.2",
        "BUILD_SHARED_LIBS": True,
        "GGML_METAL": True,
        "WHISPER_COREML": False,
        "WHISPER_COREML_ALLOW_FALLBACK": False,
        "WHISPER_BUILD_EXAMPLES": False,
        "WHISPER_BUILD_TESTS": False,
        "bridge_sampling_strategy": "beam_search",
        "bridge_beam_size": 5,
        "bridge_no_context": True,
        "bridge_single_segment": True,
        "bridge_initial_prompt_schema": "knowledge-terminology-v1",
        "source_revision": source_revision,
    }
    return hashlib.sha256(strict_json_dumps(recipe).encode()).hexdigest()


def _require_runtime_identity(
    artifact: dict[str, Any],
    selection: DebugRuntimeProfileSelection,
) -> None:
    source_revision = selection.artifacts.asr_runtime_manifest.source_revision
    if (
        artifact.get("provenance_type") != "runtime_code"
        or artifact.get("logical_artifact_id") != _WHISPER_RUNTIME_ARTIFACT_ID
        or artifact.get("source_revision") != source_revision
        or artifact.get("export_recipe_sha256")
        != _whisper_runtime_recipe_sha256(source_revision)
    ):
        _fail()


def _require_embedding_identity(
    artifact: dict[str, Any],
    selection: DebugRuntimeProfileSelection,
) -> None:
    profile = selection.profile.embedding
    if (
        profile.provider != "e5-onnx"
        or artifact.get("provenance_type") != "model_data"
        or artifact.get("model_id") != profile.model_id
        or artifact.get("source_revision") != profile.revision
        or artifact.get("tokenizer_revision") != profile.tokenizer_revision
        or artifact.get("dimension") != profile.dense_dimension
        or artifact.get("chunk_schema_id") != profile.chunk_schema_id
        or artifact.get("onnx_path") != "model.onnx"
        or artifact.get("tokenizer_path") != "tokenizer.json"
    ):
        _fail()


def verify_debug_source_artifacts(
    selection: DebugRuntimeProfileSelection,
) -> tuple[VerifiedArtifactSet, VerifiedArtifactSet]:
    if (
        selection.validation_status != "provisional_unvalidated"
        or selection.usage_scope != "debug_source_only"
        or selection.profile.vector_store.provider != "qdrant-client-local"
    ):
        _fail()

    asr_model_manifest = _manifest_path(
        selection, selection.artifacts.asr_model_manifest.path
    )
    asr_model = _artifact_document(
        _load_manifest(
            asr_model_manifest,
            selection.artifacts.asr_model_manifest.sha256,
        ),
        nested=True,
    )
    _require_asr_identity(asr_model, selection)
    asr_root = asr_model_manifest.parent / "extracted"
    asr_files = _verified_files(asr_model, asr_root, _whisper_model_roles)
    if len(asr_files) != 1:
        _fail()

    embedding_manifest = _manifest_path(
        selection, selection.artifacts.embedding_model_manifest.path
    )
    embedding = _artifact_document(
        _load_manifest(
            embedding_manifest,
            selection.artifacts.embedding_model_manifest.sha256,
        ),
        nested=False,
    )
    _require_embedding_identity(embedding, selection)
    embedding_root = embedding_manifest.parent / "files"
    embedding_files = _verified_files(
        embedding,
        embedding_root,
        _embedding_roles,
    )
    if {file.path.name for file in embedding_files} != {
        "model.onnx",
        "tokenizer.json",
    }:
        _fail()

    runtime_manifest = _manifest_path(
        selection, selection.artifacts.asr_runtime_manifest.path
    )
    runtime = _artifact_document(
        _load_manifest(
            runtime_manifest,
            selection.artifacts.asr_runtime_manifest.sha256,
        ),
        nested=True,
    )
    _require_runtime_identity(runtime, selection)
    runtime_root = runtime_manifest.parent / "extracted"
    runtime_files = _verified_files(runtime, runtime_root, _whisper_runtime_roles)
    if sum(file.path.name == _WHISPER_BRIDGE_NAME for file in runtime_files) != 1:
        _fail()

    profile_hash = selection.profile.identity_sha256
    model_set = VerifiedArtifactSet(
        runtime_profile_sha256=profile_hash,
        root=selection.repository_root,
        artifacts=(
            VerifiedArtifact(
                logical_id=_WHISPER_MODEL_ARTIFACT_ID,
                provider_roles=("asr_model",),
                root=asr_root,
                files=asr_files,
            ),
            VerifiedArtifact(
                logical_id=str(embedding.get("logical_artifact_id", "e5")),
                provider_roles=("embedding_model",),
                root=embedding_root,
                files=embedding_files,
            ),
        ),
    )
    runtime_set = VerifiedArtifactSet(
        runtime_profile_sha256=profile_hash,
        root=runtime_root,
        artifacts=(
            VerifiedArtifact(
                logical_id=_WHISPER_RUNTIME_ARTIFACT_ID,
                provider_roles=("asr_runtime",),
                root=runtime_root,
                files=runtime_files,
            ),
        ),
    )
    return model_set, runtime_set


__all__ = ["verify_debug_source_artifacts"]
