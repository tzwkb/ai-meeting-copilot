from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID, uuid4

from copilot_service.clock import Clock
from copilot_service.config import (
    QualityCalibration,
    RuntimeComponentProfile,
    RuntimeConfiguration,
    RuntimeConfigurationError,
)
from copilot_service.domain.models import (
    AudioChannel,
    CheckpointEvent,
    ClientCommand,
    DegradedEvent,
    EndSessionCommand,
    EvidenceDetailEvent,
    ForceGenerateCommand,
    PauseSessionCommand,
    RetrievalStatusEvent,
    ServerEvent,
    SetLanguageCommand,
    StartSessionCommand,
    SuggestionEvent,
    TranscriptEvent,
)
from copilot_service.generation.models import ProviderContextLimits
from copilot_service.ipc.credential_pipe import CredentialVault
from copilot_service.ipc.audio_frame import AudioFrameHeader
from copilot_service.ipc.gateway import IngressAudioFrame
from copilot_service.metrics.logger import MetricsLogger
from copilot_service.orchestration.coordinator import (
    EmbeddingAnswerSemanticComparator,
    CoordinatorStatus,
    Generator,
    LoadSnapshot,
    QualityAdmission,
    RealtimeCoordinator,
    Retriever,
)
from copilot_service.orchestration.meeting_memory import MeetingMemory
from copilot_service.orchestration.question_assembly import RemoteQuestionAssembler
from copilot_service.providers.protocols import EmbeddingProvider
from copilot_service.speech.pipeline import ProcessedTranscript, SpeechActivity, SpeechStatus
from copilot_service.storage.meeting_markdown import RecoveredMeeting
from copilot_service.storage.meeting_store import MeetingStore


EventPublisher = Callable[[ServerEvent], Awaitable[bool]]
IngressPendingProbe = Callable[[], int | None]


class SpeechRuntime(Protocol):
    @property
    def current_queue_depth(self) -> int | None: ...

    async def warmup(self) -> None: ...

    async def push_audio(
        self, header: AudioFrameHeader, pcm_s16le: bytes
    ) -> Sequence[ProcessedTranscript]: ...

    async def flush(self, channel: AudioChannel) -> Sequence[ProcessedTranscript]: ...

    async def reset_audio_stream(self, session_id: UUID | str, reason: str) -> None: ...

    async def aclose(self) -> None: ...


class _RuntimeLoadProbe:
    def __init__(
        self,
        ingress_probe: IngressPendingProbe | None,
        speech: object,
    ) -> None:
        self._ingress_probe = ingress_probe
        self._speech = speech

    async def snapshot(self) -> LoadSnapshot:
        ingress = self._ingress_probe() if self._ingress_probe is not None else None
        asr = getattr(self._speech, "current_queue_depth", None)
        return LoadSnapshot(
            ingress_pending=_pending_depth(ingress),
            asr_pending=_pending_depth(asr),
        )


class KnowledgeIndexRuntime(Protocol):
    index_version: str

    @property
    def embedding_queue(self) -> object: ...

    @property
    def ready(self) -> bool: ...

    def meeting_started(self) -> None: ...

    def meeting_ended(self) -> None: ...

    async def scan(self) -> object: ...

    async def aclose(self) -> None: ...


class AsyncCloseable(Protocol):
    async def aclose(self) -> None: ...


@dataclass(frozen=True, slots=True)
class RuntimeComponents:
    speech: SpeechRuntime
    embedding_provider: EmbeddingProvider
    retriever: Retriever
    generator: Generator
    indexer: KnowledgeIndexRuntime
    clock: Clock
    closeables: tuple[AsyncCloseable, ...]
    quality_generator: Generator | None = None
    quality_embedding_provider: EmbeddingProvider | None = None


class RuntimeComponentFactory(Protocol):
    async def create(
        self,
        configuration: RuntimeConfiguration,
        credentials: CredentialVault,
        metrics: MetricsLogger,
    ) -> RuntimeComponents: ...


class MissingRuntimeComponentFactory:
    async def create(
        self,
        configuration: RuntimeConfiguration,
        credentials: CredentialVault,
        metrics: MetricsLogger,
    ) -> RuntimeComponents:
        del configuration, credentials, metrics
        raise RuntimeConfigurationError("models_missing_or_invalid")


@dataclass(slots=True)
class _MeetingSession:
    session_id: UUID
    store: MeetingStore
    memory: MeetingMemory
    coordinator: RealtimeCoordinator
    paused: bool
    restored: bool
    checkpoint_task: asyncio.Task[None] | None = None
    coordinator_tick_task: asyncio.Task[None] | None = None
    last_published_generation: int = 0


class RuntimeManager:
    def __init__(
        self,
        profile: RuntimeComponentProfile,
        credentials: CredentialVault,
        metrics: MetricsLogger,
        *,
        component_factory: RuntimeComponentFactory | None = None,
        checkpoint_interval_seconds: float = 5.0,
        meeting_id_factory: Callable[[], str] | None = None,
        quality_fast_latency_budget_ms: float = 2_000.0,
        quality_calibration: QualityCalibration | None = None,
        require_final_quality_calibration: bool = True,
    ) -> None:
        if checkpoint_interval_seconds <= 0:
            raise ValueError("checkpoint interval must be positive")
        self._profile = profile
        self._credentials = credentials
        self._metrics = metrics
        self._component_factory = component_factory or MissingRuntimeComponentFactory()
        self._checkpoint_interval_seconds = checkpoint_interval_seconds
        self._meeting_id_factory = meeting_id_factory or (lambda: f"meeting-{uuid4().hex}")
        self._quality_admission = QualityAdmission(
            fast_latency_budget_ms=quality_fast_latency_budget_ms
        )
        self._quality_calibration = quality_calibration
        self._require_final_quality_calibration = require_final_quality_calibration
        self._ingress_pending_probe: IngressPendingProbe | None = None
        self._issued_meeting_ids: set[str] = set()
        self._configuration: RuntimeConfiguration | None = None
        self._components: RuntimeComponents | None = None
        self._session: _MeetingSession | None = None
        self._publisher: EventPublisher | None = None
        self._index_task: asyncio.Task[None] | None = None
        self._configuration_lock = asyncio.Lock()
        self._closed = False

    def attach_publisher(self, publisher: EventPublisher) -> None:
        if self._publisher is not None:
            raise RuntimeError("runtime publisher is already attached")
        self._publisher = publisher

    def attach_audio_ingress_probe(self, probe: IngressPendingProbe) -> None:
        if self._ingress_pending_probe is not None:
            raise RuntimeError("runtime audio ingress probe is already attached")
        self._ingress_pending_probe = probe

    def current_resource_queue_depth(self) -> int:
        components = self._components
        if components is None:
            raise RuntimeError("resource queue probe unavailable: runtime components")

        total = _resource_queue_depth(
            getattr(components.speech, "current_queue_depth", None),
            component="speech",
        )
        counted: set[int] = set()
        embedding_queues = [
            components.embedding_provider,
            getattr(components.indexer, "embedding_queue", None),
        ]
        if components.quality_embedding_provider is not None:
            embedding_queues.append(components.quality_embedding_provider)
        for queue in embedding_queues:
            identity = id(queue)
            if identity in counted:
                continue
            counted.add(identity)
            total += _resource_queue_depth(
                getattr(queue, "depth", None),
                component="embedding",
            )

        session = self._session
        if session is not None:
            total += _resource_queue_depth(
                getattr(session.memory, "current_embedding_queue_depth", None),
                component="meeting memory",
            )
        return total

    async def on_configuration(self, configuration: RuntimeConfiguration) -> None:
        self._require_open()
        if configuration.profile != self._profile:
            raise RuntimeConfigurationError("runtime_profile_configuration_mismatch")
        async with self._configuration_lock:
            if self._session is not None:
                raise RuntimeConfigurationError("session_already_active")
            if self._components is not None:
                raise RuntimeConfigurationError("runtime_already_configured")
            components: RuntimeComponents | None = None
            try:
                components = await self._component_factory.create(
                    configuration, self._credentials, self._metrics
                )
                attach_status_sink = getattr(
                    components.speech,
                    "attach_status_sink",
                    None,
                )
                if callable(attach_status_sink):
                    attach_status_sink(self._publish_speech_status)
                attach_activity_sink = getattr(
                    components.speech,
                    "attach_activity_sink",
                    None,
                )
                if callable(attach_activity_sink):
                    attach_activity_sink(self._observe_speech_activity)
                await components.speech.warmup()
            except BaseException:
                if components is not None:
                    await self._close_components(components)
                raise
            self._configuration = configuration
            self._components = components
            self._index_task = asyncio.create_task(
                self._scan_knowledge(components.indexer),
                name="knowledge-initial-scan",
            )

    async def on_command(self, command: ClientCommand) -> Sequence[ServerEvent]:
        self._require_open()
        if isinstance(command, StartSessionCommand):
            await self._start_or_attach(command)
            return ()
        if isinstance(command, PauseSessionCommand):
            return await self._toggle_pause(command.session_id, command.operation_id)
        if isinstance(command, EndSessionCommand):
            return await self._end(command.session_id, command.operation_id)
        if isinstance(command, SetLanguageCommand):
            session = self._require_session(command.session_id)
            if command.language not in {"auto", "zh", "en"}:
                raise RuntimeConfigurationError("language_unsupported")
            await session.store.set_answer_language(command.language)
            if session.paused:
                session.coordinator.set_language(command.language)
            else:
                session.coordinator.regenerate(command.language)
            return ()
        if isinstance(command, ForceGenerateCommand):
            session = self._require_session(command.session_id)
            if session.paused:
                raise RuntimeConfigurationError("session_paused")
            session.coordinator.force_generate(request_id=command.request_id)
            return ()
        raise RuntimeConfigurationError("command_unsupported")

    async def on_audio(self, frame: IngressAudioFrame) -> Sequence[ServerEvent]:
        self._require_open()
        session = self._require_session(frame.session_id)
        if session.paused:
            raise RuntimeConfigurationError("session_paused")
        components = self._require_components()
        processed = await components.speech.push_audio(frame.header, frame.pcm_s16le)
        await self._apply_transcripts(session, processed)
        return tuple(item.event for item in processed)

    async def on_restore(self, recovered: RecoveredMeeting) -> None:
        self._require_open()
        if self._session is not None:
            if (
                self._session.restored
                and self._session.store.meeting_id == recovered.meeting_id
                and self._session.store.ledger_generation == recovered.ledger_generation
            ):
                return
            raise RuntimeConfigurationError("session_already_active")
        configuration = self._require_configuration()
        components = self._require_components()
        if not components.indexer.ready:
            raise RuntimeConfigurationError("knowledge_index_not_ready")
        session_id = _last_session_id(recovered) or UUID(int=0)
        store = self._make_store(
            configuration,
            components,
            meeting_id=recovered.meeting_id,
            language=recovered.answer_language,
        )
        self._issued_meeting_ids.update(recovered.known_segment_ids)
        self._issued_meeting_ids.update(
            identifier
            for identifier in (
                recovered.series_id,
                recovered.previous_segment_id,
                recovered.meeting_id,
                recovered.next_segment_id,
            )
            if identifier is not None
        )
        memory = self._make_memory(components, store)
        coordinator = self._make_coordinator(
            configuration,
            components,
            store,
            memory,
            language=recovered.answer_language,
        )
        try:
            await store.resume(recovered)
            await memory.restore(recovered)
            coordinator.restore_last_remote(_last_remote_final(recovered))
            await components.speech.reset_audio_stream(session_id, "checkpoint_restore")
        except BaseException:
            await coordinator.aclose()
            await memory.aclose()
            with contextlib.suppress(Exception):
                await store.stop(final_checkpoint=False)
            raise
        components.indexer.meeting_started()
        self._session = _MeetingSession(
            session_id=session_id,
            store=store,
            memory=memory,
            coordinator=coordinator,
            paused=False,
            restored=True,
            last_published_generation=store.ledger_generation,
        )
        self._start_checkpoint_task(self._session)
        self._start_coordinator_tick_task(self._session)

    async def reset_audio(self, session_id: UUID, reason: str) -> None:
        session = self._session
        if session is None:
            raise RuntimeConfigurationError("session_mismatch")
        if session.session_id != session_id:
            if not session.restored:
                raise RuntimeConfigurationError("session_mismatch")
            session.session_id = session_id
        components = self._require_components()
        await components.speech.reset_audio_stream(str(session.session_id), reason)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._index_task is not None:
            self._index_task.cancel()
            await asyncio.gather(self._index_task, return_exceptions=True)
            self._index_task = None
        if self._session is not None:
            await self._close_session(self._session, checkpoint=True)
            self._session = None
        if self._components is not None:
            await self._close_components(self._components)
            self._components = None
        self._configuration = None

    async def _start_or_attach(self, command: StartSessionCommand) -> None:
        configuration = self._require_configuration()
        components = self._require_components()
        if not components.indexer.ready:
            raise RuntimeConfigurationError("knowledge_index_not_ready")
        if command.language not in {"auto", "zh", "en"}:
            raise RuntimeConfigurationError("language_unsupported")
        if self._session is not None:
            if not self._session.restored:
                raise RuntimeConfigurationError("session_already_active")
            self._session.session_id = command.session_id
            self._session.restored = False
            self._session.paused = False
            self._session.coordinator.set_language(command.language)
            await self._session.store.set_answer_language(command.language)
            await components.speech.reset_audio_stream(
                command.session_id, "recovered_session_attached"
            )
            return
        meeting_id = self._issue_meeting_id()
        store = self._make_store(
            configuration,
            components,
            meeting_id=meeting_id,
            language=command.language,
        )
        memory = self._make_memory(components, store)
        coordinator = self._make_coordinator(
            configuration,
            components,
            store,
            memory,
            language=command.language,
        )
        try:
            await store.start(command.meeting_title)
            await components.speech.reset_audio_stream(command.session_id, "session_start")
        except BaseException:
            await coordinator.aclose()
            await memory.aclose()
            with contextlib.suppress(Exception):
                await store.stop(final_checkpoint=False)
            raise
        components.indexer.meeting_started()
        session = _MeetingSession(
            session_id=command.session_id,
            store=store,
            memory=memory,
            coordinator=coordinator,
            paused=False,
            restored=False,
        )
        self._session = session
        self._start_checkpoint_task(session)
        self._start_coordinator_tick_task(session)

    async def _toggle_pause(
        self,
        session_id: UUID,
        operation_id: str,
    ) -> Sequence[ServerEvent]:
        session = self._require_session(session_id)
        components = self._require_components()
        if session.paused:
            session.paused = False
            components.indexer.meeting_started()
            return ()
        processed = (
            *await components.speech.flush(AudioChannel.REMOTE),
            *await components.speech.flush(AudioChannel.ME),
        )
        await self._apply_transcripts(session, processed)
        await session.coordinator.checkpoint(cancel_generation=True)
        saved = await session.store.pause()
        if not saved:
            raise RuntimeConfigurationError("storage_write_failed")
        session.paused = True
        components.indexer.meeting_ended()
        checkpoint = self._checkpoint_event(session, operation_id=operation_id)
        session.last_published_generation = session.store.ledger_generation
        return (*tuple(item.event for item in processed), checkpoint)

    async def _end(
        self,
        session_id: UUID,
        operation_id: str,
    ) -> Sequence[ServerEvent]:
        session = self._require_session(session_id)
        components = self._require_components()
        processed: tuple[ProcessedTranscript, ...] = ()
        if not session.paused:
            processed = (
                *await components.speech.flush(AudioChannel.REMOTE),
                *await components.speech.flush(AudioChannel.ME),
            )
            await self._apply_transcripts(session, processed)
        await session.coordinator.checkpoint(cancel_generation=True)
        checkpoint = self._checkpoint_event(session, operation_id=operation_id)
        await session.store.finalize()
        session.last_published_generation = session.store.ledger_generation
        await self._close_session(session, checkpoint=False)
        components.indexer.meeting_ended()
        self._session = None
        return (*tuple(item.event for item in processed), checkpoint)

    async def _apply_transcripts(
        self,
        session: _MeetingSession,
        processed: Sequence[ProcessedTranscript],
    ) -> None:
        for item in processed:
            await session.coordinator.on_transcript(item)

    def _make_store(
        self,
        configuration: RuntimeConfiguration,
        components: RuntimeComponents,
        *,
        meeting_id: str,
        language: str,
    ) -> MeetingStore:
        return MeetingStore(
            output_root=configuration.meeting_output_root,
            clock=components.clock,
            meeting_id=meeting_id,
            answer_language=language,
            knowledge_index_version=components.indexer.index_version,
            asr_model=(
                f"{configuration.profile.asr.model_id}@{configuration.profile.asr.revision}"
            ),
            llm_model=configuration.llm.model_id,
        )

    def _make_coordinator(
        self,
        configuration: RuntimeConfiguration,
        components: RuntimeComponents,
        store: MeetingStore,
        memory: MeetingMemory,
        *,
        language: str,
    ) -> RealtimeCoordinator:
        semantic_comparator = None
        quality_calibration = None
        if configuration.adaptive_quality_enabled:
            quality_calibration = self._quality_calibration
            if quality_calibration is None:
                raise RuntimeConfigurationError("quality_calibration_unavailable")
            if (
                self._require_final_quality_calibration
                and quality_calibration.validation_status != "final_validated"
            ):
                raise RuntimeConfigurationError("quality_calibration_not_final")
            quality_embedding = components.quality_embedding_provider
            if quality_embedding is None or quality_embedding is components.embedding_provider:
                raise RuntimeConfigurationError("quality_comparator_unavailable")
            semantic_comparator = EmbeddingAnswerSemanticComparator(quality_embedding)
            if semantic_comparator.version != quality_calibration.comparator_version:
                raise RuntimeConfigurationError("quality_calibration_mismatch")
        question_assembler = RemoteQuestionAssembler()
        return RealtimeCoordinator(
            embedding_provider=components.embedding_provider,
            retriever=components.retriever,
            meeting_memory=memory,
            generator=components.generator,
            quality_generator=components.quality_generator,
            meeting_store=store,
            event_sink=self._publish_coordinator,
            context_limits=ProviderContextLimits(
                context_window_tokens=configuration.llm.context_window_tokens,
            ),
            clock=components.clock,
            language=language,
            adaptive_quality_enabled=configuration.adaptive_quality_enabled,
            generation_hard_deadline_seconds=(
                configuration.llm.total_timeout_ms / 1_000 + 0.25
            ),
            auto_generation_handoff_seconds=(
                question_assembler.config.initial_grace_ms / 1_000
            ),
            quality_admission=self._quality_admission,
            load_probe=_RuntimeLoadProbe(
                self._ingress_pending_probe,
                components.speech,
            ),
            semantic_comparator=semantic_comparator,
            quality_calibration=quality_calibration,
            metrics=self._metrics,
            question_assembler=question_assembler,
        )

    def _make_memory(
        self,
        components: RuntimeComponents,
        store: MeetingStore,
    ) -> MeetingMemory:
        async def continue_segment(reason: str) -> None:
            await store.continue_segment(
                meeting_id=self._issue_meeting_id(),
                reason=reason,
            )

        return MeetingMemory(
            components.embedding_provider,
            continuation_handler=continue_segment,
        )

    def _issue_meeting_id(self) -> str:
        for _ in range(32):
            candidate = self._meeting_id_factory()
            if (
                not isinstance(candidate, str)
                or not candidate
                or len(candidate) > 256
                or "/" in candidate
                or "\\" in candidate
                or candidate in {".", ".."}
                or any(ord(character) < 32 for character in candidate)
            ):
                raise RuntimeConfigurationError("meeting_id_invalid")
            if candidate in self._issued_meeting_ids:
                continue
            self._issued_meeting_ids.add(candidate)
            return candidate
        raise RuntimeConfigurationError("meeting_id_unavailable")

    async def _publish_coordinator(self, event: SuggestionEvent | CoordinatorStatus) -> bool:
        if isinstance(event, SuggestionEvent):
            return await self._publish(event)
        elif event.status in {"started", "complete", "unavailable"} and event.request_id:
            diagnostic = self._retrieval_diagnostic_payload(event.retrieval_diagnostic)
            delivered = await self._publish(
                RetrievalStatusEvent.model_validate(
                    {
                        "protocol_version": 1,
                        "type": "retrieval_status",
                        "request_id": event.request_id,
                        "status": event.status,
                        "knowledge_source_ids": event.knowledge_source_ids,
                        "assembly_id": event.assembly_id,
                        "assembly_revision": event.assembly_revision,
                        "assembled_question": event.assembled_question,
                        **diagnostic,
                    }
                )
            )
            if event.status != "started":
                components = self._require_components()
                evidence_delivered = await self._publish(
                    EvidenceDetailEvent.model_validate(
                        {
                            "protocol_version": 1,
                            "type": "evidence_detail",
                            "request_id": event.request_id,
                            "index_version": components.indexer.index_version,
                            "sources": [
                                {
                                    "source_id": source.source_id,
                                    "document_id": source.document_id,
                                    "document_revision": source.document_revision,
                                    "relative_path": source.relative_path,
                                    "title": source.title,
                                    "heading_path": source.heading_path,
                                    "source_start_char": source.source_start_char,
                                    "source_end_char": source.source_end_char,
                                    "content": source.content,
                                    "content_hash": source.content_hash,
                                    "modified_at": source.modified_at,
                                    "score": source.score,
                                }
                                for source in event.sources
                            ],
                        }
                    )
                )
                return delivered and evidence_delivered
            return delivered
        return True

    def _retrieval_diagnostic_payload(
        self,
        candidate: object | None,
    ) -> dict[str, object]:
        if candidate is None:
            return {}
        sequence = getattr(candidate, "sequence", None)
        query_sha256 = getattr(candidate, "query_sha256", None)
        snapshot_sha256 = getattr(candidate, "snapshot_sha256", None)
        gate_passed = getattr(candidate, "gate_passed", None)
        if (
            not isinstance(sequence, int)
            or isinstance(sequence, bool)
            or not isinstance(query_sha256, str)
            or not isinstance(snapshot_sha256, str)
            or not isinstance(gate_passed, bool)
        ):
            return {}
        return {
            "query_sha256": query_sha256,
            "snapshot_sha256": snapshot_sha256,
            "dense_top_score": getattr(candidate, "dense_top_score", None),
            "sparse_top_score": getattr(candidate, "sparse_top_score", None),
            "gate_passed": gate_passed,
        }

    async def _publish_speech_status(self, status: SpeechStatus) -> None:
        await self._publish(
            DegradedEvent(
                protocol_version=1,
                type="degraded",
                component="asr",
                reason=status.code,
                recoverable=True,
            )
        )

    def _observe_speech_activity(self, activity: SpeechActivity) -> None:
        session = self._session
        if (
            session is None
            or session.paused
            or activity.channel is not AudioChannel.REMOTE
        ):
            return
        session.coordinator.observe_remote_audio_activity()

    async def _publish(self, event: ServerEvent) -> bool:
        if self._publisher is None:
            return False
        return await self._publisher(event)

    def _start_checkpoint_task(self, session: _MeetingSession) -> None:
        session.checkpoint_task = asyncio.create_task(
            self._checkpoint_loop(session),
            name=f"checkpoint-publisher-{session.store.meeting_id}",
        )

    def _start_coordinator_tick_task(self, session: _MeetingSession) -> None:
        session.coordinator_tick_task = asyncio.create_task(
            self._coordinator_tick_loop(session),
            name=f"coordinator-tick-{session.store.meeting_id}",
        )

    async def _coordinator_tick_loop(self, session: _MeetingSession) -> None:
        while self._session is session:
            try:
                await asyncio.sleep(0.05)
                if self._session is not session or session.paused:
                    continue
                await session.coordinator.tick()
            except asyncio.CancelledError:
                return
            except Exception:
                await self._publish(
                    DegradedEvent(
                        protocol_version=1,
                        type="degraded",
                        component="knowledge",
                        reason="prefetch_failed",
                        recoverable=True,
                    )
                )

    async def _checkpoint_loop(self, session: _MeetingSession) -> None:
        while self._session is session:
            try:
                await asyncio.sleep(self._checkpoint_interval_seconds)
                if self._session is not session:
                    return
                generation = session.store.ledger_generation
                if generation == session.last_published_generation:
                    continue
                if not await session.store.checkpoint():
                    await self._publish(
                        DegradedEvent(
                            protocol_version=1,
                            type="degraded",
                            component="storage",
                            reason="storage_write_failed",
                            recoverable=True,
                        )
                    )
                    continue
                await self._publish(self._checkpoint_event(session))
                session.last_published_generation = generation
            except asyncio.CancelledError:
                return
            except Exception:
                await self._publish(
                    DegradedEvent(
                        protocol_version=1,
                        type="degraded",
                        component="storage",
                        reason="checkpoint_publish_failed",
                        recoverable=True,
                    )
                )

    @staticmethod
    def _checkpoint_event(
        session: _MeetingSession,
        *,
        operation_id: str | None = None,
    ) -> CheckpointEvent:
        ledger = session.store.ledger
        return CheckpointEvent(
            protocol_version=1,
            type="checkpoint",
            meeting_id=session.store.meeting_id,
            ledger_generation=ledger.ledger_generation,
            last_audio_ack=None,
            latest_silence=None,
            last_context_final=ledger.last_final_revision_cursor,
            last_suggestion=ledger.completed_suggestion_cursor,
            operation_id=operation_id,
        )

    async def _scan_knowledge(self, indexer: KnowledgeIndexRuntime) -> None:
        try:
            await indexer.scan()
        except asyncio.CancelledError:
            raise
        except Exception:
            await self._publish(
                DegradedEvent(
                    protocol_version=1,
                    type="degraded",
                    component="knowledge",
                    reason="initial_index_failed",
                    recoverable=True,
                )
            )

    async def _close_session(self, session: _MeetingSession, *, checkpoint: bool) -> None:
        if session.coordinator_tick_task is not None:
            session.coordinator_tick_task.cancel()
            await asyncio.gather(
                session.coordinator_tick_task,
                return_exceptions=True,
            )
            session.coordinator_tick_task = None
        if session.checkpoint_task is not None:
            session.checkpoint_task.cancel()
            await asyncio.gather(session.checkpoint_task, return_exceptions=True)
            session.checkpoint_task = None
        with contextlib.suppress(Exception):
            await session.coordinator.aclose()
        with contextlib.suppress(Exception):
            await session.memory.aclose()
        if checkpoint:
            with contextlib.suppress(Exception):
                await session.store.stop(final_checkpoint=True)

    @staticmethod
    async def _close_components(components: RuntimeComponents) -> None:
        closed: set[int] = set()
        for resource in reversed(components.closeables):
            identity = id(resource)
            if identity in closed:
                continue
            closed.add(identity)
            with contextlib.suppress(Exception):
                await resource.aclose()

    def _require_configuration(self) -> RuntimeConfiguration:
        if self._configuration is None:
            raise RuntimeConfigurationError("runtime_not_configured")
        return self._configuration

    def _require_components(self) -> RuntimeComponents:
        if self._components is None:
            raise RuntimeConfigurationError("runtime_not_configured")
        return self._components

    def _require_session(self, session_id: UUID) -> _MeetingSession:
        session = self._session
        if session is None or session.session_id != session_id:
            raise RuntimeConfigurationError("session_mismatch")
        return session

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("runtime manager is closed")


def _last_session_id(recovered: RecoveredMeeting) -> UUID | None:
    entry = recovered.ledger.entries[-1] if recovered.ledger.entries else None
    return entry.session_id if entry is not None else None


def _pending_depth(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _resource_queue_depth(value: object, *, component: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise RuntimeError(f"resource queue probe invalid: {component}")
    return value


def _last_remote_final(recovered: RecoveredMeeting) -> TranscriptEvent | None:
    entry = next(
        (
            candidate
            for candidate in reversed(recovered.ledger.entries)
            if candidate.channel is AudioChannel.REMOTE
        ),
        None,
    )
    if entry is None:
        return None
    return TranscriptEvent(
        protocol_version=1,
        type="transcript_final",
        session_id=entry.session_id,
        utterance_id=entry.utterance_id,
        revision=entry.revision,
        request_id=None,
        service_emitted_monotonic_ns=entry.capture_end_monotonic_ns,
        channel=entry.channel,
        start_sequence=entry.first_sequence,
        end_sequence=entry.end_sequence,
        capture_start_monotonic_ns=entry.capture_start_monotonic_ns,
        capture_end_monotonic_ns=entry.capture_end_monotonic_ns,
        text=entry.text,
        language=entry.language,
        confidence=entry.confidence if entry.confidence is not None else 1.0,
    )


__all__ = [
    "MissingRuntimeComponentFactory",
    "RuntimeComponentFactory",
    "RuntimeComponents",
    "RuntimeManager",
]
