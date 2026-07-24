import os
import re
from enum import Enum
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator


class AudioChannel(str, Enum):
    REMOTE = "remote"
    ME = "me"


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


NonNegativeInt = Annotated[int, Field(ge=0)]
PositiveInt = Annotated[int, Field(gt=0)]
FiniteNonNegativeFloat = Annotated[float, Field(ge=0, allow_inf_nan=False)]
KnowledgeSourceID = Literal["S1", "S2", "S3", "S4", "S5"]
MeetingRefID = Literal["M1", "M2", "M3", "M4"]
OperationID = Annotated[
    str,
    Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$"),
]


def _validate_absolute_canonical_path(value: str) -> str:
    if not value.startswith("/") or os.path.normpath(value) != value:
        raise ValueError("path must be absolute and canonical")
    return value


def _validate_meeting_id(value: str) -> str:
    if not value or "/" in value or "\\" in value or value in {".", ".."}:
        raise ValueError("meeting_id must be a server-issued identifier, not a path")
    return value


class SequenceCursor(StrictModel):
    session_id: UUID
    sequence: NonNegativeInt


class FinalRevisionCursor(StrictModel):
    session_id: UUID
    utterance_id: str
    revision: NonNegativeInt
    end_sequence: NonNegativeInt


class SuggestionCursor(StrictModel):
    session_id: UUID
    trigger_utterance_id: str
    trigger_revision: NonNegativeInt
    end_sequence: NonNegativeInt


class MeetingRef(StrictModel):
    ref_id: MeetingRefID
    session_id: UUID
    utterance_id: str
    capture_end_monotonic_ns: NonNegativeInt
    channel: AudioChannel


class EvidenceStatus(str, Enum):
    GROUNDED = "grounded"
    NO_KNOWLEDGE_EVIDENCE = "no_knowledge_evidence"


class GenerationPass(str, Enum):
    INITIAL = "initial"
    QUALITY = "quality"


class GenerationOrigin(str, Enum):
    LOCAL_PROVISIONAL = "local_provisional"
    CLOUD_STREAMING = "cloud_streaming"
    CLOUD_GROUNDED = "cloud_grounded"
    LOCAL_GROUNDING_FALLBACK = "local_grounding_fallback"
    LOCAL_RETRIEVAL_FALLBACK = "local_retrieval_fallback"
    LOCAL_INPUT_FALLBACK = "local_input_fallback"


class TranscriptEvent(StrictModel):
    protocol_version: Literal[1]
    type: Literal["transcript_partial", "transcript_final"]
    session_id: UUID
    utterance_id: str
    revision: NonNegativeInt
    request_id: str | None
    service_emitted_monotonic_ns: NonNegativeInt
    channel: AudioChannel
    start_sequence: NonNegativeInt
    end_sequence: NonNegativeInt
    capture_start_monotonic_ns: NonNegativeInt
    capture_end_monotonic_ns: NonNegativeInt
    text: str
    language: str
    confidence: float
    interrupts_current_request: StrictBool = Field(
        default=True,
        exclude_if=lambda value: value is True,
    )

    @model_validator(mode="after")
    def validate_interval(self) -> "TranscriptEvent":
        if self.capture_start_monotonic_ns > self.capture_end_monotonic_ns:
            raise ValueError("capture start must not exceed capture end")
        if self.start_sequence > self.end_sequence:
            raise ValueError("start sequence must not exceed end sequence")
        return self


class SuggestionEvent(StrictModel):
    protocol_version: Literal[1]
    type: Literal["suggestion_delta", "suggestion_final"]
    session_id: UUID
    utterance_id: str
    revision: NonNegativeInt
    request_id: Annotated[str, Field(min_length=1)]
    service_emitted_monotonic_ns: NonNegativeInt
    text: str
    evidence_status: EvidenceStatus
    knowledge_source_ids: tuple[KnowledgeSourceID, ...]
    meeting_refs: tuple[MeetingRef, ...]
    degraded: bool
    generation_pass: GenerationPass
    generation_origin: GenerationOrigin
    llm_attempted: StrictBool
    llm_succeeded: StrictBool
    end_sequence: NonNegativeInt
    assembly_id: Annotated[str, Field(min_length=1, max_length=128)] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    assembly_revision: PositiveInt | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    assembled_question: Annotated[str, Field(min_length=1, max_length=4096)] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def validate_evidence_status(self) -> "SuggestionEvent":
        assembly_values = (
            self.assembly_id,
            self.assembly_revision,
            self.assembled_question,
        )
        if any(value is not None for value in assembly_values) != all(
            value is not None for value in assembly_values
        ):
            raise ValueError("suggestion assembly provenance must be complete")
        expected = (
            EvidenceStatus.GROUNDED
            if self.knowledge_source_ids
            else EvidenceStatus.NO_KNOWLEDGE_EVIDENCE
        )
        if self.evidence_status != expected:
            raise ValueError("evidence_status must be derived from knowledge_source_ids")
        if self.llm_succeeded and not self.llm_attempted:
            raise ValueError("llm success requires an attempted provider iteration")
        if self.generation_origin in {
            GenerationOrigin.LOCAL_PROVISIONAL,
            GenerationOrigin.LOCAL_INPUT_FALLBACK,
        } and (self.llm_attempted or self.llm_succeeded):
            raise ValueError("non-provider generation origin cannot claim LLM activity")
        if self.generation_origin is GenerationOrigin.CLOUD_STREAMING and not (
            self.type == "suggestion_delta"
            and self.llm_attempted
            and not self.llm_succeeded
            and not self.knowledge_source_ids
            and not self.meeting_refs
            and not self.degraded
        ):
            raise ValueError("cloud streaming output must be a content-free provider delta")
        if self.generation_origin is GenerationOrigin.CLOUD_GROUNDED and not (
            self.llm_attempted and self.llm_succeeded
        ):
            raise ValueError("cloud grounded output requires a complete provider sentence")
        return self


class HelloCommand(StrictModel):
    protocol_version: Literal[1]
    type: Literal["hello"]
    client_name: str
    client_version: str


class KnowledgeRootIdentity(StrictModel):
    schema_version: Literal[1]
    root_uuid: UUID
    volume_uuid: UUID | None
    identity_kind: Literal["document_identifier", "launch_fallback"]
    identity_proof_sha256: str
    canonical_path_sha256: str

    @field_validator("identity_proof_sha256", "canonical_path_sha256")
    @classmethod
    def validate_hash(cls, value: str) -> str:
        if not re.fullmatch(r"[0-9a-f]{64}", value):
            raise ValueError("hash must be 64 lowercase hexadecimal characters")
        return value

    @model_validator(mode="after")
    def validate_identity_kind(self) -> "KnowledgeRootIdentity":
        if self.identity_kind == "document_identifier" and self.volume_uuid is None:
            raise ValueError("document_identifier requires volume_uuid")
        if self.identity_kind == "launch_fallback" and self.volume_uuid is not None:
            raise ValueError("launch_fallback cannot persist volume_uuid")
        return self


class LLMConfiguration(StrictModel):
    provider_id: str
    base_url: str
    model_id: str
    context_window_tokens: Annotated[int, Field(ge=2048)]
    connect_timeout_ms: PositiveInt
    total_timeout_ms: PositiveInt
    credential_reference_id: str

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        if not re.match(r"^https?://[^\s]+$", value):
            raise ValueError("base_url must be an absolute HTTP URL")
        return value

    @model_validator(mode="after")
    def validate_timeouts(self) -> "LLMConfiguration":
        if self.total_timeout_ms < self.connect_timeout_ms:
            raise ValueError("total timeout must not be shorter than connect timeout")
        return self


class ConfigureRuntimeCommand(StrictModel):
    protocol_version: Literal[1]
    type: Literal["configure_runtime"]
    knowledge_root: str
    knowledge_root_identity: KnowledgeRootIdentity
    meeting_output_root: str
    model_root: str
    llm: LLMConfiguration
    adaptive_quality_enabled: bool

    @field_validator("knowledge_root", "meeting_output_root", "model_root")
    @classmethod
    def validate_paths(cls, value: str) -> str:
        return _validate_absolute_canonical_path(value)

    @field_validator("model_root")
    @classmethod
    def validate_model_root(cls, value: str) -> str:
        application_support = Path.home() / "Library" / "Application Support"
        try:
            Path(value).relative_to(application_support)
        except ValueError as error:
            raise ValueError("model_root must be under the current user's Application Support") from error
        return value


class StartSessionCommand(StrictModel):
    protocol_version: Literal[1]
    type: Literal["start_session"]
    session_id: UUID
    meeting_title: str
    language: str


class CheckpointState(StrictModel):
    meeting_id: str
    ledger_generation: NonNegativeInt
    last_audio_ack: SequenceCursor | None = None
    latest_silence: SequenceCursor | None = None
    last_context_final: FinalRevisionCursor | None = None
    last_suggestion: SuggestionCursor | None = None

    @field_validator("meeting_id")
    @classmethod
    def validate_meeting_id(cls, value: str) -> str:
        return _validate_meeting_id(value)


class ResumeCheckpointCommand(CheckpointState):
    protocol_version: Literal[1]
    type: Literal["resume_checkpoint"]


class ListRecoverableMeetingsCommand(StrictModel):
    protocol_version: Literal[1]
    type: Literal["list_recoverable_meetings"]


class RecoveryMeetingCommand(StrictModel):
    meeting_id: str

    @field_validator("meeting_id")
    @classmethod
    def validate_meeting_id(cls, value: str) -> str:
        return _validate_meeting_id(value)


class ResumeRecoveredMeetingCommand(RecoveryMeetingCommand):
    protocol_version: Literal[1]
    type: Literal["resume_recovered_meeting"]


class ArchiveRecoveredMeetingCommand(RecoveryMeetingCommand):
    protocol_version: Literal[1]
    type: Literal["archive_recovered_meeting"]


class SessionCommand(StrictModel):
    session_id: UUID


class LifecycleSessionCommand(SessionCommand):
    operation_id: OperationID


class PauseSessionCommand(LifecycleSessionCommand):
    protocol_version: Literal[1]
    type: Literal["pause_session"]


class EndSessionCommand(LifecycleSessionCommand):
    protocol_version: Literal[1]
    type: Literal["end_session"]


class SetLanguageCommand(SessionCommand):
    protocol_version: Literal[1]
    type: Literal["set_language"]
    language: str


class ForceGenerateCommand(SessionCommand):
    protocol_version: Literal[1]
    type: Literal["force_generate"]
    request_id: str


class AudioResetReason(str, Enum):
    REPLAY_OVERFLOW = "replay_overflow"
    CAPTURE_OVERRUN = "capture_overrun"
    DEVICE_CHANGE = "device_change"
    CLOCK_DISCONTINUITY = "clock_discontinuity"


class ResetAudioStreamCommand(SessionCommand):
    protocol_version: Literal[1]
    type: Literal["reset_audio_stream"]
    reset_id: str
    dropped_after_sequence: NonNegativeInt | None = None
    resume_from_sequence: NonNegativeInt
    reason: AudioResetReason


class HeartbeatCommand(StrictModel):
    protocol_version: Literal[1]
    type: Literal["heartbeat"]
    heartbeat_id: str
    client_monotonic_ns: NonNegativeInt


class ResourceSnapshotCommand(StrictModel):
    protocol_version: Literal[1]
    type: Literal["resource_snapshot"]
    snapshot_id: Annotated[str, Field(min_length=1, max_length=64)]


class ResourceCloseBarrierCommand(StrictModel):
    protocol_version: Literal[1]
    type: Literal["resource_close_barrier"]
    barrier_id: Annotated[str, Field(min_length=1, max_length=64)]


class ReadyEvent(StrictModel):
    protocol_version: Literal[1]
    type: Literal["ready"]
    service_version: str


class ConfigAppliedEvent(StrictModel):
    protocol_version: Literal[1]
    type: Literal["config_applied"]
    config_revision: NonNegativeInt


class RecoverableMeeting(StrictModel):
    meeting_id: str
    title: str
    ledger_generation: NonNegativeInt

    @field_validator("meeting_id")
    @classmethod
    def validate_meeting_id(cls, value: str) -> str:
        return _validate_meeting_id(value)


class RecoverableMeetingsEvent(StrictModel):
    protocol_version: Literal[1]
    type: Literal["recoverable_meetings"]
    meetings: tuple[RecoverableMeeting, ...]


class HealthEvent(StrictModel):
    protocol_version: Literal[1]
    type: Literal["health"]
    status: Literal["operational", "degraded"]
    service_monotonic_ns: NonNegativeInt


class HeartbeatAckEvent(StrictModel):
    protocol_version: Literal[1]
    type: Literal["heartbeat_ack"]
    heartbeat_id: str
    service_monotonic_ns: NonNegativeInt


class ResourceSnapshotEvent(StrictModel):
    protocol_version: Literal[1]
    type: Literal["resource_snapshot"]
    snapshot_id: Annotated[str, Field(min_length=1, max_length=64)]
    queue_depth: NonNegativeInt
    orphan_connections: NonNegativeInt
    service_process_id: Annotated[int, Field(gt=0)]
    service_rss_mib: FiniteNonNegativeFloat


class ResourceCloseBarrierEvent(StrictModel):
    protocol_version: Literal[1]
    type: Literal["resource_close_barrier"]
    barrier_id: Annotated[str, Field(min_length=1, max_length=64)]
    lifecycle_drained: Literal[True]


class AudioAckEvent(StrictModel):
    protocol_version: Literal[1]
    type: Literal["audio_ack"]
    acknowledged: SequenceCursor
    latest_silence: SequenceCursor | None


class AudioResetAckEvent(StrictModel):
    protocol_version: Literal[1]
    type: Literal["audio_reset_ack"]
    reset_id: str
    session_id: UUID
    resume_from_sequence: NonNegativeInt


class CheckpointEvent(CheckpointState):
    protocol_version: Literal[1]
    type: Literal["checkpoint"]
    operation_id: OperationID | None = None


class CheckpointRestoredEvent(CheckpointState):
    protocol_version: Literal[1]
    type: Literal["checkpoint_restored"]


class RetrievalStatusEvent(StrictModel):
    protocol_version: Literal[1]
    type: Literal["retrieval_status"]
    request_id: Annotated[str, Field(min_length=1)]
    status: Literal["started", "complete", "unavailable"]
    knowledge_source_ids: tuple[KnowledgeSourceID, ...]
    query_sha256: str | None = Field(default=None, exclude_if=lambda value: value is None)
    snapshot_sha256: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    dense_top_score: Annotated[float, Field(allow_inf_nan=False)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    sparse_top_score: Annotated[float, Field(allow_inf_nan=False)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    gate_passed: StrictBool | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    assembly_id: Annotated[str, Field(min_length=1, max_length=128)] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    assembly_revision: PositiveInt | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    assembled_question: Annotated[str, Field(min_length=1, max_length=4096)] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )

    @field_validator("query_sha256", "snapshot_sha256")
    @classmethod
    def validate_diagnostic_sha256(cls, value: str | None) -> str | None:
        if value is not None and re.fullmatch(r"[0-9a-f]{64}", value) is None:
            raise ValueError("retrieval diagnostic hash must be lowercase SHA-256")
        return value

    @model_validator(mode="after")
    def validate_diagnostic_tuple(self) -> "RetrievalStatusEvent":
        assembly_values = (
            self.assembly_id,
            self.assembly_revision,
            self.assembled_question,
        )
        if any(value is not None for value in assembly_values) != all(
            value is not None for value in assembly_values
        ):
            raise ValueError("retrieval assembly provenance must be complete")
        values = (
            self.query_sha256,
            self.snapshot_sha256,
            self.dense_top_score,
            self.sparse_top_score,
            self.gate_passed,
        )
        if all(value is None for value in values):
            return self
        if (
            self.status == "started"
            or self.query_sha256 is None
            or self.snapshot_sha256 is None
            or self.gate_passed is None
        ):
            raise ValueError("retrieval diagnostic tuple is incomplete")
        return self


class KnowledgeEvidence(StrictModel):
    source_id: KnowledgeSourceID
    document_id: str
    document_revision: str
    relative_path: str
    title: str
    heading_path: tuple[str, ...]
    source_start_char: NonNegativeInt
    source_end_char: NonNegativeInt
    content: str
    content_hash: str
    modified_at: str
    score: Annotated[float, Field(allow_inf_nan=False)]

    @field_validator("content_hash")
    @classmethod
    def validate_content_hash(cls, value: str) -> str:
        if not re.fullmatch(r"[0-9a-f]{64}", value):
            raise ValueError("content_hash must be lowercase SHA-256")
        return value

    @model_validator(mode="after")
    def validate_source_span(self) -> "KnowledgeEvidence":
        if self.source_end_char < self.source_start_char:
            raise ValueError("source span must be ordered")
        if (
            self.relative_path.startswith("/")
            or "\\" in self.relative_path
            or any(part in {"", ".", ".."} for part in self.relative_path.split("/"))
        ):
            raise ValueError("relative_path must be canonical POSIX relative")
        return self


class EvidenceDetailEvent(StrictModel):
    protocol_version: Literal[1]
    type: Literal["evidence_detail"]
    request_id: Annotated[str, Field(min_length=1)]
    index_version: Annotated[str, Field(min_length=1)]
    sources: tuple[KnowledgeEvidence, ...]

    @model_validator(mode="after")
    def validate_source_order(self) -> "EvidenceDetailEvent":
        identifiers = tuple(source.source_id for source in self.sources)
        expected = tuple(f"S{index}" for index in range(1, len(identifiers) + 1))
        if identifiers != expected or len(identifiers) > 5:
            raise ValueError("evidence sources must be ordered S1 through S5")
        return self


class DegradedEvent(StrictModel):
    protocol_version: Literal[1]
    type: Literal["degraded"]
    component: str
    reason: str
    recoverable: bool


class ErrorEvent(StrictModel):
    protocol_version: Literal[1]
    type: Literal["error"]
    code: str
    message: str
    retryable: bool


ClientCommand = Annotated[
    HelloCommand
    | ConfigureRuntimeCommand
    | StartSessionCommand
    | ResumeCheckpointCommand
    | ListRecoverableMeetingsCommand
    | ResumeRecoveredMeetingCommand
    | ArchiveRecoveredMeetingCommand
    | PauseSessionCommand
    | EndSessionCommand
    | SetLanguageCommand
    | ForceGenerateCommand
    | ResetAudioStreamCommand
    | HeartbeatCommand
    | ResourceSnapshotCommand
    | ResourceCloseBarrierCommand,
    Field(discriminator="type"),
]

ServerEvent = Annotated[
    ReadyEvent
    | ConfigAppliedEvent
    | RecoverableMeetingsEvent
    | HealthEvent
    | HeartbeatAckEvent
    | ResourceSnapshotEvent
    | ResourceCloseBarrierEvent
    | AudioAckEvent
    | AudioResetAckEvent
    | CheckpointEvent
    | CheckpointRestoredEvent
    | TranscriptEvent
    | RetrievalStatusEvent
    | EvidenceDetailEvent
    | SuggestionEvent
    | DegradedEvent
    | ErrorEvent,
    Field(discriminator="type"),
]
