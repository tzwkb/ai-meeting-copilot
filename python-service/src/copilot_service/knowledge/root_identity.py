import hashlib
import json
import os
import re
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal
from uuid import UUID


_SHA256 = re.compile(r"[0-9a-f]{64}")
IdentityKind = Literal["document_identifier", "launch_fallback"]


class RootIdentityConflict(ValueError):
    pass


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _canonical_root_path(path: Path) -> str:
    resolved = path.resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError("knowledge root must be a directory")
    return unicodedata.normalize("NFC", resolved.as_posix())


def canonical_path_sha256(path: Path) -> str:
    return _digest(_canonical_root_path(path))


@dataclass(frozen=True, slots=True)
class KnowledgeRootIdentityV1:
    schema_version: int
    root_uuid: UUID
    volume_uuid: str | None
    identity_kind: IdentityKind
    identity_proof_sha256: str
    canonical_path_sha256: str

    def __post_init__(self) -> None:
        if not isinstance(self.root_uuid, UUID):
            raise ValueError("root UUID must be a UUID")
        if self.schema_version != 1 or isinstance(self.schema_version, bool):
            raise ValueError("unsupported root identity schema version")
        if self.identity_kind not in {"document_identifier", "launch_fallback"}:
            raise ValueError("unsupported identity_kind")
        if self.volume_uuid is not None and (
            not isinstance(self.volume_uuid, str) or not self.volume_uuid
        ):
            raise ValueError("volume UUID must be a non-empty string or null")
        if self.identity_kind == "document_identifier" and not self.volume_uuid:
            raise ValueError("document_identifier requires volume_uuid")
        if self.identity_kind == "launch_fallback" and self.volume_uuid is not None:
            raise ValueError("launch_fallback cannot persist volume_uuid identity")
        for label, value in (
            ("identity proof", self.identity_proof_sha256),
            ("canonical path", self.canonical_path_sha256),
        ):
            if not isinstance(value, str) or _SHA256.fullmatch(value) is None:
                raise ValueError(f"{label} hash must be SHA-256")

    @classmethod
    def from_json(cls, value: object) -> "KnowledgeRootIdentityV1":
        required = {
            "schema_version",
            "root_uuid",
            "volume_uuid",
            "identity_kind",
            "identity_proof_sha256",
            "canonical_path_sha256",
        }
        if not isinstance(value, dict) or set(value) != required:
            raise ValueError("root identity has unknown or missing fields")
        if not isinstance(value["root_uuid"], str):
            raise ValueError("root UUID must be a string")
        return cls(
            schema_version=value["schema_version"],
            root_uuid=UUID(value["root_uuid"]),
            volume_uuid=value["volume_uuid"],
            identity_kind=value["identity_kind"],
            identity_proof_sha256=value["identity_proof_sha256"],
            canonical_path_sha256=value["canonical_path_sha256"],
        )

    def to_json(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "root_uuid": str(self.root_uuid),
            "volume_uuid": self.volume_uuid,
            "identity_kind": self.identity_kind,
            "identity_proof_sha256": self.identity_proof_sha256,
            "canonical_path_sha256": self.canonical_path_sha256,
        }


@dataclass(frozen=True, slots=True)
class RootIdentityAcceptance:
    accepted: bool
    preexisting: bool
    root_uuid: UUID
    warning: str | None


def _atomic_write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        parent_descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(parent_descriptor)
        finally:
            os.close(parent_descriptor)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


class KnowledgeRootIdentityRegistry:
    def __init__(self, path: Path) -> None:
        self._path = path

    def _load(self) -> list[KnowledgeRootIdentityV1]:
        if not self._path.exists():
            return []
        try:
            value = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise RootIdentityConflict("root_identity_conflict: registry is invalid") from error
        if not isinstance(value, dict) or set(value) != {"schema_version", "roots"}:
            raise RootIdentityConflict("root_identity_conflict: registry is invalid")
        if value["schema_version"] != 1 or not isinstance(value["roots"], list):
            raise RootIdentityConflict("root_identity_conflict: registry is invalid")
        try:
            entries = [
                KnowledgeRootIdentityV1.from_json(item) for item in value["roots"]
            ]
        except (TypeError, ValueError) as error:
            raise RootIdentityConflict(
                "root_identity_conflict: registry is invalid"
            ) from error
        uuids = {entry.root_uuid for entry in entries}
        proofs = {
            (entry.identity_kind, entry.identity_proof_sha256) for entry in entries
        }
        if len(uuids) != len(entries) or len(proofs) != len(entries):
            raise RootIdentityConflict("root_identity_conflict: registry has duplicate roots")
        return entries

    def accept(
        self, identity: KnowledgeRootIdentityV1, canonical_root: Path
    ) -> RootIdentityAcceptance:
        actual_path_hash = canonical_path_sha256(canonical_root)
        if identity.canonical_path_sha256 != actual_path_hash:
            raise RootIdentityConflict("root_identity_conflict: canonical path hash mismatch")
        entries = self._load()
        matching_uuid = next(
            (entry for entry in entries if entry.root_uuid == identity.root_uuid), None
        )
        if matching_uuid is not None and (
            matching_uuid.identity_kind != identity.identity_kind
            or matching_uuid.identity_proof_sha256 != identity.identity_proof_sha256
            or matching_uuid.volume_uuid != identity.volume_uuid
        ):
            raise RootIdentityConflict("root_identity_conflict: UUID identity proof changed")
        conflicting_proof = next(
            (
                entry
                for entry in entries
                if entry.root_uuid != identity.root_uuid
                and entry.identity_kind == identity.identity_kind
                and entry.identity_proof_sha256 == identity.identity_proof_sha256
            ),
            None,
        )
        if conflicting_proof is not None:
            raise RootIdentityConflict("root_identity_conflict: identity proof has another UUID")
        preexisting = matching_uuid is not None
        if matching_uuid is None:
            entries.append(identity)
        elif matching_uuid != identity:
            entries[entries.index(matching_uuid)] = identity
        _atomic_write_json(
            self._path,
            {
                "schema_version": 1,
                "roots": [
                    entry.to_json()
                    for entry in sorted(entries, key=lambda item: str(item.root_uuid))
                ],
            },
        )
        return RootIdentityAcceptance(
            accepted=True,
            preexisting=preexisting,
            root_uuid=identity.root_uuid,
            warning=(
                "root_identity_not_persistent"
                if identity.identity_kind == "launch_fallback"
                else None
            ),
        )


@dataclass(frozen=True, slots=True)
class CanonicalRelativePath:
    value: str

    def __post_init__(self) -> None:
        if not self.value or "\\" in self.value or "\x00" in self.value:
            raise ValueError("canonical relative path is invalid")
        path = PurePosixPath(self.value)
        if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
            raise ValueError("canonical relative path is invalid")
        normalized = "/".join(unicodedata.normalize("NFC", part) for part in path.parts)
        if normalized != self.value:
            raise ValueError("canonical relative path must already be NFC")

    @classmethod
    def from_path(cls, path: Path, root: Path) -> "CanonicalRelativePath":
        root_resolved = root.resolve(strict=True)
        path_absolute = path.absolute()
        try:
            relative_input = path_absolute.relative_to(root.absolute())
        except ValueError:
            relative_input = None
        if relative_input is not None:
            cursor = root.absolute()
            for component in relative_input.parts:
                cursor /= component
                if cursor.is_symlink():
                    raise ValueError("canonical relative path cannot traverse a symlink")
        resolved = path.resolve(strict=True)
        try:
            relative = resolved.relative_to(root_resolved)
        except ValueError as error:
            raise ValueError("canonical relative path must remain beneath verified root") from error
        if resolved.is_symlink() or path.is_symlink():
            raise ValueError("canonical relative path cannot traverse a symlink")
        components = tuple(unicodedata.normalize("NFC", part) for part in relative.parts)
        if not components:
            raise ValueError("canonical relative path cannot name the root")
        return cls(PurePosixPath(*components).as_posix())


def canonical_relative_paths(
    root: Path, paths: list[Path] | tuple[Path, ...]
) -> dict[Path, CanonicalRelativePath]:
    result: dict[Path, CanonicalRelativePath] = {}
    owners: dict[str, Path] = {}
    for path in paths:
        canonical = CanonicalRelativePath.from_path(path, root)
        prior = owners.setdefault(canonical.value, path)
        if prior != path:
            raise ValueError("canonical relative path normalization collision")
        result[path] = canonical
    return result
