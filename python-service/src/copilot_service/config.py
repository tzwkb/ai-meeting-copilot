from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from copilot_service.bench.artifacts import artifact_manifest_sha256
from copilot_service.bench.json_safety import strict_json_dumps, strict_json_loads
from copilot_service.bench.report import compute_baseline_sha256, validate_decision
from copilot_service.bench.schema_validation import validate_config_document
from copilot_service.domain.models import ConfigureRuntimeCommand, RecoverableMeeting
from copilot_service.knowledge.exclusions import ExclusionRules
from copilot_service.knowledge.root_identity import canonical_path_sha256
from copilot_service.knowledge.root_identity import (
    KnowledgeRootIdentityRegistry,
    KnowledgeRootIdentityV1,
    RootIdentityConflict,
)
from copilot_service.models.paths import (
    ModelPathError,
    require_application_support_model_root,
)
from copilot_service.storage.meeting_markdown import (
    MarkdownStateError,
    RecoveredMeeting,
    meeting_id_from_markdown,
    parse_meeting_markdown,
    resolve_continuation_chain,
)


_STAGES = ("asr", "retrieval", "vector-store")
_BASELINE_FILES = {
    "environment.json",
    "metrics.json",
    "gate.json",
    "selected-artifact.json",
}
_SHA256 = re.compile(r"[0-9a-f]{64}")
_BASELINE_ID = re.compile(r"[0-9a-f]{12}")
_IMMUTABLE_REVISION_DENYLIST = {"main", "master", "latest"}


class RuntimeProfileError(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class RuntimeConfigurationError(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class _FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AsrRuntimeProfile(_FrozenModel):
    provider: str
    model_id: str
    revision: str
    runtime_variant: str
    first_usable_partial_p95_ms: float | None = Field(
        default=None,
        ge=0,
        allow_inf_nan=False,
    )
    endpoint_silence_ms: int = Field(ge=0, strict=True)
    minimum_speech_ms: int = Field(ge=0, strict=True)
    confidence_threshold: float = Field(ge=0, le=1, allow_inf_nan=False)
    reset_policy: str

    @field_validator("provider", "model_id", "runtime_variant", "reset_policy")
    @classmethod
    def validate_nonempty(cls, value: str) -> str:
        if not value:
            raise ValueError("profile string must not be empty")
        return value

    @field_validator("revision")
    @classmethod
    def validate_revision(cls, value: str) -> str:
        if not value or value.casefold() in _IMMUTABLE_REVISION_DENYLIST:
            raise ValueError("ASR revision must be immutable")
        return value


class EmbeddingRuntimeProfile(_FrozenModel):
    provider: str
    model_id: str
    revision: str
    dense_dimension: int = Field(gt=0, strict=True)
    tokenizer_revision: str
    document_normalization_schema_id: Literal["normalized-document-v1"]
    chunk_schema_id: str
    sparse_encoder: str
    sparse_schema_version: int = Field(gt=0, strict=True)
    evidence_threshold: float = Field(ge=0, le=1, allow_inf_nan=False)

    @field_validator("provider", "model_id", "chunk_schema_id", "sparse_encoder")
    @classmethod
    def validate_nonempty(cls, value: str) -> str:
        if not value:
            raise ValueError("profile string must not be empty")
        return value

    @field_validator("revision", "tokenizer_revision")
    @classmethod
    def validate_revision(cls, value: str) -> str:
        if not value or value.casefold() in _IMMUTABLE_REVISION_DENYLIST:
            raise ValueError("embedding revisions must be immutable")
        return value


class VectorStoreRuntimeProfile(_FrozenModel):
    provider: Literal["qdrant-client-local", "qdrant-edge-py"]
    index_schema_version: int = Field(gt=0, strict=True)


class StageHashes(_FrozenModel):
    asr: str
    retrieval: str
    vector_store: str = Field(alias="vector-store", serialization_alias="vector-store")

    @field_validator("asr", "retrieval", "vector_store")
    @classmethod
    def validate_hash(cls, value: str) -> str:
        if _SHA256.fullmatch(value) is None:
            raise ValueError("profile hash must be SHA-256")
        return value


class StageBaselineIds(_FrozenModel):
    asr: str
    retrieval: str
    vector_store: str = Field(alias="vector-store", serialization_alias="vector-store")

    @field_validator("asr", "retrieval", "vector_store")
    @classmethod
    def validate_baseline_id(cls, value: str) -> str:
        if _BASELINE_ID.fullmatch(value) is None:
            raise ValueError("invalid baseline ID")
        return value


class RuntimeComponentProfile(_FrozenModel):
    schema_version: Literal[1]
    protocol_version: Literal[1]
    asr: AsrRuntimeProfile
    embedding: EmbeddingRuntimeProfile
    vector_store: VectorStoreRuntimeProfile

    @property
    def identity_sha256(self) -> str:
        encoded = strict_json_dumps(self.model_dump(mode="json", by_alias=True))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class RuntimeProfile(RuntimeComponentProfile):
    baseline_ids: StageBaselineIds
    selected_artifact_sha256: StageHashes
    trusted_inventory_sha256: StageHashes

    @model_validator(mode="after")
    def require_measured_asr_latency(self) -> RuntimeProfile:
        if self.asr.first_usable_partial_p95_ms is None:
            raise ValueError("final runtime profile requires measured ASR latency")
        return self


class QualityCalibration(_FrozenModel):
    schema_version: Literal[1]
    validation_status: Literal["final_validated", "provisional_unvalidated"]
    comparator_version: str
    material_change_threshold: float = Field(
        ge=0,
        le=1,
        allow_inf_nan=False,
        strict=True,
    )

    @field_validator("comparator_version")
    @classmethod
    def validate_comparator_version(cls, value: str) -> str:
        if not value or len(value) > 512 or ":" not in value or "@" not in value:
            raise ValueError("quality comparator version must be immutable and provider-bound")
        return value


def _validate_repository_relative_path(value: str) -> str:
    if not value or value.startswith("/") or "\\" in value:
        raise ValueError("debug artifact path must be repository-relative")
    path = PurePosixPath(value)
    if str(path) != value or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError("debug artifact path must be repository-relative")
    return value


class DebugSourceManifest(_FrozenModel):
    path: str
    sha256: str

    @field_validator("path")
    @classmethod
    def validate_relative_path(cls, value: str) -> str:
        return _validate_repository_relative_path(value)

    @field_validator("sha256")
    @classmethod
    def validate_sha256(cls, value: str) -> str:
        if _SHA256.fullmatch(value) is None:
            raise ValueError("debug manifest hash must be SHA-256")
        return value


class DebugRuntimeManifest(DebugSourceManifest):
    source_revision: str

    @field_validator("source_revision")
    @classmethod
    def validate_source_revision(cls, value: str) -> str:
        if re.fullmatch(r"[0-9a-f]{40,64}", value) is None:
            raise ValueError("debug runtime revision must be immutable")
        return value


class DebugSourceArtifacts(_FrozenModel):
    asr_model_manifest: DebugSourceManifest
    asr_runtime_manifest: DebugRuntimeManifest
    embedding_model_manifest: DebugSourceManifest


class DebugRuntimeProfileDocument(_FrozenModel):
    schema_version: Literal[1]
    validation_status: Literal["provisional_unvalidated"]
    usage_scope: Literal["debug_source_only"]
    profile: RuntimeComponentProfile
    artifacts: DebugSourceArtifacts


@dataclass(frozen=True, slots=True)
class DebugRuntimeProfileSelection:
    validation_status: Literal["provisional_unvalidated"]
    usage_scope: Literal["debug_source_only"]
    profile: RuntimeComponentProfile
    artifacts: DebugSourceArtifacts
    repository_root: Path


@dataclass(frozen=True, slots=True)
class LLMRuntimeSettings:
    provider_id: str
    base_url: str
    model_id: str
    context_window_tokens: int
    connect_timeout_ms: int
    total_timeout_ms: int
    credential_reference_id: str


@dataclass(frozen=True, slots=True)
class RuntimeConfiguration:
    revision: int
    profile: RuntimeComponentProfile
    knowledge_root: Path
    knowledge_root_identity: KnowledgeRootIdentityV1
    meeting_output_root: Path
    model_root: Path
    llm: LLMRuntimeSettings
    adaptive_quality_enabled: bool
    index_exclusions: ExclusionRules


@dataclass(frozen=True, slots=True)
class RecoveryEntry:
    path: Path
    meeting: RecoverableMeeting


def _load_json_object(path: Path) -> dict[str, Any]:
    try:
        value = strict_json_loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise RuntimeProfileError("runtime_profile_unavailable") from error
    if not isinstance(value, dict):
        raise RuntimeProfileError("runtime_profile_invalid")
    return value


def _stage_value(mapping: StageHashes | StageBaselineIds, stage: str) -> str:
    return {
        "asr": mapping.asr,
        "retrieval": mapping.retrieval,
        "vector-store": mapping.vector_store,
    }[stage]


def _selected_configuration(profile: RuntimeProfile, stage: str) -> dict[str, Any]:
    model: BaseModel = {
        "asr": profile.asr,
        "retrieval": profile.embedding,
        "vector-store": profile.vector_store,
    }[stage]
    return model.model_dump(mode="json")


def _verify_profile_provenance(profile: RuntimeProfile, project_root: Path) -> None:
    decisions_root = project_root / "config" / "decisions"
    if not decisions_root.is_dir():
        raise RuntimeProfileError("runtime_profile_not_finalized")
    expected_names = {f"{stage}.json" for stage in _STAGES}
    decision_paths = tuple(decisions_root.iterdir())
    if {path.name for path in decision_paths} != expected_names or any(
        path.is_symlink() or not path.is_file() for path in decision_paths
    ):
        raise RuntimeProfileError("runtime_profile_not_finalized")

    for stage in _STAGES:
        decision = _load_json_object(decisions_root / f"{stage}.json")
        try:
            validate_decision(decision)
        except ValueError as error:
            raise RuntimeProfileError("runtime_profile_decision_invalid") from error
        if (
            decision.get("stage") != stage
            or decision.get("status") != "selected"
            or decision.get("winner") is None
        ):
            raise RuntimeProfileError("runtime_profile_stage_blocked")
        if decision.get("selected_configuration") != _selected_configuration(profile, stage):
            raise RuntimeProfileError("runtime_profile_configuration_mismatch")
        if decision.get("baseline_id") != _stage_value(profile.baseline_ids, stage):
            raise RuntimeProfileError("runtime_profile_hash_mismatch")
        if decision.get("selected_artifact_sha256") != _stage_value(
            profile.selected_artifact_sha256, stage
        ):
            raise RuntimeProfileError("runtime_profile_hash_mismatch")
        if decision.get("trusted_inventory_sha256") != _stage_value(
            profile.trusted_inventory_sha256, stage
        ):
            raise RuntimeProfileError("runtime_profile_hash_mismatch")

        baseline = project_root / "benchmarks" / "baselines" / decision["baseline_id"]
        if not baseline.is_dir() or baseline.is_symlink():
            raise RuntimeProfileError("runtime_profile_baseline_invalid")
        baseline_paths = tuple(baseline.iterdir())
        if {path.name for path in baseline_paths} != _BASELINE_FILES or any(
            path.is_symlink() or not path.is_file() for path in baseline_paths
        ):
            raise RuntimeProfileError("runtime_profile_baseline_invalid")
        environment = _load_json_object(baseline / "environment.json")
        selected = _load_json_object(baseline / "selected-artifact.json")
        try:
            baseline_hash = compute_baseline_sha256(
                baseline, environment.get("fixture_manifest_sha256")
            )
            selected_hash = artifact_manifest_sha256(selected)
        except (OSError, TypeError, ValueError) as error:
            raise RuntimeProfileError("runtime_profile_baseline_invalid") from error
        if (
            baseline_hash != decision.get("baseline_sha256")
            or baseline_hash[:12] != decision.get("baseline_id")
            or selected_hash != decision.get("selected_artifact_sha256")
            or selected.get("trusted_inventory_sha256")
            != decision.get("trusted_inventory_sha256")
        ):
            raise RuntimeProfileError("runtime_profile_hash_mismatch")


def load_runtime_profile(
    path: Path,
    *,
    project_root: Path | None = None,
    verify_project_provenance: bool = True,
    validate_schema: bool = True,
) -> RuntimeProfile:
    raw = _load_json_object(Path(path))
    try:
        if validate_schema:
            validate_config_document("runtime-profile", raw)
        profile = RuntimeProfile.model_validate(raw)
    except ValueError as error:
        raise RuntimeProfileError("runtime_profile_invalid") from error
    if verify_project_provenance:
        root = Path(project_root) if project_root is not None else Path(path).resolve().parents[1]
        _verify_profile_provenance(profile, root.resolve())
    return profile


def load_quality_calibration(
    path: Path,
    *,
    require_final: bool,
) -> QualityCalibration:
    try:
        raw = _load_json_object(Path(path))
    except RuntimeProfileError as error:
        raise RuntimeProfileError("quality_calibration_unavailable") from error
    try:
        calibration = QualityCalibration.model_validate(raw)
    except ValueError as error:
        raise RuntimeProfileError("quality_calibration_invalid") from error
    if require_final and calibration.validation_status != "final_validated":
        raise RuntimeProfileError("quality_calibration_not_final")
    return calibration


def load_debug_runtime_profile(
    path: Path,
    *,
    project_root: Path | None = None,
) -> DebugRuntimeProfileSelection:
    candidate = Path(os.path.abspath(os.fspath(path)))
    expected_root = (
        Path(os.path.abspath(os.fspath(project_root)))
        if project_root is not None
        else candidate.parents[1]
    )
    try:
        relative = candidate.relative_to(expected_root)
    except ValueError as error:
        raise RuntimeProfileError("debug_runtime_profile_invalid") from error
    try:
        root = expected_root.resolve(strict=True)
        resolved = candidate.resolve(strict=True)
    except OSError as error:
        raise RuntimeProfileError("debug_runtime_profile_unavailable") from error
    current = root
    try:
        if not root.is_dir():
            raise OSError
        for index, part in enumerate(relative.parts):
            current /= part
            mode = current.lstat().st_mode
            if stat.S_ISLNK(mode):
                raise OSError
            if index < len(relative.parts) - 1 and not stat.S_ISDIR(mode):
                raise OSError
        resolved.relative_to(root)
    except (OSError, ValueError) as error:
        raise RuntimeProfileError("debug_runtime_profile_invalid") from error
    try:
        is_regular = stat.S_ISREG(resolved.lstat().st_mode)
    except OSError as error:
        raise RuntimeProfileError("debug_runtime_profile_invalid") from error
    if not is_regular or resolved.parent != root / "config":
        raise RuntimeProfileError("debug_runtime_profile_invalid")
    try:
        raw = strict_json_loads(resolved.read_text(encoding="utf-8"))
        validate_config_document("debug-runtime-profile", raw)
        document = DebugRuntimeProfileDocument.model_validate(raw)
    except (OSError, UnicodeError, ValueError) as error:
        raise RuntimeProfileError("debug_runtime_profile_invalid") from error
    return DebugRuntimeProfileSelection(
        validation_status=document.validation_status,
        usage_scope=document.usage_scope,
        profile=document.profile,
        artifacts=document.artifacts,
        repository_root=root,
    )


def _canonical_directory(path: str, *, create: bool, code: str) -> Path:
    candidate = Path(path)
    try:
        if create:
            candidate.mkdir(mode=0o700, parents=True, exist_ok=True)
        canonical = candidate.resolve(strict=True)
    except OSError as error:
        raise RuntimeConfigurationError(code) from error
    if not canonical.is_dir():
        raise RuntimeConfigurationError(code)
    return canonical


def _require_access(path: Path, mode: int, code: str) -> None:
    if not os.access(path, mode, effective_ids=True):
        raise RuntimeConfigurationError(code)


def _validate_provider_url(value: str) -> None:
    parsed = urlsplit(value)
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeConfigurationError("llm_endpoint_insecure")
    if parsed.scheme == "https" and parsed.hostname:
        return
    if parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1", "localhost"}:
        return
    raise RuntimeConfigurationError("llm_endpoint_insecure")


def _validate_llm_identifiers(command: ConfigureRuntimeCommand) -> None:
    for value in (
        command.llm.provider_id,
        command.llm.model_id,
        command.llm.credential_reference_id,
    ):
        if not value or value != value.strip() or any(ord(character) < 32 for character in value):
            raise RuntimeConfigurationError("llm_configuration_invalid")


class RuntimeConfigurator:
    def __init__(
        self,
        profile: RuntimeComponentProfile,
        *,
        model_root_base: Path | None = None,
        create_model_root: bool = False,
    ) -> None:
        self._profile = profile
        self._model_root_base = model_root_base
        self._create_model_root = create_model_root
        self._revision = 0
        self._current: RuntimeConfiguration | None = None

    @property
    def current(self) -> RuntimeConfiguration | None:
        return self._current

    def apply(self, command: ConfigureRuntimeCommand) -> RuntimeConfiguration:
        knowledge_root = _canonical_directory(
            command.knowledge_root,
            create=False,
            code="knowledge_root_unavailable",
        )
        output_root = _canonical_directory(
            command.meeting_output_root,
            create=True,
            code="meeting_output_root_unavailable",
        )
        if self._model_root_base is None:
            model_root = _canonical_directory(
                command.model_root,
                create=False,
                code="model_root_unavailable",
            )
        else:
            try:
                model_root = require_application_support_model_root(
                Path(command.model_root),
                allowed_root=self._model_root_base,
                create=self._create_model_root,
                )
            except ModelPathError as error:
                raise RuntimeConfigurationError(error.code) from error
        _require_access(knowledge_root, os.R_OK | os.X_OK, "knowledge_root_unreadable")
        _require_access(
            output_root,
            os.R_OK | os.W_OK | os.X_OK,
            "meeting_output_root_unwritable",
        )
        _require_access(model_root, os.R_OK | os.X_OK, "model_root_unreadable")
        if canonical_path_sha256(knowledge_root) != (
            command.knowledge_root_identity.canonical_path_sha256
        ):
            raise RuntimeConfigurationError("knowledge_root_identity_mismatch")
        root_identity = KnowledgeRootIdentityV1(
            schema_version=command.knowledge_root_identity.schema_version,
            root_uuid=command.knowledge_root_identity.root_uuid,
            volume_uuid=(
                str(command.knowledge_root_identity.volume_uuid)
                if command.knowledge_root_identity.volume_uuid is not None
                else None
            ),
            identity_kind=command.knowledge_root_identity.identity_kind,
            identity_proof_sha256=(
                command.knowledge_root_identity.identity_proof_sha256
            ),
            canonical_path_sha256=(
                command.knowledge_root_identity.canonical_path_sha256
            ),
        )
        registry = KnowledgeRootIdentityRegistry(
            model_root.parent / "knowledge-root-identities.json"
        )
        try:
            registry.accept(root_identity, knowledge_root)
        except RootIdentityConflict as error:
            raise RuntimeConfigurationError("root_identity_conflict") from error
        _validate_provider_url(command.llm.base_url)
        _validate_llm_identifiers(command)
        if command.llm.context_window_tokens < 2048:
            raise RuntimeConfigurationError("llm_context_window_too_small")

        self._revision += 1
        configured = RuntimeConfiguration(
            revision=self._revision,
            profile=self._profile,
            knowledge_root=knowledge_root,
            knowledge_root_identity=root_identity,
            meeting_output_root=output_root,
            model_root=model_root,
            llm=LLMRuntimeSettings(
                provider_id=command.llm.provider_id,
                base_url=command.llm.base_url,
                model_id=command.llm.model_id,
                context_window_tokens=command.llm.context_window_tokens,
                connect_timeout_ms=command.llm.connect_timeout_ms,
                total_timeout_ms=command.llm.total_timeout_ms,
                credential_reference_id=command.llm.credential_reference_id,
            ),
            adaptive_quality_enabled=command.adaptive_quality_enabled,
            index_exclusions=ExclusionRules(meeting_output_directory=output_root),
        )
        self._current = configured
        return configured

    def rollback(self, configuration: RuntimeConfiguration) -> None:
        if self._current is configuration:
            self._current = None


def _safe_recovery_id(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 256
        or value in {".", ".."}
        or "/" in value
        or "\\" in value
        or any(ord(character) < 32 for character in value)
    ):
        raise RuntimeConfigurationError("recovery_id_invalid")
    return value


def _read_recovery_metadata(path: Path) -> RecoverableMeeting:
    try:
        markdown = path.read_text(encoding="utf-8")
        meeting_id = _safe_recovery_id(meeting_id_from_markdown(markdown))
        if not markdown.startswith("---\n"):
            raise ValueError("frontmatter missing")
        end = markdown.find("\n---\n", 4)
        if end < 0:
            raise ValueError("frontmatter incomplete")
        metadata = yaml.safe_load(markdown[4:end])
        if not isinstance(metadata, dict):
            raise ValueError("frontmatter invalid")
        title = metadata.get("title")
        generation = metadata.get("ledger_generation")
        if (
            not isinstance(title, str)
            or not title
            or len(title) > 512
            or any(ord(character) < 32 and character not in "\t" for character in title)
        ):
            raise ValueError("title invalid")
        if type(generation) is not int or generation < 0:
            raise ValueError("generation invalid")
        return RecoverableMeeting(
            meeting_id=meeting_id,
            title=title,
            ledger_generation=generation,
        )
    except (OSError, UnicodeError, ValueError) as error:
        raise RuntimeConfigurationError("recovery_metadata_invalid") from error


class RecoveryCatalog:
    def __init__(self, output_root: Path) -> None:
        self._root = Path(output_root).resolve()

    def list(self) -> tuple[RecoverableMeeting, ...]:
        return tuple(entry.meeting for entry in self._entries().values())

    def restore(self, meeting_id: str) -> RecoveredMeeting:
        entry = self._resolve(meeting_id)
        try:
            markdown = entry.path.read_text(encoding="utf-8")
            recovered = parse_meeting_markdown(
                entry.path,
                markdown,
                expected_meeting_id=entry.meeting.meeting_id,
            )
            return resolve_continuation_chain(
                recovered,
                self._continuation_documents(),
            )
        except (OSError, UnicodeError, MarkdownStateError) as error:
            raise RuntimeConfigurationError("recovery_state_unavailable") from error

    def _continuation_documents(self) -> tuple[tuple[Path, str], ...]:
        meetings_root = (self._root / "meetings").resolve()
        documents: list[tuple[Path, str]] = []
        for candidate in sorted(meetings_root.rglob("*.md")):
            if candidate.is_symlink() or not candidate.is_file():
                continue
            try:
                resolved = candidate.resolve(strict=True)
                resolved.relative_to(meetings_root)
                markdown = resolved.read_text(encoding="utf-8")
            except (OSError, UnicodeError, ValueError):
                continue
            documents.append((resolved, markdown))
        return tuple(documents)

    def archive(self, meeting_id: str) -> Path:
        entry = self._resolve(meeting_id)
        suffix = ".inprogress.md"
        if not entry.path.name.endswith(suffix):
            raise RuntimeConfigurationError("recovery_state_unavailable")
        destination = entry.path.with_name(entry.path.name[: -len(suffix)] + ".md")
        if destination.exists() or destination.is_symlink():
            raise RuntimeConfigurationError("recovery_archive_conflict")
        try:
            os.rename(entry.path, destination)
            descriptor = os.open(
                destination.parent,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
            )
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except OSError as error:
            raise RuntimeConfigurationError("recovery_archive_failed") from error
        return destination

    def _resolve(self, meeting_id: str) -> RecoveryEntry:
        recovery_id = _safe_recovery_id(meeting_id)
        entry = self._entries().get(recovery_id)
        if entry is None:
            raise RuntimeConfigurationError("recovery_not_found")
        return entry

    def _entries(self) -> dict[str, RecoveryEntry]:
        meetings_root = (self._root / "meetings").resolve()
        if not meetings_root.exists():
            return {}
        entries: dict[str, RecoveryEntry] = {}
        for candidate in sorted(meetings_root.rglob("*.inprogress.md")):
            if candidate.is_symlink() or not candidate.is_file():
                continue
            try:
                resolved = candidate.resolve(strict=True)
                resolved.relative_to(meetings_root)
                meeting = _read_recovery_metadata(resolved)
            except (OSError, ValueError):
                continue
            if meeting.meeting_id in entries:
                raise RuntimeConfigurationError("recovery_id_conflict")
            entries[meeting.meeting_id] = RecoveryEntry(path=resolved, meeting=meeting)
        return dict(sorted(entries.items()))


__all__ = [
    "AsrRuntimeProfile",
    "DebugRuntimeProfileDocument",
    "DebugRuntimeProfileSelection",
    "DebugRuntimeManifest",
    "DebugSourceArtifacts",
    "DebugSourceManifest",
    "EmbeddingRuntimeProfile",
    "LLMRuntimeSettings",
    "QualityCalibration",
    "RecoveryCatalog",
    "RuntimeConfiguration",
    "RuntimeConfigurationError",
    "RuntimeConfigurator",
    "RuntimeComponentProfile",
    "RuntimeProfile",
    "RuntimeProfileError",
    "VectorStoreRuntimeProfile",
    "load_debug_runtime_profile",
    "load_quality_calibration",
    "load_runtime_profile",
]
