from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import zipfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Protocol, cast
from urllib.parse import urlsplit

import httpx

from copilot_service.bench.artifacts import (
    artifact_manifest_sha256,
    validate_selected_artifact,
)
from copilot_service.bench.json_safety import atomic_write_json, strict_json_dumps
from copilot_service.config import RuntimeProfile, load_runtime_profile


ManifestType = Literal["model_data", "runtime_code", "bundled_project_source"]
ProviderRole = Literal[
    "asr_model",
    "embedding_model",
    "asr_runtime",
    "embedding_runtime",
    "vector_runtime",
    "asr_provider_source",
    "embedding_provider_source",
    "vector_provider_source",
]

_SHA256 = re.compile(r"[0-9a-f]{64}")
_LOGICAL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_STAGES = ("asr", "retrieval", "vector-store")
_TOP_FIELDS = {
    "schema_version",
    "manifest_type",
    "runtime_profile_sha256",
    "artifact_set_sha256",
    "artifacts",
}
_PROVENANCE_FIELDS = {"stage", "baseline_id"}
_LICENSE_FIELDS = {"id", "text_sha256", "url"}
_FILE_FIELDS = {"path", "size", "sha256", "runtime_roles"}
_DOWNLOAD_FIELDS = {
    "logical_artifact_id",
    "provenance_type",
    "provider_roles",
    "source_revision",
    "artifact_metadata_sha256",
    "selected_artifact_sha256",
    "baseline_provenance",
    "distribution_zip",
    "files",
    "license",
    "destination",
}
_SOURCE_FIELDS = {
    "logical_component_id",
    "provenance_type",
    "provider_roles",
    "source_revision",
    "artifact_metadata_sha256",
    "selected_artifact_sha256",
    "baseline_provenance",
    "source_paths",
    "license",
}
_URL_MAP_FIELDS = {"schema_version", "artifacts"}
_URL_ENTRY_FIELDS = {"logical_artifact_id", "url", "destination"}
_MODEL_ROLES = {"asr_model", "embedding_model"}
_RUNTIME_ROLES = {"asr_runtime", "embedding_runtime", "vector_runtime"}
_SOURCE_ROLES = {
    "asr_provider_source",
    "embedding_provider_source",
    "vector_provider_source",
}


class ManifestError(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class ArchiveFetcher(Protocol):
    async def fetch(
        self,
        *,
        url: str,
        destination: Path,
        expected_size: int,
        expected_sha256: str,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class VerifiedFile:
    path: Path
    size: int
    sha256: str
    runtime_roles: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class VerifiedArtifact:
    logical_id: str
    provider_roles: tuple[ProviderRole, ...]
    root: Path
    files: tuple[VerifiedFile, ...]


@dataclass(frozen=True, slots=True)
class VerifiedArtifactSet:
    runtime_profile_sha256: str
    root: Path
    artifacts: tuple[VerifiedArtifact, ...]

    def by_role(self, role: ProviderRole) -> tuple[VerifiedArtifact, ...]:
        return tuple(artifact for artifact in self.artifacts if role in artifact.provider_roles)


class HTTPSArchiveFetcher:
    def __init__(
        self,
        *,
        timeout_seconds: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._timeout = timeout_seconds
        self._transport = transport

    async def fetch(
        self,
        *,
        url: str,
        destination: Path,
        expected_size: int,
        expected_sha256: str,
    ) -> None:
        _validate_https_url(url, "blocked_artifact_distribution")
        digest = hashlib.sha256()
        written = 0
        timeout = httpx.Timeout(self._timeout, connect=min(self._timeout, 20.0))
        try:
            async with httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=True,
                transport=self._transport,
            ) as client:
                async with client.stream("GET", url) as response:
                    response.raise_for_status()
                    for hop in (*response.history, response):
                        _validate_https_url(str(hop.url), "blocked_artifact_distribution")
                    descriptor = os.open(
                        destination,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                        0o600,
                    )
                    try:
                        with os.fdopen(descriptor, "wb") as output:
                            async for block in response.aiter_bytes(1024 * 1024):
                                written += len(block)
                                if written > expected_size:
                                    raise ManifestError("artifact_distribution_mismatch")
                                digest.update(block)
                                output.write(block)
                            output.flush()
                            os.fsync(output.fileno())
                    except BaseException:
                        destination.unlink(missing_ok=True)
                        raise
        except ManifestError:
            raise
        except (httpx.HTTPError, OSError) as error:
            raise ManifestError("blocked_artifact_distribution") from error
        if written != expected_size or digest.hexdigest() != expected_sha256:
            destination.unlink(missing_ok=True)
            raise ManifestError("artifact_distribution_mismatch")


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ManifestError("manifest_invalid")
        result[key] = value
    return result


def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(ManifestError("manifest_invalid")),
        )
    except ManifestError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ManifestError("manifest_unavailable") from error
    if not isinstance(value, dict):
        raise ManifestError("manifest_invalid")
    return value


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0),
        )
    except OSError as error:
        raise ManifestError("artifact_file_unavailable") from error
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ManifestError("artifact_file_unsafe")
        while block := os.read(descriptor, 1024 * 1024):
            digest.update(block)
    finally:
        os.close(descriptor)
    return digest.hexdigest()


def _validate_hash(value: object, code: str = "manifest_invalid") -> str:
    if not isinstance(value, str) or _SHA256.fullmatch(value) is None:
        raise ManifestError(code)
    return value


def _validate_logical_id(value: object) -> str:
    if not isinstance(value, str) or _LOGICAL_ID.fullmatch(value) is None:
        raise ManifestError("manifest_invalid")
    return value


def _validate_relative_path(value: object, code: str = "manifest_path_unsafe") -> str:
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value:
        raise ManifestError(code)
    path = PurePosixPath(value)
    if str(path) != value or any(part in {"", ".", ".."} for part in path.parts):
        raise ManifestError(code)
    return value


def _validate_https_url(value: object, code: str = "manifest_invalid") -> str:
    if not isinstance(value, str):
        raise ManifestError(code)
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ManifestError(code)
    return value


def _validate_license(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or set(value) != _LICENSE_FIELDS:
        raise ManifestError("manifest_license_invalid")
    identifier = value.get("id")
    if not isinstance(identifier, str) or not identifier or identifier != identifier.strip():
        raise ManifestError("manifest_license_invalid")
    return {
        "id": identifier,
        "text_sha256": _validate_hash(value.get("text_sha256")),
        "url": _validate_https_url(value.get("url")),
    }


def _artifact_set_hash(value: dict[str, Any]) -> str:
    canonical = {key: child for key, child in value.items() if key != "artifact_set_sha256"}
    return _sha256_bytes(strict_json_dumps(canonical).encode("utf-8"))


def _artifact_metadata_hash(value: dict[str, Any]) -> str:
    return _sha256_bytes(strict_json_dumps(value).encode("utf-8"))


def _validate_provenance(value: object) -> list[dict[str, str]]:
    if not isinstance(value, list) or not value:
        raise ManifestError("manifest_provenance_invalid")
    result: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for entry in value:
        if not isinstance(entry, dict) or set(entry) != _PROVENANCE_FIELDS:
            raise ManifestError("manifest_provenance_invalid")
        stage = entry.get("stage")
        baseline_id = entry.get("baseline_id")
        if stage not in _STAGES or not isinstance(baseline_id, str):
            raise ManifestError("manifest_provenance_invalid")
        if re.fullmatch(r"[0-9a-f]{12}", baseline_id) is None:
            raise ManifestError("manifest_provenance_invalid")
        identity = (stage, baseline_id)
        if identity in seen:
            raise ManifestError("manifest_provenance_invalid")
        seen.add(identity)
        result.append({"stage": stage, "baseline_id": baseline_id})
    if result != sorted(
        result,
        key=lambda item: (_STAGES.index(item["stage"]), item["baseline_id"]),
    ):
        raise ManifestError("manifest_provenance_invalid")
    return result


def _validate_selected_hashes(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (_validate_hash(value),)
    if not isinstance(value, list) or not value:
        raise ManifestError("manifest_provenance_invalid")
    hashes = tuple(_validate_hash(item) for item in value)
    if len(set(hashes)) != len(hashes) or list(hashes) != sorted(hashes):
        raise ManifestError("manifest_provenance_invalid")
    return hashes


def _validate_destination_graph(artifacts: Sequence[dict[str, Any]]) -> None:
    destinations: list[tuple[str, tuple[str, ...]]] = []
    for artifact in artifacts:
        destination = _validate_relative_path(artifact.get("destination"))
        parts = PurePosixPath(destination).parts
        for _, prior_parts in destinations:
            shorter = min(len(parts), len(prior_parts))
            if parts[:shorter] == prior_parts[:shorter]:
                raise ManifestError("artifact_destination_overlap")
        destinations.append((destination, parts))


def _validate_license_identities(artifacts: Iterable[dict[str, Any]]) -> None:
    identities: dict[str, tuple[str, str]] = {}
    for artifact in artifacts:
        license_value = _validate_license(artifact.get("license"))
        identity = (license_value["text_sha256"], license_value["url"])
        existing = identities.setdefault(license_value["id"], identity)
        if existing != identity:
            raise ManifestError("license_identity_conflict")


def _validate_download_artifact(
    value: object,
    *,
    manifest_type: Literal["model_data", "runtime_code"],
) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != _DOWNLOAD_FIELDS:
        raise ManifestError("manifest_invalid")
    if value.get("provenance_type") != manifest_type:
        raise ManifestError("manifest_role_invalid")
    _validate_logical_id(value.get("logical_artifact_id"))
    revision = value.get("source_revision")
    provider_roles = value.get("provider_roles")
    allowed_roles = _MODEL_ROLES if manifest_type == "model_data" else _RUNTIME_ROLES
    if (
        not isinstance(revision, str)
        or not revision
        or revision.casefold() in {"main", "master", "latest"}
        or not isinstance(provider_roles, list)
        or not provider_roles
        or not all(isinstance(role, str) for role in provider_roles)
        or len(set(provider_roles)) != len(provider_roles)
        or provider_roles != sorted(provider_roles)
        or any(role not in allowed_roles for role in provider_roles)
    ):
        raise ManifestError("manifest_invalid")
    _validate_hash(value.get("artifact_metadata_sha256"))
    _validate_selected_hashes(value.get("selected_artifact_sha256"))
    _validate_provenance(value.get("baseline_provenance"))
    distribution = value.get("distribution_zip")
    if not isinstance(distribution, dict) or set(distribution) != {"url", "size", "sha256"}:
        raise ManifestError("manifest_distribution_invalid")
    size = distribution.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        raise ManifestError("manifest_distribution_invalid")
    _validate_https_url(distribution.get("url"))
    _validate_hash(distribution.get("sha256"))
    files = value.get("files")
    if not isinstance(files, list) or not files:
        raise ManifestError("manifest_files_invalid")
    paths: set[str] = set()
    for file in files:
        if not isinstance(file, dict) or set(file) != _FILE_FIELDS:
            raise ManifestError("manifest_files_invalid")
        path = _validate_relative_path(file.get("path"))
        file_size = file.get("size")
        runtime_roles = file.get("runtime_roles")
        if (
            path in paths
            or not isinstance(file_size, int)
            or isinstance(file_size, bool)
            or file_size < 0
            or not isinstance(runtime_roles, list)
            or not runtime_roles
            or not all(isinstance(role, str) for role in runtime_roles)
            or len(set(runtime_roles)) != len(runtime_roles)
            or runtime_roles != sorted(runtime_roles)
            or not all(runtime_roles)
        ):
            raise ManifestError("manifest_files_invalid")
        paths.add(path)
        _validate_hash(file.get("sha256"))
    if files != sorted(files, key=lambda item: item["path"]):
        raise ManifestError("manifest_files_invalid")
    _validate_license(value.get("license"))
    _validate_relative_path(value.get("destination"))
    return value


def _validate_source_artifact(value: object) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != _SOURCE_FIELDS:
        raise ManifestError("manifest_invalid")
    if value.get("provenance_type") != "bundled_project_source":
        raise ManifestError("manifest_role_invalid")
    _validate_logical_id(value.get("logical_component_id"))
    revision = value.get("source_revision")
    if (
        not isinstance(revision, str)
        or not revision
        or revision.casefold() in {"main", "master", "latest"}
        or not isinstance(value.get("provider_roles"), list)
        or not value["provider_roles"]
        or not all(isinstance(role, str) for role in value["provider_roles"])
        or len(set(value["provider_roles"])) != len(value["provider_roles"])
        or value["provider_roles"] != sorted(value["provider_roles"])
        or any(role not in _SOURCE_ROLES for role in value["provider_roles"])
    ):
        raise ManifestError("manifest_invalid")
    _validate_hash(value.get("artifact_metadata_sha256"))
    _validate_selected_hashes(value.get("selected_artifact_sha256"))
    _validate_provenance(value.get("baseline_provenance"))
    source_paths = value.get("source_paths")
    if not isinstance(source_paths, list) or not source_paths:
        raise ManifestError("manifest_files_invalid")
    paths: set[str] = set()
    for source in source_paths:
        if not isinstance(source, dict) or set(source) != {"path", "sha256"}:
            raise ManifestError("manifest_files_invalid")
        path = _validate_relative_path(source.get("path"))
        if path in paths:
            raise ManifestError("manifest_files_invalid")
        paths.add(path)
        _validate_hash(source.get("sha256"))
    if source_paths != sorted(source_paths, key=lambda item: item["path"]):
        raise ManifestError("manifest_files_invalid")
    _validate_license(value.get("license"))
    return value


def validate_release_manifest(
    value: object,
    *,
    expected_type: ManifestType | None = None,
) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != _TOP_FIELDS:
        raise ManifestError("manifest_invalid")
    if value.get("schema_version") != 1:
        raise ManifestError("manifest_invalid")
    manifest_type = value.get("manifest_type")
    if manifest_type not in {"model_data", "runtime_code", "bundled_project_source"}:
        raise ManifestError("manifest_invalid")
    if expected_type is not None and manifest_type != expected_type:
        raise ManifestError("manifest_role_invalid")
    _validate_hash(value.get("runtime_profile_sha256"))
    expected_hash = _validate_hash(value.get("artifact_set_sha256"))
    artifacts = value.get("artifacts")
    if not isinstance(artifacts, list) or not artifacts:
        raise ManifestError("manifest_invalid")
    ids: set[str] = set()
    for artifact in artifacts:
        if manifest_type == "bundled_project_source":
            validated = _validate_source_artifact(artifact)
            logical_id = cast(str, validated["logical_component_id"])
        else:
            validated = _validate_download_artifact(
                artifact,
                manifest_type=cast(Literal["model_data", "runtime_code"], manifest_type),
            )
            logical_id = cast(str, validated["logical_artifact_id"])
        if logical_id in ids:
            raise ManifestError("artifact_identity_conflict")
        ids.add(logical_id)
    if artifacts != sorted(
        artifacts,
        key=lambda item: str(item.get("logical_artifact_id", item.get("logical_component_id"))),
    ):
        raise ManifestError("manifest_artifact_order_invalid")
    _validate_license_identities(artifacts)
    if manifest_type in {"model_data", "runtime_code"}:
        _validate_destination_graph(artifacts)
    if _artifact_set_hash(value) != expected_hash:
        raise ManifestError("manifest_set_hash_mismatch")
    return value


def load_release_manifest(
    path: Path,
    *,
    expected_type: ManifestType | None = None,
) -> dict[str, Any]:
    return validate_release_manifest(_load_json(Path(path)), expected_type=expected_type)


def validate_release_set(
    *,
    runtime_manifest: dict[str, Any],
    model_manifest: dict[str, Any],
    source_manifest: dict[str, Any],
    runtime_profile_sha256: str,
) -> None:
    manifests = (
        validate_release_manifest(runtime_manifest, expected_type="runtime_code"),
        validate_release_manifest(model_manifest, expected_type="model_data"),
        validate_release_manifest(source_manifest, expected_type="bundled_project_source"),
    )
    for manifest in manifests:
        if manifest["runtime_profile_sha256"] != runtime_profile_sha256:
            raise ManifestError("runtime_profile_hash_mismatch")
    _validate_license_identities(
        artifact for manifest in manifests for artifact in manifest["artifacts"]
    )
    logical_ids: dict[str, ManifestType] = {}
    for manifest in manifests:
        manifest_type = cast(ManifestType, manifest["manifest_type"])
        for artifact in manifest["artifacts"]:
            logical_id = artifact.get("logical_artifact_id", artifact.get("logical_component_id"))
            prior = logical_ids.setdefault(logical_id, manifest_type)
            if prior != manifest_type:
                raise ManifestError("artifact_identity_conflict")


def _runtime_role(stage: str, provenance_type: str) -> ProviderRole:
    mapping: dict[tuple[str, str], ProviderRole] = {
        ("asr", "model_data"): "asr_model",
        ("retrieval", "model_data"): "embedding_model",
        ("asr", "runtime_code"): "asr_runtime",
        ("retrieval", "runtime_code"): "embedding_runtime",
        ("vector-store", "runtime_code"): "vector_runtime",
        ("asr", "bundled_project_source"): "asr_provider_source",
        ("retrieval", "bundled_project_source"): "embedding_provider_source",
        ("vector-store", "bundled_project_source"): "vector_provider_source",
    }
    try:
        return mapping[(stage, provenance_type)]
    except KeyError as error:
        raise ManifestError("manifest_role_invalid") from error


def _file_runtime_role(provider_role: ProviderRole, path: str) -> str:
    name = PurePosixPath(path).name.casefold()
    lowered = path.casefold()
    if provider_role == "embedding_model":
        if name.endswith(".onnx"):
            return "embedding_onnx"
        if any(
            token in lowered
            for token in (
                "tokenizer",
                "sentencepiece",
                "special_tokens",
                "vocab",
                "merges.txt",
            )
        ):
            return "embedding_tokenizer"
        return "embedding_asset"
    if provider_role == "asr_model":
        if ".mlmodelc/" in lowered or name.endswith((".mlmodel", ".mlpackage")):
            return "asr_coreml_asset"
        if name.endswith((".bin", ".gguf", ".onnx")):
            return "asr_weights"
        return "asr_asset"
    if provider_role == "vector_runtime":
        return "vector_runtime_file"
    if provider_role == "embedding_runtime":
        return "embedding_runtime_file"
    if provider_role == "asr_runtime":
        return "asr_runtime_file"
    return "provider_source"


def _load_url_map(path: Path) -> dict[str, dict[str, str]]:
    value = _load_json(path)
    if set(value) != _URL_MAP_FIELDS or value.get("schema_version") != 1:
        raise ManifestError("artifact_url_map_invalid")
    artifacts = value.get("artifacts")
    if not isinstance(artifacts, list):
        raise ManifestError("artifact_url_map_invalid")
    result: dict[str, dict[str, str]] = {}
    destinations: list[dict[str, Any]] = []
    for entry in artifacts:
        if not isinstance(entry, dict) or set(entry) != _URL_ENTRY_FIELDS:
            raise ManifestError("artifact_url_map_invalid")
        logical_id = _validate_logical_id(entry.get("logical_artifact_id"))
        if logical_id in result:
            raise ManifestError("artifact_url_map_invalid")
        result[logical_id] = {
            "url": _validate_https_url(
                entry.get("url"),
                "blocked_artifact_distribution",
            ),
            "destination": _validate_relative_path(entry.get("destination")),
        }
        destinations.append({"destination": result[logical_id]["destination"]})
    _validate_destination_graph(destinations)
    return result


def _stage_value(
    profile: RuntimeProfile,
    field: Literal["baseline_ids", "selected_artifact_sha256"],
    stage: str,
) -> str:
    value = (
        profile.baseline_ids
        if field == "baseline_ids"
        else profile.selected_artifact_sha256
    )
    return {
        "asr": value.asr,
        "retrieval": value.retrieval,
        "vector-store": value.vector_store,
    }[stage]


def _source_identity(value: dict[str, Any]) -> str:
    return strict_json_dumps(value)


def _merge_provenance(
    existing: dict[str, Any],
    *,
    stage: str,
    baseline_id: str,
    selected_hash: str,
    provider_role: ProviderRole,
) -> None:
    current = existing["selected_artifact_sha256"]
    hashes = {current} if isinstance(current, str) else set(current)
    hashes.add(selected_hash)
    ordered_hashes = sorted(hashes)
    existing["selected_artifact_sha256"] = (
        ordered_hashes[0] if len(ordered_hashes) == 1 else ordered_hashes
    )
    existing["baseline_provenance"].append({"stage": stage, "baseline_id": baseline_id})
    existing["baseline_provenance"].sort(
        key=lambda item: (_STAGES.index(item["stage"]), item["baseline_id"])
    )
    roles = set(existing["provider_roles"])
    roles.add(provider_role)
    existing["provider_roles"] = sorted(roles)
    for file in existing.get("files", []):
        runtime_roles = set(file["runtime_roles"])
        runtime_roles.add(_file_runtime_role(provider_role, file["path"]))
        file["runtime_roles"] = sorted(runtime_roles)


def _collect_selected_entries(
    *,
    profile: RuntimeProfile,
    baselines_root: Path,
) -> list[tuple[str, str, str, dict[str, Any]]]:
    entries: list[tuple[str, str, str, dict[str, Any]]] = []
    for stage in _STAGES:
        baseline_id = _stage_value(profile, "baseline_ids", stage)
        expected_hash = _stage_value(profile, "selected_artifact_sha256", stage)
        baseline = baselines_root / baseline_id
        selected_path = baseline / "selected-artifact.json"
        selected = _load_json(selected_path)
        try:
            validate_selected_artifact(selected)
            actual_hash = artifact_manifest_sha256(selected)
        except ValueError as error:
            raise ManifestError("selected_artifact_invalid") from error
        if actual_hash != expected_hash:
            raise ManifestError("selected_artifact_hash_mismatch")
        for artifact in selected["artifacts"]:
            entries.append((stage, baseline_id, actual_hash, artifact))
    return entries


def _build_release_manifests(
    *,
    profile: RuntimeProfile,
    baselines_root: Path,
    url_map: dict[str, dict[str, str]],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    by_type: dict[ManifestType, dict[str, dict[str, Any]]] = {
        "runtime_code": {},
        "model_data": {},
        "bundled_project_source": {},
    }
    identities: dict[tuple[ManifestType, str], str] = {}
    referenced_urls: set[str] = set()
    for stage, baseline_id, selected_hash, artifact in _collect_selected_entries(
        profile=profile,
        baselines_root=baselines_root,
    ):
        provenance_type = cast(ManifestType, artifact["provenance_type"])
        provider_role = _runtime_role(stage, provenance_type)
        logical_id = str(
            artifact.get("logical_artifact_id", artifact.get("logical_component_id"))
        )
        identity = _source_identity(artifact)
        identity_key = (provenance_type, logical_id)
        if identity_key in identities:
            if identities[identity_key] != identity:
                raise ManifestError("artifact_identity_conflict")
            _merge_provenance(
                by_type[provenance_type][logical_id],
                stage=stage,
                baseline_id=baseline_id,
                selected_hash=selected_hash,
                provider_role=provider_role,
            )
            continue
        identities[identity_key] = identity
        common: dict[str, Any] = {
            "provenance_type": provenance_type,
            "provider_roles": [provider_role],
            "source_revision": artifact["source_revision"],
            "artifact_metadata_sha256": _artifact_metadata_hash(artifact),
            "selected_artifact_sha256": selected_hash,
            "baseline_provenance": [{"stage": stage, "baseline_id": baseline_id}],
            "license": artifact["license"],
        }
        if provenance_type == "bundled_project_source":
            if logical_id in url_map:
                raise ManifestError("source_distribution_forbidden")
            release_entry = {
                "logical_component_id": logical_id,
                **common,
                "source_paths": sorted(artifact["source_paths"], key=lambda item: item["path"]),
            }
        else:
            mapping = url_map.get(logical_id)
            if mapping is None:
                raise ManifestError("blocked_artifact_distribution")
            referenced_urls.add(logical_id)
            release_entry = {
                "logical_artifact_id": logical_id,
                **common,
                "distribution_zip": {
                    "url": mapping["url"],
                    "size": artifact["distribution_zip"]["size"],
                    "sha256": artifact["distribution_zip"]["sha256"],
                },
                "files": [
                    {
                        **file,
                        "runtime_roles": [_file_runtime_role(provider_role, file["path"])],
                    }
                    for file in sorted(artifact["files"], key=lambda item: item["path"])
                ],
                "destination": mapping["destination"],
            }
        by_type[provenance_type][logical_id] = release_entry
    if referenced_urls != set(url_map):
        raise ManifestError("artifact_url_map_invalid")
    profile_hash = profile.identity_sha256
    manifests: list[dict[str, Any]] = []
    manifest_types: tuple[ManifestType, ...] = (
        "runtime_code",
        "model_data",
        "bundled_project_source",
    )
    for manifest_type in manifest_types:
        artifacts = sorted(
            by_type[manifest_type].values(),
            key=lambda item: str(item.get("logical_artifact_id", item.get("logical_component_id"))),
        )
        if not artifacts:
            raise ManifestError("artifact_set_omission")
        manifest: dict[str, Any] = {
            "schema_version": 1,
            "manifest_type": manifest_type,
            "runtime_profile_sha256": profile_hash,
            "artifact_set_sha256": "0" * 64,
            "artifacts": artifacts,
        }
        manifest["artifact_set_sha256"] = _artifact_set_hash(manifest)
        manifests.append(manifest)
    runtime_manifest, model_manifest, source_manifest = manifests
    validate_release_set(
        runtime_manifest=runtime_manifest,
        model_manifest=model_manifest,
        source_manifest=source_manifest,
        runtime_profile_sha256=profile_hash,
    )
    return runtime_manifest, model_manifest, source_manifest


def _expected_file_map(artifact: dict[str, Any]) -> dict[str, tuple[int, str]]:
    return {
        file["path"]: (file["size"], file["sha256"])
        for file in artifact["files"]
    }


def safely_extract_verified_zip(
    archive: Path,
    destination: Path,
    *,
    expected_files: dict[str, tuple[int, str]],
) -> None:
    if destination.exists():
        raise ManifestError("artifact_destination_exists")
    destination.mkdir(mode=0o700, parents=True)
    seen: set[str] = set()
    try:
        with zipfile.ZipFile(archive) as source:
            for info in source.infolist():
                name = info.filename.rstrip("/")
                if not name:
                    continue
                safe_name = _validate_relative_path(name, "artifact_archive_unsafe")
                mode = info.external_attr >> 16
                if info.flag_bits & 0x1 or stat.S_ISLNK(mode):
                    raise ManifestError("artifact_archive_unsafe")
                if info.is_dir():
                    continue
                if safe_name in seen or safe_name not in expected_files:
                    raise ManifestError("artifact_extracted_set_mismatch")
                seen.add(safe_name)
                expected_size, expected_hash = expected_files[safe_name]
                if info.file_size != expected_size:
                    raise ManifestError("artifact_extracted_hash_mismatch")
                target = destination.joinpath(*PurePosixPath(safe_name).parts)
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                descriptor = os.open(
                    target,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                )
                digest = hashlib.sha256()
                size = 0
                with source.open(info) as reader, os.fdopen(descriptor, "wb") as output:
                    while block := reader.read(1024 * 1024):
                        size += len(block)
                        if size > expected_size:
                            raise ManifestError("artifact_extracted_hash_mismatch")
                        digest.update(block)
                        output.write(block)
                    output.flush()
                    os.fsync(output.fileno())
                if size != expected_size or digest.hexdigest() != expected_hash:
                    raise ManifestError("artifact_extracted_hash_mismatch")
        if seen != set(expected_files):
            raise ManifestError("artifact_extracted_set_mismatch")
    except (OSError, zipfile.BadZipFile) as error:
        shutil.rmtree(destination, ignore_errors=True)
        raise ManifestError("artifact_archive_invalid") from error
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise


async def _verify_distributions(
    manifests: Sequence[dict[str, Any]],
    *,
    fetcher: ArchiveFetcher,
    staging_root: Path,
) -> None:
    semaphore = asyncio.Semaphore(2)

    async def verify(artifact: dict[str, Any]) -> None:
        logical_id = artifact["logical_artifact_id"]
        archive = staging_root / "archives" / f"{logical_id}.zip"
        extracted = staging_root / "extracted" / logical_id
        archive.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        distribution = artifact["distribution_zip"]
        async with semaphore:
            await fetcher.fetch(
                url=distribution["url"],
                destination=archive,
                expected_size=distribution["size"],
                expected_sha256=distribution["sha256"],
            )
        safely_extract_verified_zip(
            archive,
            extracted,
            expected_files=_expected_file_map(artifact),
        )

    await asyncio.gather(
        *(verify(artifact) for manifest in manifests for artifact in manifest["artifacts"])
    )


def _verify_sources(source_manifest: dict[str, Any], repository_root: Path) -> None:
    source_paths: list[str] = []
    for artifact in source_manifest["artifacts"]:
        for source in artifact["source_paths"]:
            relative = source["path"]
            path = repository_root / relative
            if path.is_symlink() or not path.is_file() or sha256_file(path) != source["sha256"]:
                raise ManifestError("bundled_source_drift")
            source_paths.append(relative)
    git_directory = repository_root / ".git"
    if git_directory.exists():
        result = subprocess.run(
            ["git", "status", "--porcelain=v1", "--", *source_paths],
            cwd=repository_root,
            check=False,
            capture_output=True,
            text=False,
        )
        if result.returncode != 0 or result.stdout:
            raise ManifestError("bundled_source_not_clean")


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(
        path,
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_manifest(path: Path, value: dict[str, Any]) -> None:
    atomic_write_json(
        path,
        value,
        label="release artifact manifest",
        fsync_directory=_fsync_directory,
    )


async def lock_release(
    *,
    runtime_profile_path: Path,
    baselines_root: Path,
    url_map_path: Path,
    runtime_output: Path,
    model_output: Path,
    source_output: Path,
    repository_root: Path | None = None,
    fetcher: ArchiveFetcher | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    root = (repository_root or runtime_profile_path.resolve().parents[1]).resolve()
    try:
        profile = load_runtime_profile(runtime_profile_path, project_root=root)
    except ValueError as error:
        raise ManifestError("runtime_profile_invalid") from error
    url_map = _load_url_map(url_map_path)
    runtime_manifest, model_manifest, source_manifest = _build_release_manifests(
        profile=profile,
        baselines_root=baselines_root,
        url_map=url_map,
    )
    _verify_sources(source_manifest, root)
    staging = Path(tempfile.mkdtemp(prefix="meeting-copilot-release-lock-"))
    try:
        await _verify_distributions(
            (runtime_manifest, model_manifest),
            fetcher=fetcher or HTTPSArchiveFetcher(),
            staging_root=staging,
        )
        _write_manifest(runtime_output, runtime_manifest)
        _write_manifest(model_output, model_manifest)
        _write_manifest(source_output, source_manifest)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return runtime_manifest, model_manifest, source_manifest


def verify_installed_artifact_set(
    manifest: dict[str, Any],
    root: Path,
    *,
    expected_type: Literal["model_data", "runtime_code"],
) -> VerifiedArtifactSet:
    validated = validate_release_manifest(manifest, expected_type=expected_type)
    canonical_root = root.resolve(strict=True)
    verified: list[VerifiedArtifact] = []
    expected_paths: set[Path] = set()
    for artifact in validated["artifacts"]:
        artifact_root = canonical_root.joinpath(*PurePosixPath(artifact["destination"]).parts)
        resolved_artifact_root = artifact_root.resolve(strict=True)
        resolved_artifact_root.relative_to(canonical_root)
        files: list[VerifiedFile] = []
        for file in artifact["files"]:
            path = resolved_artifact_root.joinpath(*PurePosixPath(file["path"]).parts)
            if (
                path.is_symlink()
                or not path.is_file()
                or path.stat().st_size != file["size"]
                or sha256_file(path) != file["sha256"]
            ):
                raise ManifestError("installed_artifact_invalid")
            resolved = path.resolve(strict=True)
            resolved.relative_to(resolved_artifact_root)
            expected_paths.add(resolved)
            files.append(
                VerifiedFile(
                    path=resolved,
                    size=file["size"],
                    sha256=file["sha256"],
                    runtime_roles=tuple(file["runtime_roles"]),
                )
            )
        verified.append(
            VerifiedArtifact(
                logical_id=artifact["logical_artifact_id"],
                provider_roles=tuple(artifact["provider_roles"]),
                root=resolved_artifact_root,
                files=tuple(files),
            )
        )
    actual_paths: set[Path] = set()
    for path in canonical_root.rglob("*"):
        if path.is_symlink():
            raise ManifestError("installed_artifact_set_mismatch")
        if path.is_file():
            actual_paths.add(path.resolve(strict=True))
    if actual_paths != expected_paths:
        raise ManifestError("installed_artifact_set_mismatch")
    return VerifiedArtifactSet(
        runtime_profile_sha256=validated["runtime_profile_sha256"],
        root=canonical_root,
        artifacts=tuple(verified),
    )


def verify_installed_model_set(
    manifest: dict[str, Any],
    root: Path,
) -> VerifiedArtifactSet:
    return verify_installed_artifact_set(manifest, root, expected_type="model_data")


def verify_bundled_runtime_set(
    manifest: dict[str, Any],
    root: Path,
) -> VerifiedArtifactSet:
    return verify_installed_artifact_set(manifest, root, expected_type="runtime_code")


async def materialize_runtime(
    *,
    runtime_manifest_path: Path,
    source_manifest_path: Path,
    destination: Path,
    repository_root: Path,
    fetcher: ArchiveFetcher | None = None,
) -> None:
    runtime_manifest = load_release_manifest(
        runtime_manifest_path,
        expected_type="runtime_code",
    )
    source_manifest = load_release_manifest(
        source_manifest_path,
        expected_type="bundled_project_source",
    )
    if runtime_manifest["runtime_profile_sha256"] != source_manifest["runtime_profile_sha256"]:
        raise ManifestError("runtime_profile_hash_mismatch")
    _verify_sources(source_manifest, repository_root)
    if destination.exists():
        raise ManifestError("artifact_destination_exists")
    destination.mkdir(mode=0o700, parents=True)
    downloads = destination / ".downloads"
    try:
        await _verify_distributions(
            (runtime_manifest,),
            fetcher=fetcher or HTTPSArchiveFetcher(),
            staging_root=downloads,
        )
        for artifact in runtime_manifest["artifacts"]:
            source = downloads / "extracted" / artifact["logical_artifact_id"]
            target = destination.joinpath(*PurePosixPath(artifact["destination"]).parts)
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.rename(source, target)
        shutil.rmtree(downloads)
        verify_bundled_runtime_set(runtime_manifest, destination)
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise


def _write_blocked_record(directory: Path, code: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    _write_manifest(
        directory / "artifact-distribution.json",
        {
            "schema_version": 1,
            "status": "blocked",
            "error_code": code,
        },
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="copilot-model-manifest")
    subparsers = parser.add_subparsers(dest="command", required=True)
    lock = subparsers.add_parser("lock-release")
    lock.add_argument("--runtime-profile", type=Path, required=True)
    lock.add_argument("--baselines", type=Path, required=True)
    lock.add_argument("--url-map", type=Path, required=True)
    lock.add_argument("--runtime-output", type=Path, required=True)
    lock.add_argument("--model-output", type=Path, required=True)
    lock.add_argument("--source-output", type=Path, required=True)
    lock.add_argument("--repository-root", type=Path, default=Path.cwd())
    verify = subparsers.add_parser("verify-release-set")
    verify.add_argument("--runtime-profile", type=Path, required=True)
    verify.add_argument("--runtime-manifest", type=Path, required=True)
    verify.add_argument("--model-manifest", type=Path, required=True)
    verify.add_argument("--source-manifest", type=Path, required=True)
    verify.add_argument("--repository-root", type=Path, default=Path.cwd())
    materialize = subparsers.add_parser("materialize-runtime")
    materialize.add_argument("--runtime-manifest", type=Path, required=True)
    materialize.add_argument("--source-manifest", type=Path, required=True)
    materialize.add_argument("--destination", type=Path, required=True)
    materialize.add_argument("--repository-root", type=Path, default=Path.cwd())
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        if arguments.command == "lock-release":
            asyncio.run(
                lock_release(
                    runtime_profile_path=arguments.runtime_profile,
                    baselines_root=arguments.baselines,
                    url_map_path=arguments.url_map,
                    runtime_output=arguments.runtime_output,
                    model_output=arguments.model_output,
                    source_output=arguments.source_output,
                    repository_root=arguments.repository_root,
                )
            )
        elif arguments.command == "verify-release-set":
            profile = load_runtime_profile(
                arguments.runtime_profile,
                project_root=arguments.repository_root,
            )
            validate_release_set(
                runtime_manifest=load_release_manifest(arguments.runtime_manifest),
                model_manifest=load_release_manifest(arguments.model_manifest),
                source_manifest=load_release_manifest(arguments.source_manifest),
                runtime_profile_sha256=profile.identity_sha256,
            )
        else:
            asyncio.run(
                materialize_runtime(
                    runtime_manifest_path=arguments.runtime_manifest,
                    source_manifest_path=arguments.source_manifest,
                    destination=arguments.destination,
                    repository_root=arguments.repository_root.resolve(),
                )
            )
    except ManifestError as error:
        if error.code in {"blocked_artifact_distribution", "artifact_distribution_mismatch"}:
            output = getattr(
                arguments,
                "runtime_output",
                Path("packaging/runtime-artifacts.lock.json"),
            )
            _write_blocked_record(Path(output).parent / "blocked", "blocked_artifact_distribution")
        return 2
    except (OSError, ValueError):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "ArchiveFetcher",
    "HTTPSArchiveFetcher",
    "ManifestError",
    "ProviderRole",
    "VerifiedArtifact",
    "VerifiedArtifactSet",
    "VerifiedFile",
    "load_release_manifest",
    "lock_release",
    "materialize_runtime",
    "safely_extract_verified_zip",
    "sha256_file",
    "validate_release_manifest",
    "validate_release_set",
    "verify_bundled_runtime_set",
    "verify_installed_artifact_set",
    "verify_installed_model_set",
]
