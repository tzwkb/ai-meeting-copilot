from __future__ import annotations

import hashlib
import os
import re
import shutil
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from copilot_service.bench.artifacts import validate_selected_artifact
from copilot_service.bench.trusted_artifacts import TrustedArtifactInput, bind_trusted_inventory


_NATIVE = re.compile(r"(?:\.dylib|\.so(?:\.\d+)*|\.pyd|\.dll)$", re.IGNORECASE)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_MACHO_MAGICS = {
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
    b"\xca\xfe\xba\xbf",
    b"\xbf\xba\xfe\xca",
}


@dataclass(frozen=True, slots=True)
class LicenseRecord:
    identifier: str
    text_sha256: str
    url: str

    def as_json(self) -> dict[str, str]:
        if not self.identifier or not _SHA256.fullmatch(self.text_sha256):
            raise ValueError("runtime license metadata is incomplete")
        if not self.url.startswith("https://"):
            raise ValueError("runtime license URL must use HTTPS")
        return {"id": self.identifier, "text_sha256": self.text_sha256, "url": self.url}


@dataclass(frozen=True, slots=True)
class MachOAudit:
    path: str
    architecture: str
    minos: str
    sha256: str


@dataclass(frozen=True, slots=True)
class RuntimeDistribution:
    distribution_name: str
    distribution_version: str
    logical_artifact_id: str
    source_revision: str
    export_recipe_sha256: str
    archive_path: Path
    extracted_root: Path
    license: LicenseRecord
    wheel_sha256: tuple[str, ...]
    macho_audits: tuple[MachOAudit, ...]


def build_vector_store_artifact(
    *,
    provider: str,
    repository_root: Path,
    candidate_root: Path,
    source_revision: str,
    adapter_source_paths: tuple[str, ...],
    project_license: LicenseRecord,
    runtime_distributions: tuple[RuntimeDistribution, ...],
    lock_path: Path,
) -> tuple[dict[str, Any], dict[str, TrustedArtifactInput]]:
    if provider not in {"qdrant_local", "qdrant_edge"}:
        raise ValueError("unsupported vector store provider")
    if not runtime_distributions:
        raise ValueError("VectorStore artifact requires locked runtime distributions")
    locked_wheels = _locked_wheels(lock_path)
    for distribution in runtime_distributions:
        _verify_locked_distribution(distribution, locked_wheels)
    component_id = f"vector-store-{provider}-source"
    source_files = _source_files(repository_root, adapter_source_paths)
    source_root = _stage_source_tree(
        repository_root, candidate_root / component_id, adapter_source_paths
    )
    artifacts: list[dict[str, Any]] = [
        {
            "provenance_type": "bundled_project_source",
            "logical_component_id": component_id,
            "source_revision": _immutable_revision(source_revision),
            "source_paths": source_files,
            "license": project_license.as_json(),
        }
    ]
    selected_members: list[dict[str, Any]] = [
        {
            "path": item["path"],
            "sha256": item["sha256"],
            "provenance_type": "bundled_project_source",
            "artifact_id": component_id,
        }
        for item in source_files
    ]
    inputs: dict[str, TrustedArtifactInput] = {
        component_id: TrustedArtifactInput(archive_path=None, extracted_root=source_root)
    }
    for distribution in runtime_distributions:
        entry, members = _runtime_entry(distribution)
        artifacts.append(entry)
        selected_members.extend(members)
        inputs[distribution.logical_artifact_id] = TrustedArtifactInput(
            archive_path=distribution.archive_path,
            extracted_root=distribution.extracted_root,
        )
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "artifacts": artifacts,
        "selected_members": selected_members,
    }
    bound = bind_trusted_inventory(manifest, inputs)
    validate_selected_artifact(bound)
    if any(entry["provenance_type"] == "model_data" for entry in bound["artifacts"]):
        raise ValueError("VectorStore artifact cannot contain model data")
    return bound, inputs


def _runtime_entry(
    distribution: RuntimeDistribution,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not distribution.logical_artifact_id:
        raise ValueError("runtime artifact ID is required")
    revision = _immutable_revision(distribution.source_revision)
    if not _SHA256.fullmatch(distribution.export_recipe_sha256):
        raise ValueError("runtime export recipe hash must be SHA-256")
    archive_size = _regular_size(distribution.archive_path)
    archive_hash = _sha256_file(distribution.archive_path)
    if distribution.wheel_sha256 != (archive_hash,):
        raise ValueError("runtime archive must be the exact selected locked wheel")
    files = _tree_files(distribution.extracted_root)
    audits = {audit.path: audit for audit in distribution.macho_audits}
    native_paths = {
        str(item["path"])
        for item in files
        if _NATIVE.search(str(item["path"]))
        or _has_macho_magic(distribution.extracted_root / str(item["path"]))
    }
    if set(audits) != native_paths:
        raise ValueError("native runtime files require exact Mach-O audit coverage")
    for path in sorted(native_paths):
        audit = audits[path]
        file_hash = next(item["sha256"] for item in files if item["path"] == path)
        if audit.architecture != "arm64" or audit.sha256 != file_hash:
            raise ValueError("runtime Mach-O audit architecture or hash mismatch")
        if _version_tuple(audit.minos) > (14, 2):
            raise ValueError("runtime Mach-O deployment target exceeds macOS 14.2")
    if not distribution.wheel_sha256:
        raise ValueError("runtime artifact requires locked wheel hashes")
    for wheel_hash in distribution.wheel_sha256:
        if not _SHA256.fullmatch(wheel_hash):
            raise ValueError("runtime wheel hash must be SHA-256")
    entry = {
        "provenance_type": "runtime_code",
        "logical_artifact_id": distribution.logical_artifact_id,
        "source_revision": revision,
        "export_recipe_sha256": distribution.export_recipe_sha256,
        "distribution_zip": {"size": archive_size, "sha256": archive_hash},
        "files": files,
        "wheel_sha256": list(distribution.wheel_sha256),
        "license": distribution.license.as_json(),
    }
    members = [
        {
            **item,
            "provenance_type": "runtime_code",
            "artifact_id": distribution.logical_artifact_id,
            "distribution_zip_sha256": archive_hash,
        }
        for item in files
    ]
    return entry, members


def _source_files(root: Path, relative_paths: tuple[str, ...]) -> list[dict[str, str]]:
    if not relative_paths or len(set(relative_paths)) != len(relative_paths):
        raise ValueError("bundled source paths must be non-empty and unique")
    result: list[dict[str, str]] = []
    for relative in sorted(relative_paths):
        if relative.startswith("/") or "\\" in relative or ".." in Path(relative).parts:
            raise ValueError("bundled source path must be repository-relative")
        path = root / relative
        if path.is_symlink() or not path.is_file():
            raise ValueError("bundled source path is missing or unsafe")
        result.append({"path": relative, "sha256": _sha256_file(path)})
    return result


def _stage_source_tree(
    repository_root: Path, destination: Path, relative_paths: tuple[str, ...]
) -> Path:
    if destination.exists():
        raise FileExistsError("bundled source staging destination already exists")
    destination.mkdir(parents=True, mode=0o700)
    try:
        for relative in sorted(relative_paths):
            source = repository_root / relative
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.open("rb") as reader, target.open("xb") as writer:
                shutil.copyfileobj(reader, writer, length=1024 * 1024)
                writer.flush()
                os.fsync(writer.fileno())
        descriptor = os.open(destination, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    return destination


def _tree_files(root: Path) -> list[dict[str, object]]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("runtime extraction root is missing or unsafe")
    result: list[dict[str, object]] = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("runtime extraction cannot contain symlinks")
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        result.append(
            {"path": relative, "size": path.stat().st_size, "sha256": _sha256_file(path)}
        )
    if not result:
        raise ValueError("runtime extraction cannot be empty")
    return result


def _regular_size(path: Path) -> int:
    metadata = path.lstat()
    if path.is_symlink() or not path.is_file() or metadata.st_size <= 0:
        raise ValueError("runtime distribution archive is missing or unsafe")
    return metadata.st_size


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        while block := os.read(descriptor, 1024 * 1024):
            digest.update(block)
    finally:
        os.close(descriptor)
    return digest.hexdigest()


def _has_macho_magic(path: Path) -> bool:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        return os.read(descriptor, 4) in _MACHO_MAGICS
    finally:
        os.close(descriptor)


def _immutable_revision(value: str) -> str:
    if not value or value.casefold() in {"main", "master", "latest"}:
        raise ValueError("immutable runtime revision is required")
    return value


def _version_tuple(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d+)\.(\d+)(?:\.\d+)?", value)
    if match is None:
        raise ValueError("invalid Mach-O minos value")
    return int(match.group(1)), int(match.group(2))


def _locked_wheels(lock_path: Path) -> dict[tuple[str, str], dict[str, str]]:
    try:
        value = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise ValueError("runtime dependency lock is unavailable or invalid") from error
    packages = value.get("package")
    if not isinstance(packages, list):
        raise ValueError("runtime dependency lock has no package inventory")
    result: dict[tuple[str, str], dict[str, str]] = {}
    for package in packages:
        if not isinstance(package, dict):
            continue
        name = package.get("name")
        version = package.get("version")
        wheels = package.get("wheels", [])
        if not isinstance(name, str) or not isinstance(version, str) or not isinstance(wheels, list):
            continue
        locked = result.setdefault((_normalized_distribution_name(name), version), {})
        for wheel in wheels:
            if not isinstance(wheel, dict):
                continue
            digest = wheel.get("hash")
            url = wheel.get("url")
            if (
                isinstance(digest, str)
                and digest.startswith("sha256:")
                and _SHA256.fullmatch(digest.removeprefix("sha256:"))
                and isinstance(url, str)
                and url.startswith("https://")
            ):
                locked[digest.removeprefix("sha256:")] = url
    return result


def _verify_locked_distribution(
    distribution: RuntimeDistribution,
    locked_wheels: dict[tuple[str, str], dict[str, str]],
) -> None:
    if not distribution.distribution_name or not distribution.distribution_version:
        raise ValueError("runtime distribution name and version are required")
    if distribution.source_revision.casefold() in {"main", "master", "latest"}:
        raise ValueError("immutable runtime revision is required")
    if len(distribution.wheel_sha256) != 1:
        raise ValueError("runtime artifact requires exactly one selected wheel hash")
    key = (
        _normalized_distribution_name(distribution.distribution_name),
        distribution.distribution_version,
    )
    locked = locked_wheels.get(key)
    wheel_hash = distribution.wheel_sha256[0]
    if locked is None or wheel_hash not in locked:
        raise ValueError("runtime distribution cannot be traced to the dependency lock")
    filename = Path(urlsplit(locked[wheel_hash]).path).name.casefold()
    if not filename.endswith(".whl") or not (
        "-any.whl" in filename
        or "arm64.whl" in filename
        or "universal2.whl" in filename
    ):
        raise ValueError("runtime wheel is not compatible with macOS arm64")


def _normalized_distribution_name(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).casefold()
