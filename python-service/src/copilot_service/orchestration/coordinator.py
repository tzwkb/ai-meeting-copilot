from __future__ import annotations

import asyncio
import inspect
import math
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol, cast, runtime_checkable

from copilot_service.clock import Clock, SystemClock
from copilot_service.config import QualityCalibration
from copilot_service.domain.cancellation import CancellationToken
from copilot_service.domain.meeting_memory import (
    MeetingMemorySnapshotV1,
    TranscriptLedgerStateV1,
    normalize_final_text,
)
from copilot_service.domain.models import (
    AudioChannel,
    EvidenceStatus,
    GenerationOrigin,
    MeetingRef,
    SuggestionEvent,
    TranscriptEvent,
)
from copilot_service.generation.models import (
    GenerationDelta,
    GenerationRequest,
    LanguageMode,
    ProviderContextLimits,
)
from copilot_service.generation.prompt import sanitize_citations
from copilot_service.generation.streaming_prefix import sanitize_streaming_prefix
from copilot_service.metrics.schema import MetricRecord
from copilot_service.orchestration.meeting_memory import (
    MeetingAppendReservation,
    MeetingRecallSet,
)
from copilot_service.orchestration.question_assembly import (
    AssembledQuestion,
    AssemblyState,
    RemoteQuestionAssembler,
    SealReason,
)
from copilot_service.providers.protocols import EmbeddedQuery, EmbeddingProvider
from copilot_service.retrieval.diagnostics import (
    DiagnosticRetrievalResult,
    RetrievalDiagnostic,
)
from copilot_service.speech.pipeline import ProcessedTranscript
from copilot_service.vector.models import SourceRef


def _remote_final_persistence_fingerprint(event: TranscriptEvent) -> tuple[object, ...]:
    return (
        event.session_id,
        event.utterance_id,
        event.channel,
        event.revision,
        event.start_sequence,
        event.end_sequence,
        event.capture_start_monotonic_ns,
        event.capture_end_monotonic_ns,
        event.language,
        event.confidence,
        normalize_final_text(event.text),
    )


class Retriever(Protocol):
    async def query(self, prepared: EmbeddedQuery) -> Sequence[SourceRef]: ...


@runtime_checkable
class DiagnosticRetriever(Protocol):
    async def query_with_diagnostic(self, prepared: EmbeddedQuery) -> DiagnosticRetrievalResult: ...


class Generator(Protocol):
    def stream(
        self, request: GenerationRequest, cancellation: CancellationToken
    ) -> AsyncIterator[GenerationDelta]: ...


@dataclass(frozen=True, slots=True)
class LoadSnapshot:
    ingress_pending: int | None
    asr_pending: int | None


class LoadProbe(Protocol):
    async def snapshot(self) -> LoadSnapshot: ...


class AnswerSemanticComparator(Protocol):
    @property
    def version(self) -> str: ...

    async def compare(self, left: str, right: str) -> float: ...


class MetricSink(Protocol):
    def record_nowait(self, record: MetricRecord) -> bool: ...


@dataclass(frozen=True, slots=True)
class QualityAdmission:
    fast_latency_budget_ms: float = 2_000.0

    def __post_init__(self) -> None:
        if not math.isfinite(self.fast_latency_budget_ms) or self.fast_latency_budget_ms <= 0:
            raise ValueError("fast latency budget must be finite and positive")

    def permits(
        self,
        load: LoadSnapshot,
        service_first_complete_latency_ms: float | None,
    ) -> bool:
        depths = (load.ingress_pending, load.asr_pending)
        if any(
            value is None or isinstance(value, bool) or not isinstance(value, int) or value != 0
            for value in depths
        ):
            return False
        return (
            service_first_complete_latency_ms is not None
            and math.isfinite(service_first_complete_latency_ms)
            and 0 <= service_first_complete_latency_ms <= self.fast_latency_budget_ms
        )


class EmbeddingAnswerSemanticComparator:
    _SCHEMA_VERSION = "normalized_answer_cosine_v1"

    def __init__(self, embedding_provider: EmbeddingProvider) -> None:
        self._embedding_provider = embedding_provider

    @property
    def version(self) -> str:
        return f"{self._SCHEMA_VERSION}:{self._embedding_provider.provider_id}"

    async def compare(self, left: str, right: str) -> float:
        rows = tuple(
            await self._embedding_provider.embed_documents((_normalize(left), _normalize(right)))
        )
        if len(rows) != 2 or len(rows[0]) != len(rows[1]) or not rows[0]:
            raise ValueError("semantic comparator received invalid embeddings")
        left_norm = math.sqrt(sum(value * value for value in rows[0]))
        right_norm = math.sqrt(sum(value * value for value in rows[1]))
        if left_norm <= 0 or right_norm <= 0:
            raise ValueError("semantic comparator received zero-norm embeddings")
        similarity = sum(
            left_value * right_value
            for left_value, right_value in zip(rows[0], rows[1], strict=True)
        ) / (left_norm * right_norm)
        if not math.isfinite(similarity):
            raise ValueError("semantic comparator produced non-finite similarity")
        return max(-1.0, min(1.0, similarity))


class MeetingStore(Protocol):
    @property
    def ledger_generation(self) -> int: ...

    @property
    def ledger(self) -> TranscriptLedgerStateV1: ...

    async def requires_continuation(self, event: TranscriptEvent) -> bool: ...

    async def append_transcript(self, event: TranscriptEvent) -> bool: ...

    async def append_suggestion(
        self, event: SuggestionEvent, *, source_refs: Sequence[SourceRef] = ()
    ) -> bool: ...

    async def update_memory_snapshot(
        self,
        snapshot: MeetingMemorySnapshotV1,
        ledger_generation: int,
    ) -> bool: ...


class MeetingMemoryProvider(Protocol):
    async def prepare_append(
        self,
        event: TranscriptEvent,
        *,
        force_continuation: bool = False,
    ) -> MeetingAppendReservation: ...

    async def append_final(
        self,
        event: TranscriptEvent,
        *,
        reservation: MeetingAppendReservation | None = None,
    ) -> None: ...

    def rebase_generation(self, ledger_generation: int) -> None: ...

    async def recall(self, query: EmbeddedQuery, token_budget: int) -> MeetingRecallSet: ...

    async def compact_if_idle(self) -> MeetingMemorySnapshotV1 | None: ...


@dataclass(frozen=True, slots=True)
class CoordinatorStatus:
    status: str
    request_id: str | None = None
    knowledge_source_ids: tuple[str, ...] = ()
    sources: tuple[SourceRef, ...] = ()
    retrieval_diagnostic: RetrievalDiagnostic | None = None
    assembly_id: str | None = None
    assembly_revision: int | None = None
    assembled_question: str | None = None


@dataclass(frozen=True, slots=True)
class _PreparedContext:
    query: EmbeddedQuery | None
    memory: MeetingRecallSet
    sources: tuple[SourceRef, ...]
    retrieval_available: bool = True
    retrieval_diagnostic: RetrievalDiagnostic | None = None


@dataclass(frozen=True, slots=True)
class _Prefetch:
    event: TranscriptEvent
    context: _PreparedContext
    completed_monotonic_ns: int


@dataclass(slots=True)
class _QualityRun:
    event: TranscriptEvent
    question: AssembledQuestion | None
    selected: SuggestionEvent
    request: GenerationRequest
    request_id: str
    generation_token: CancellationToken
    quality_token: CancellationToken
    speech_epoch: int
    retrieval_available: bool
    outcome: str = "skipped_load"
    finalization_started: bool = False


@dataclass(frozen=True, slots=True)
class _PendingPersistence:
    event: TranscriptEvent
    question: AssembledQuestion
    suggestion: SuggestionEvent
    request: GenerationRequest


EventSink = Callable[[SuggestionEvent | CoordinatorStatus], object | Awaitable[object]]


class RealtimeCoordinator:
    def __init__(
        self,
        *,
        embedding_provider: EmbeddingProvider,
        retriever: Retriever,
        meeting_memory: MeetingMemoryProvider,
        generator: Generator,
        quality_generator: Generator | None = None,
        meeting_store: MeetingStore | None,
        event_sink: EventSink,
        context_limits: ProviderContextLimits,
        clock: Clock | None = None,
        language: str = "auto",
        adaptive_quality_enabled: bool = False,
        fast_latency_budget_ms: float = 2_000.0,
        generation_hard_deadline_seconds: float = 6.0,
        auto_generation_handoff_seconds: float = 0.0,
        quality_admission: QualityAdmission | None = None,
        load_probe: LoadProbe | None = None,
        semantic_comparator: AnswerSemanticComparator | None = None,
        quality_calibration: QualityCalibration | None = None,
        metrics: MetricSink | None = None,
        question_assembler: RemoteQuestionAssembler | None = None,
    ) -> None:
        if language not in {"auto", "zh", "en"}:
            raise ValueError("unsupported answer language")
        if generation_hard_deadline_seconds <= 0:
            raise ValueError("generation hard deadline must be positive")
        if not 0 <= auto_generation_handoff_seconds <= 0.8:
            raise ValueError("auto generation handoff must be between zero and 0.8 seconds")
        if adaptive_quality_enabled and metrics is None:
            raise ValueError("adaptive quality requires a metric sink")
        if adaptive_quality_enabled and (
            semantic_comparator is None or quality_calibration is None
        ):
            raise ValueError("adaptive quality requires calibrated semantic comparison")
        if (
            adaptive_quality_enabled
            and semantic_comparator is not None
            and quality_calibration is not None
            and semantic_comparator.version != quality_calibration.comparator_version
        ):
            raise ValueError("quality comparator calibration mismatch")
        self._embedding_provider = embedding_provider
        self._retriever = retriever
        self._meeting_memory = meeting_memory
        self._generator = generator
        self._quality_generator = quality_generator or generator
        self._meeting_store = meeting_store
        self._event_sink = event_sink
        self._context_limits = context_limits
        self._clock = clock or SystemClock()
        self._language = language
        self._adaptive_quality_enabled = adaptive_quality_enabled
        self._generation_hard_deadline_seconds = generation_hard_deadline_seconds
        self._auto_generation_handoff_seconds = auto_generation_handoff_seconds
        self._material_change_threshold = (
            quality_calibration.material_change_threshold
            if quality_calibration is not None
            else 0.0
        )
        self._quality_admission = quality_admission or QualityAdmission(
            fast_latency_budget_ms=fast_latency_budget_ms
        )
        self._load_probe = load_probe
        self._semantic_comparator = semantic_comparator
        self._metrics = metrics
        self._question_assembler = question_assembler
        self._request_sequence = 0
        self._latest_request_id: str | None = None
        self._latest_trigger: tuple[object, str, int] | None = None
        self._active_token: CancellationToken | None = None
        self._active_task: asyncio.Task[None] | None = None
        self._stable_remote: TranscriptEvent | None = None
        self._stable_since_ns = 0
        self._prefetch: _Prefetch | None = None
        self._last_prefetch_ns = -300_000_000
        self._last_remote_final: TranscriptEvent | None = None
        self._last_question: AssembledQuestion | None = None
        self._assembly_seal_task: asyncio.Task[None] | None = None
        self._last_remote_audio_activity_ns = 0
        self._pending_persistence: _PendingPersistence | None = None
        self._sealed_question_revisions: set[tuple[str, int]] = set()
        self._seen_remote_finals: dict[tuple[object, str, int], TranscriptEvent] = {}
        self._last_generation_context: tuple[tuple[object, ...], _PreparedContext] | None = None
        self._final_context_key: tuple[object, ...] | None = None
        self._final_context_task: asyncio.Task[_PreparedContext] | None = None
        self._context_tasks: set[asyncio.Task[_PreparedContext]] = set()
        self._speech_epoch = 0
        self._last_speech_marker: dict[AudioChannel, tuple[object, ...]] = {}
        self._quality_token: CancellationToken | None = None
        self._quality_task: asyncio.Task[None] | None = None
        self._quality_run: _QualityRun | None = None
        self._quality_finalizations: set[asyncio.Task[None]] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    @property
    def latest_request_id(self) -> str | None:
        return self._latest_request_id

    async def on_transcript(self, value: TranscriptEvent | ProcessedTranscript) -> None:
        self._require_open()
        if isinstance(value, ProcessedTranscript):
            processed: ProcessedTranscript | None = value
            event = value.event
        else:
            processed = None
            event = value
        remote_final_identity = (
            (event.session_id, event.utterance_id, event.revision)
            if (event.type == "transcript_final" and event.channel is AudioChannel.REMOTE)
            else None
        )
        if remote_final_identity is not None:
            canonical_remote_final = self._seen_remote_finals.get(remote_final_identity)
            if canonical_remote_final is not None:
                try:
                    is_same_final = _remote_final_persistence_fingerprint(
                        event
                    ) == _remote_final_persistence_fingerprint(canonical_remote_final)
                except ValueError:
                    is_same_final = False
                if not is_same_final:
                    raise ValueError("conflicting remote final replay")
                return
        if event.channel is not AudioChannel.REMOTE or event.interrupts_current_request:
            self._observe_speech(event)
        if event.channel is AudioChannel.REMOTE and event.interrupts_current_request:
            identity = (event.session_id, event.utterance_id, event.revision)
            if self._latest_trigger is not None and identity != self._latest_trigger:
                self._invalidate_active()
                self._cancel_final_context()
                await self._emit(CoordinatorStatus("processing_new_utterance"))
        if event.type == "transcript_partial":
            if event.channel is AudioChannel.REMOTE and event.interrupts_current_request:
                if self._question_assembler is not None:
                    self._cancel_assembly_seal()
                self._stable_remote = event
                self._stable_since_ns = self._clock.monotonic_ns()
            return

        context_eligible = processed is None or processed.context_eligible
        store_requires_continuation = (
            self._meeting_store is not None
            and await self._meeting_store.requires_continuation(event)
        )
        reservation: MeetingAppendReservation | None = None
        if context_eligible or store_requires_continuation:
            reservation = await self._meeting_memory.prepare_append(
                event,
                force_continuation=store_requires_continuation,
            )
        persisted = True
        if self._meeting_store is not None:
            persisted = await self._meeting_store.append_transcript(event)
        if not persisted:
            return
        if context_eligible:
            await self._meeting_memory.append_final(
                event,
                reservation=reservation,
            )
        if self._meeting_store is not None:
            self._meeting_memory.rebase_generation(self._meeting_store.ledger_generation)
        if remote_final_identity is not None:
            self._seen_remote_finals[remote_final_identity] = event
        if event.channel is AudioChannel.ME:
            if context_eligible and self._question_assembler is not None:
                await self._seal_open_question(SealReason.ME_BOUNDARY)
            return
        if not event.interrupts_current_request:
            return
        self._last_remote_final = event
        self._stable_remote = event
        self._stable_since_ns = self._clock.monotonic_ns()
        should_generate = processed is None or processed.should_generate
        if should_generate:
            question: AssembledQuestion | None = None
            assembler = self._question_assembler
            if assembler is not None:
                try:
                    update = assembler.observe_remote_final(
                        event,
                        observed_service_monotonic_ns=self._clock.monotonic_ns(),
                    )
                except Exception:
                    await self._seal_open_question(SealReason.RESET)
                else:
                    self._record_assembly_decision(
                        update.question,
                        update.reason_code,
                    )
                    if update.sealed_previous is not None:
                        await self._on_question_sealed(update.sealed_previous)
                    question = update.question
                    self._last_question = question
                    pending = self._pending_persistence
                    if (
                        pending is not None
                        and pending.question.assembly_id == question.assembly_id
                        and pending.question.revision < question.revision
                    ):
                        self._pending_persistence = None
                    self._schedule_assembly_seal(question)
            self._start_generation(
                event,
                question=question,
                allow_handoff=True,
            )

    async def tick(self) -> None:
        self._require_open()
        event = self._stable_remote
        if event is None or event.type != "transcript_partial":
            return
        now = self._clock.monotonic_ns()
        if now - self._stable_since_ns < 300_000_000:
            return
        if now - self._last_prefetch_ns < 300_000_000:
            return
        if (
            self._prefetch is not None
            and self._prefetch.event.session_id == event.session_id
            and self._prefetch.event.utterance_id == event.utterance_id
            and self._prefetch.event.revision == event.revision
            and self._prefetch.event.text == event.text
        ):
            return
        self._last_prefetch_ns = now
        context = await self._prepare_context(event.text)
        if self._stable_remote is event:
            self._prefetch = _Prefetch(event, context, self._clock.monotonic_ns())

    def observe_remote_audio_activity(self) -> None:
        if self._closed:
            return
        if (
            self._question_assembler is None
            or self._question_assembler.open_question is None
        ):
            return
        self._last_remote_audio_activity_ns = self._clock.monotonic_ns()

    def force_generate(self, request_id: str | None = None) -> str | None:
        self._require_open()
        event = self._stable_remote or self._last_remote_final
        if event is None:
            return None
        question = self._question_for_trigger(event)
        assembler = self._question_assembler
        if assembler is not None and question is not None:
            sealed = assembler.seal_if_current(
                question.assembly_id,
                question.revision,
                SealReason.FORCE_GENERATE,
            )
            if sealed is not None:
                question = sealed
                self._last_question = sealed
                self._schedule_sealed_flush(sealed)
        return self._start_generation(
            event,
            question=question,
            request_id=request_id,
        )

    def regenerate(self, language: str) -> str | None:
        self.set_language(language)
        event = self._last_remote_final or self._stable_remote
        if event is None:
            return None
        question = self._question_for_trigger(event)
        identity = self._context_identity(event, question)
        cached = self._last_generation_context
        context = cached[1] if cached is not None and cached[0] == identity else None
        return self._start_generation(event, question=question, prepared=context)

    def set_language(self, language: str) -> None:
        if language not in {"auto", "zh", "en"}:
            raise ValueError("unsupported answer language")
        self._language = language

    async def checkpoint(self, *, cancel_generation: bool) -> None:
        self._require_open()
        await self._seal_open_question(SealReason.CHECKPOINT)
        if cancel_generation:
            self._invalidate_active()
            self._cancel_final_context()
            await self._drain_cancelled_work()
        snapshot = await self._meeting_memory.compact_if_idle()
        if snapshot is not None and self._meeting_store is not None:
            await self._meeting_store.update_memory_snapshot(
                snapshot, self._meeting_store.ledger_generation
            )

    def restore_last_remote(self, event: TranscriptEvent | None) -> None:
        self._require_open()
        if event is not None and (
            event.type != "transcript_final" or event.channel is not AudioChannel.REMOTE
        ):
            raise ValueError("restored current utterance must be a remote final")
        self._last_remote_final = event
        self._stable_remote = event
        if event is not None:
            self._seen_remote_finals[(event.session_id, event.utterance_id, event.revision)] = event
            if self._question_assembler is not None:
                self._last_question = self._question_assembler.restore_single(
                    event,
                    observed_service_monotonic_ns=self._clock.monotonic_ns(),
                    sealed=True,
                )
                self._sealed_question_revisions.add(
                    (self._last_question.assembly_id, self._last_question.revision)
                )
        self._stable_since_ns = self._clock.monotonic_ns() if event is not None else 0

    async def aclose(self) -> None:
        if self._closed:
            return
        await self._seal_open_question(SealReason.CLOSED)
        self._closed = True
        self._cancel_assembly_seal()
        self._invalidate_active()
        self._cancel_final_context()
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        context_tasks = tuple(self._context_tasks)
        if context_tasks:
            await asyncio.gather(*context_tasks, return_exceptions=True)
        await self._drain_quality_finalizations()
        snapshot = await self._meeting_memory.compact_if_idle()
        if snapshot is not None and self._meeting_store is not None:
            await self._meeting_store.update_memory_snapshot(
                snapshot, self._meeting_store.ledger_generation
            )

    def _start_generation(
        self,
        event: TranscriptEvent,
        *,
        question: AssembledQuestion | None = None,
        prepared: _PreparedContext | None = None,
        request_id: str | None = None,
        allow_handoff: bool = False,
    ) -> str:
        self._invalidate_active()
        self._request_sequence += 1
        resolved_request_id = request_id or f"request-{self._request_sequence}"
        if not resolved_request_id:
            raise ValueError("request ID must not be empty")
        token = CancellationToken()
        self._latest_request_id = resolved_request_id
        self._latest_trigger = (event.session_id, event.utterance_id, event.revision)
        self._active_token = token
        if question is not None and self._question_assembler is not None:
            marked = self._question_assembler.mark_generating(
                question.assembly_id,
                question.revision,
            )
            if marked is not None:
                question = marked
                self._last_question = marked
        speech_epoch = self._speech_epoch
        task = asyncio.create_task(
            self._run_generation(
                event,
                question,
                resolved_request_id,
                token,
                speech_epoch,
                prepared=prepared,
                handoff_seconds=(self._auto_generation_handoff_seconds if allow_handoff else 0.0),
            ),
            name=f"generation-{resolved_request_id}",
        )
        self._active_task = task
        self._tasks.add(task)
        task.add_done_callback(self._generation_finished)
        return resolved_request_id

    async def _run_generation(
        self,
        event: TranscriptEvent,
        question: AssembledQuestion | None,
        request_id: str,
        token: CancellationToken,
        speech_epoch: int,
        *,
        prepared: _PreparedContext | None,
        handoff_seconds: float,
    ) -> None:
        if prepared is None:
            await self._emit(self._coordinator_status("started", request_id, question))
            try:
                context = await self._context_for_final(event, question)
            except Exception:
                context = _PreparedContext(
                    None,
                    MeetingRecallSet((), (), None),
                    (),
                    False,
                    None,
                )
        else:
            await self._emit(self._coordinator_status("started", request_id, question))
            context = prepared
        if not self._is_current(request_id, token):
            return
        await self._emit(
            self._coordinator_status(
                "complete" if context.retrieval_available else "unavailable",
                request_id,
                question,
                knowledge_source_ids=tuple(source.source_id for source in context.sources),
                sources=context.sources,
                retrieval_diagnostic=context.retrieval_diagnostic,
            )
        )
        self._last_generation_context = (
            self._context_identity(event, question),
            context,
        )
        constituent_identities = (
            question.segment_identities
            if question is not None
            else frozenset({(event.session_id, event.utterance_id, event.revision)})
        )
        recent = tuple(
            turn
            for turn in context.memory.recent_turns
            if not any(
                (turn.session_id, turn.utterance_id) == (session_id, utterance_id)
                for session_id, utterance_id, _revision in constituent_identities
            )
        )
        snapshot = context.memory.memory_snapshot
        ledger = None
        if self._meeting_store is not None and snapshot is not None:
            if snapshot.ledger_generation == self._meeting_store.ledger_generation:
                ledger = self._meeting_store.ledger
            else:
                snapshot = None
        request = GenerationRequest(
            request_id=request_id,
            current_utterance=event,
            recent_turns=recent,
            meeting_recalls=context.memory.recalls,
            sources=context.sources,
            language=cast(LanguageMode, self._language),
            limits=self._context_limits,
            ledger=ledger,
            memory_snapshot=snapshot,
            assembled_question=question.text if question is not None else None,
            assembly_id=question.assembly_id if question is not None else None,
            assembly_revision=question.revision if question is not None else None,
            assembly_segment_identities=(
                tuple(
                    (
                        segment.session_id,
                        segment.utterance_id,
                        segment.revision,
                    )
                    for segment in question.segments
                )
                if question is not None
                else ()
            ),
        )
        service_first_complete_latency_ms: float | None = None
        if handoff_seconds:
            await self._clock.sleep_until(
                self._clock.monotonic_ns() + round(handoff_seconds * 1_000_000_000)
            )
            if not self._is_current(request_id, token):
                return
        final_event: SuggestionEvent | None = None
        published_cloud_deltas: list[SuggestionEvent] = []
        generation_task = asyncio.create_task(
            self._next_initial_final(
                request,
                token,
                trigger=event,
                question=question,
                memory=context.memory,
                published_deltas=published_cloud_deltas,
            ),
            name=f"generation-stream-{request_id}",
        )
        try:
            done, _ = await asyncio.wait(
                {generation_task}, timeout=self._generation_hard_deadline_seconds
            )
        except asyncio.CancelledError:
            _detach_generation_task(generation_task)
            if not self._is_current(request_id, token):
                raise
        except Exception:
            _detach_generation_task(generation_task)
            pass
        else:
            if generation_task not in done:
                _detach_generation_task(generation_task)
            else:
                try:
                    delta = generation_task.result()
                except asyncio.CancelledError:
                    delta = None
                except Exception:
                    delta = None
                if delta is not None and self._is_current(request_id, token):
                    normalized = _preserve_interrupted_visible_prefix(
                        delta,
                        request,
                        published_cloud_deltas,
                    ) or _normalize_final_delta(
                        delta,
                        request,
                        retrieval_available=context.retrieval_available,
                    )
                    suggestion = self._suggestion(
                        event,
                        question,
                        normalized,
                        context.memory,
                        generation_pass="initial",
                    )
                    if (
                        service_first_complete_latency_ms is None
                        and suggestion.generation_origin is GenerationOrigin.CLOUD_GROUNDED
                        and suggestion.llm_succeeded
                    ):
                        service_first_complete_latency_ms = _service_latency_ms(
                            event,
                            suggestion,
                        )
                    published = await self._emit(suggestion)
                    if published is not False:
                        final_event = suggestion
        complete_cloud_delta = next(
            (
                suggestion
                for suggestion in published_cloud_deltas
                if suggestion.generation_origin is GenerationOrigin.CLOUD_GROUNDED
                and suggestion.llm_succeeded
            ),
            None,
        )
        if complete_cloud_delta is not None:
            service_first_complete_latency_ms = _service_latency_ms(
                event,
                complete_cloud_delta,
            )
        if final_event is None:
            if not self._is_current(request_id, token):
                return
            visible_cloud = complete_cloud_delta or next(
                (
                    suggestion
                    for suggestion in reversed(published_cloud_deltas)
                    if suggestion.generation_origin is GenerationOrigin.CLOUD_STREAMING
                ),
                None,
            )
            fallback = (
                _finalize_visible_cloud_delta(visible_cloud)
                if visible_cloud is not None
                else _generation_deadline_delta(
                    request,
                    retrieval_available=context.retrieval_available,
                )
            )
            final_event = self._suggestion(
                event,
                question,
                fallback,
                context.memory,
                generation_pass="initial",
            )
            published = await self._emit(final_event)
            if published is False:
                return
        if not self._is_current(request_id, token):
            return
        if not self._adaptive_quality_enabled:
            await self._persist_or_defer_suggestion(
                event,
                question,
                final_event,
                request,
            )
        snapshot = await self._meeting_memory.compact_if_idle()
        if snapshot is not None and self._meeting_store is not None:
            await self._meeting_store.update_memory_snapshot(
                snapshot, self._meeting_store.ledger_generation
            )
        if self._adaptive_quality_enabled and self._is_current(request_id, token):
            quality_token = CancellationToken()
            run = _QualityRun(
                event=event,
                question=question,
                selected=final_event,
                request=request,
                request_id=request_id,
                generation_token=token,
                quality_token=quality_token,
                speech_epoch=speech_epoch,
                retrieval_available=context.retrieval_available,
            )
            task = asyncio.create_task(
                self._run_quality_pass(
                    run,
                    service_first_complete_latency_ms,
                ),
                name=f"quality-{request_id}",
            )
            self._quality_token = quality_token
            self._quality_task = task
            self._quality_run = run
            self._tasks.add(task)
            task.add_done_callback(lambda completed: self._quality_finished(completed, run))

    async def _next_initial_final(
        self,
        request: GenerationRequest,
        token: CancellationToken,
        *,
        trigger: TranscriptEvent,
        question: AssembledQuestion | None,
        memory: MeetingRecallSet,
        published_deltas: list[SuggestionEvent],
    ) -> GenerationDelta | None:
        async for delta in self._generator.stream(request, token):
            if delta.type == "delta" and self._is_current(request.request_id, token):
                normalized = _normalize_healthy_cloud_delta(delta, request)
                already_complete = any(
                    suggestion.generation_origin is GenerationOrigin.CLOUD_GROUNDED
                    for suggestion in published_deltas
                )
                should_publish = normalized is not None and (
                    (
                        normalized.generation_origin == "cloud_streaming"
                        and not published_deltas
                    )
                    or (
                        normalized.generation_origin == "cloud_grounded"
                        and not already_complete
                    )
                )
                if normalized is not None and should_publish:
                    suggestion = self._suggestion(
                        trigger,
                        question,
                        normalized,
                        memory,
                        generation_pass="initial",
                    )
                    published = await self._emit(suggestion)
                    if published is not False:
                        if not published_deltas:
                            self._record_service_first_visible_draft(trigger, suggestion)
                        published_deltas.append(suggestion)
            if delta.type == "final":
                return delta
        return None

    async def _run_quality_pass(
        self,
        run: _QualityRun,
        service_first_complete_latency_ms: float | None,
    ) -> None:
        try:
            await asyncio.sleep(0)
            if self._load_probe is None or self._semantic_comparator is None:
                return
            blocked = await self._quality_block_reason(
                run,
                service_first_complete_latency_ms,
            )
            if blocked is not None:
                run.outcome = blocked
                return
            quality: SuggestionEvent | None = None
            async for delta in self._quality_generator.stream(
                run.request,
                run.quality_token,
            ):
                blocked = await self._quality_block_reason(
                    run,
                    service_first_complete_latency_ms,
                )
                if blocked is not None:
                    run.outcome = blocked
                    return
                if delta.type == "final":
                    normalized = _normalize_healthy_cloud_delta(delta, run.request)
                    if normalized is None:
                        continue
                    quality = self._suggestion(
                        run.event,
                        run.question,
                        normalized,
                        MeetingRecallSet(
                            run.request.recent_turns,
                            run.request.meeting_recalls,
                            run.request.memory_snapshot,
                        ),
                        generation_pass="quality",
                    )
            if quality is None:
                run.outcome = "no_material_change"
                return
            same_answer = (
                _normalize(quality.text) == _normalize(run.selected.text)
                and set(quality.knowledge_source_ids) == set(run.selected.knowledge_source_ids)
                and quality.degraded == run.selected.degraded
            )
            source_set_changed = set(quality.knowledge_source_ids) != set(
                run.selected.knowledge_source_ids
            )
            materially_changed = source_set_changed
            if not source_set_changed:
                similarity = await self._semantic_comparator.compare(
                    _normalize(run.selected.text), _normalize(quality.text)
                )
                materially_changed = (
                    not same_answer and similarity < self._material_change_threshold
                )
            blocked = await self._quality_block_reason(
                run,
                service_first_complete_latency_ms,
            )
            if blocked is not None:
                run.outcome = blocked
                return
            if not materially_changed:
                run.outcome = "no_material_change"
                return
            published = await self._emit(quality)
            if published is False:
                run.outcome = "skipped_publish"
                return
            run.selected = quality
            run.outcome = "applied"
        except asyncio.CancelledError:
            if run.outcome != "applied" and run.speech_epoch != self._speech_epoch:
                run.outcome = "skipped_new_speech"
            raise
        except Exception:
            run.outcome = "skipped_load"
        finally:
            self._schedule_quality_finalization(run)

    async def _quality_block_reason(
        self,
        run: _QualityRun,
        service_first_complete_latency_ms: float | None,
    ) -> str | None:
        if not self._quality_is_current(
            run.request_id,
            run.generation_token,
            run.quality_token,
            run.speech_epoch,
        ):
            return "skipped_new_speech"
        if self._load_probe is None:
            return "skipped_load"
        load = await self._load_probe.snapshot()
        if not self._quality_is_current(
            run.request_id,
            run.generation_token,
            run.quality_token,
            run.speech_epoch,
        ):
            return "skipped_new_speech"
        if not self._quality_admission.permits(load, service_first_complete_latency_ms):
            return "skipped_load"
        return None

    async def _context_for_final(
        self,
        event: TranscriptEvent,
        question: AssembledQuestion | None,
    ) -> _PreparedContext:
        question_text = question.text if question is not None else event.text
        prefetch = self._prefetch
        if (
            prefetch is not None
            and prefetch.context.sources
            and (question is None or question.revision == 1)
            and _prefetch_matches(prefetch.event, event)
        ):
            return prefetch.context
        key = (*self._context_identity(event, question), _normalize(question_text))
        task = self._final_context_task
        if task is None or self._final_context_key != key:
            self._cancel_final_context()
            task = asyncio.create_task(
                self._prepare_context(question_text, confirm_empty=True),
                name=f"final-context-{event.utterance_id}",
            )
            self._final_context_key = key
            self._final_context_task = task
            self._context_tasks.add(task)
            task.add_done_callback(self._final_context_finished)
        return await asyncio.shield(task)

    async def _prepare_context(self, text: str, *, confirm_empty: bool = False) -> _PreparedContext:
        query = await self._embedding_provider.embed_query(text)
        memory_result, retrieval_result = await asyncio.gather(
            self._meeting_memory.recall(query, token_budget=500),
            self._retrieve_with_diagnostic(query),
            return_exceptions=True,
        )
        memory = (
            memory_result
            if isinstance(memory_result, MeetingRecallSet)
            else MeetingRecallSet((), (), None)
        )
        if isinstance(retrieval_result, BaseException):
            retrieval_available = False
            sources: tuple[SourceRef, ...] = ()
            retrieval_diagnostic = None
        else:
            retrieval_available = True
            sources = retrieval_result.sources
            retrieval_diagnostic = retrieval_result.diagnostic
            if confirm_empty and not sources:
                try:
                    confirmed = await self._retrieve_with_diagnostic(query)
                except Exception:
                    pass
                else:
                    sources = confirmed.sources
                    retrieval_diagnostic = confirmed.diagnostic
        return _PreparedContext(
            query,
            memory,
            sources,
            retrieval_available,
            retrieval_diagnostic,
        )

    async def _retrieve_with_diagnostic(self, query: EmbeddedQuery) -> DiagnosticRetrievalResult:
        retriever = self._retriever
        if isinstance(retriever, DiagnosticRetriever):
            return await retriever.query_with_diagnostic(query)
        return DiagnosticRetrievalResult(tuple(await retriever.query(query)), None)

    def _suggestion(
        self,
        trigger: TranscriptEvent,
        question: AssembledQuestion | None,
        delta: GenerationDelta,
        memory: MeetingRecallSet,
        *,
        generation_pass: Literal["initial", "quality"],
    ) -> SuggestionEvent:
        refs_by_id = {recall.ref_id: recall for recall in memory.recalls}
        meeting_refs = tuple(
            MeetingRef(
                ref_id=identifier,
                session_id=refs_by_id[identifier].session_id,
                utterance_id=refs_by_id[identifier].utterance_id,
                capture_end_monotonic_ns=refs_by_id[identifier].capture_end_monotonic_ns,
                channel=refs_by_id[identifier].channel,
            )
            for identifier in delta.meeting_ref_ids
            if identifier in refs_by_id
        )
        knowledge_ids = tuple(
            identifier
            for identifier in delta.knowledge_source_ids
            if identifier in {"S1", "S2", "S3", "S4", "S5"}
        )
        return SuggestionEvent.model_validate(
            {
                "protocol_version": 1,
                "type": "suggestion_final" if delta.type == "final" else "suggestion_delta",
                "session_id": trigger.session_id,
                "utterance_id": trigger.utterance_id,
                "revision": trigger.revision,
                "request_id": delta.request_id,
                "service_emitted_monotonic_ns": self._clock.monotonic_ns(),
                "text": delta.text,
                "evidence_status": (
                    EvidenceStatus.GROUNDED
                    if knowledge_ids
                    else EvidenceStatus.NO_KNOWLEDGE_EVIDENCE
                ),
                "knowledge_source_ids": knowledge_ids,
                "meeting_refs": meeting_refs,
                "degraded": delta.degraded,
                "generation_pass": generation_pass,
                "generation_origin": delta.generation_origin,
                "llm_attempted": delta.llm_attempted,
                "llm_succeeded": delta.llm_succeeded,
                "end_sequence": trigger.end_sequence,
                "assembly_id": (
                    question.assembly_id if question is not None else None
                ),
                "assembly_revision": (
                    question.revision if question is not None else None
                ),
                "assembled_question": (
                    question.text if question is not None else None
                ),
            }
        )

    def _invalidate_active(self) -> None:
        self._cancel_quality()
        if self._active_token is not None:
            self._active_token.cancel()
        if self._active_task is not None and self._active_task is not asyncio.current_task():
            self._active_task.cancel()
        self._active_token = None
        self._active_task = None
        self._latest_request_id = None
        self._latest_trigger = None

    def _cancel_final_context(self) -> None:
        task = self._final_context_task
        self._final_context_key = None
        self._final_context_task = None
        if task is not None and not task.done():
            task.cancel()

    def _final_context_finished(self, task: asyncio.Task[_PreparedContext]) -> None:
        self._context_tasks.discard(task)
        failed = task.cancelled() or task.exception() is not None
        if failed and self._final_context_task is task:
            self._final_context_key = None
            self._final_context_task = None

    def _generation_finished(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if self._active_task is task:
            self._active_task = None

    def _quality_finished(self, task: asyncio.Task[None], run: _QualityRun) -> None:
        if not run.finalization_started:
            if run.speech_epoch != self._speech_epoch:
                run.outcome = "skipped_new_speech"
            self._schedule_quality_finalization(run)
        self._tasks.discard(task)
        if self._quality_task is task:
            self._quality_task = None
            self._quality_token = None
            self._quality_run = None

    def _schedule_quality_finalization(self, run: _QualityRun) -> None:
        if run.finalization_started:
            return
        run.finalization_started = True
        task = asyncio.create_task(
            self._finalize_quality_run(run),
            name=f"quality-finalize-{run.request_id}",
        )
        self._quality_finalizations.add(task)
        task.add_done_callback(self._quality_finalization_finished)

    async def _finalize_quality_run(self, run: _QualityRun) -> None:
        try:
            persisted = await self._persist_or_defer_suggestion(
                run.event,
                run.question,
                run.selected,
                run.request,
            )
        except Exception:
            persisted = False
        if not persisted and run.outcome == "applied":
            run.outcome = "skipped_persist"
        self._record_quality_outcome(run.request_id, run.outcome)

    def _quality_finalization_finished(self, task: asyncio.Task[None]) -> None:
        self._quality_finalizations.discard(task)

    async def _drain_cancelled_work(self) -> None:
        tasks = tuple(self._tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        context_tasks = tuple(self._context_tasks)
        if context_tasks:
            await asyncio.gather(*context_tasks, return_exceptions=True)
        await self._drain_quality_finalizations()

    async def _drain_quality_finalizations(self) -> None:
        while self._quality_finalizations:
            tasks = tuple(self._quality_finalizations)
            await asyncio.gather(*tasks, return_exceptions=True)
            self._quality_finalizations.difference_update(tasks)

    def _observe_speech(self, event: TranscriptEvent) -> None:
        marker = (
            event.session_id,
            event.utterance_id,
            event.revision,
            event.type,
            event.capture_end_monotonic_ns,
            event.text,
        )
        if self._last_speech_marker.get(event.channel) == marker:
            return
        self._last_speech_marker[event.channel] = marker
        self._speech_epoch += 1
        self._cancel_quality()

    def _cancel_quality(self) -> None:
        if self._quality_token is not None:
            self._quality_token.cancel()
        if self._quality_task is not None and self._quality_task is not asyncio.current_task():
            self._quality_task.cancel()

    def _quality_is_current(
        self,
        request_id: str,
        generation_token: CancellationToken,
        quality_token: CancellationToken,
        speech_epoch: int,
    ) -> bool:
        return (
            speech_epoch == self._speech_epoch
            and not quality_token.cancelled
            and self._is_current(request_id, generation_token)
        )

    def _coordinator_status(
        self,
        status: str,
        request_id: str,
        question: AssembledQuestion | None,
        *,
        knowledge_source_ids: tuple[str, ...] = (),
        sources: tuple[SourceRef, ...] = (),
        retrieval_diagnostic: RetrievalDiagnostic | None = None,
    ) -> CoordinatorStatus:
        return CoordinatorStatus(
            status=status,
            request_id=request_id,
            knowledge_source_ids=knowledge_source_ids,
            sources=sources,
            retrieval_diagnostic=retrieval_diagnostic,
            assembly_id=question.assembly_id if question is not None else None,
            assembly_revision=question.revision if question is not None else None,
            assembled_question=question.text if question is not None else None,
        )

    @staticmethod
    def _context_identity(
        event: TranscriptEvent,
        question: AssembledQuestion | None,
    ) -> tuple[object, ...]:
        if question is not None:
            return (question.session_id, question.assembly_id, question.revision)
        return (event.session_id, event.utterance_id, event.revision)

    def _question_for_trigger(self, event: TranscriptEvent) -> AssembledQuestion | None:
        question = self._last_question
        if question is None:
            return None
        trigger = question.trigger
        if (
            trigger.session_id,
            trigger.utterance_id,
            trigger.revision,
        ) != (
            event.session_id,
            event.utterance_id,
            event.revision,
        ):
            return None
        return question

    def _schedule_assembly_seal(self, question: AssembledQuestion) -> None:
        assembler = self._question_assembler
        if assembler is None:
            return
        self._cancel_assembly_seal()
        task = asyncio.create_task(
            self._seal_question_after_deadline(question),
            name=f"assembly-seal-{question.assembly_id}-{question.revision}",
        )
        self._assembly_seal_task = task
        task.add_done_callback(self._assembly_seal_finished)

    async def _seal_question_after_deadline(self, question: AssembledQuestion) -> None:
        assembler = self._question_assembler
        if assembler is None:
            return
        absolute_deadline_ns = (
            question.opened_service_monotonic_ns
            + assembler.config.max_span_ms * 1_000_000
        )
        while True:
            latest_activity_ns = max(
                question.last_observed_service_monotonic_ns,
                self._last_remote_audio_activity_ns,
            )
            activity_deadline_ns = (
                latest_activity_ns
                + assembler.config.continuation_window_ms * 1_000_000
            )
            deadline_ns = min(activity_deadline_ns, absolute_deadline_ns)
            await self._clock.sleep_until(deadline_ns)
            current = assembler.open_question
            if (
                current is None
                or current.assembly_id != question.assembly_id
                or current.revision != question.revision
            ):
                return
            refreshed_activity_deadline_ns = (
                max(
                    question.last_observed_service_monotonic_ns,
                    self._last_remote_audio_activity_ns,
                )
                + assembler.config.continuation_window_ms * 1_000_000
            )
            refreshed_deadline_ns = min(
                refreshed_activity_deadline_ns,
                absolute_deadline_ns,
            )
            if self._clock.monotonic_ns() < refreshed_deadline_ns:
                continue
            break
        reason = (
            SealReason.MAX_SPAN
            if self._clock.monotonic_ns() >= absolute_deadline_ns
            else SealReason.CONTINUATION_TIMEOUT
        )
        sealed = assembler.seal_if_current(
            question.assembly_id,
            question.revision,
            reason,
        )
        if sealed is not None:
            await self._on_question_sealed(sealed)

    def _cancel_assembly_seal(self) -> asyncio.Task[None] | None:
        task = self._assembly_seal_task
        self._assembly_seal_task = None
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
        return task

    def _assembly_seal_finished(self, task: asyncio.Task[None]) -> None:
        if self._assembly_seal_task is task:
            self._assembly_seal_task = None
        if not task.cancelled():
            task.exception()

    async def _seal_open_question(self, reason: SealReason) -> None:
        assembler = self._question_assembler
        if assembler is None:
            return
        task = self._cancel_assembly_seal()
        if task is not None and task is not asyncio.current_task():
            await asyncio.gather(task, return_exceptions=True)
        sealed = assembler.seal(reason)
        if sealed is not None:
            await self._on_question_sealed(sealed)

    async def _on_question_sealed(self, question: AssembledQuestion) -> None:
        self._sealed_question_revisions.add((question.assembly_id, question.revision))
        self._last_question = question
        self._record_assembly_seal(question)
        pending = self._pending_persistence
        if pending is None or pending.question.assembly_id != question.assembly_id:
            return
        self._pending_persistence = None
        if pending.question.revision != question.revision:
            return
        await self._persist_suggestion(
            pending.event,
            pending.suggestion,
            pending.request,
        )

    def _schedule_sealed_flush(self, question: AssembledQuestion) -> None:
        task = asyncio.create_task(
            self._on_question_sealed(question),
            name=f"assembly-flush-{question.assembly_id}-{question.revision}",
        )
        self._tasks.add(task)
        task.add_done_callback(self._generation_finished)

    async def _persist_or_defer_suggestion(
        self,
        event: TranscriptEvent,
        question: AssembledQuestion | None,
        suggestion: SuggestionEvent,
        request: GenerationRequest,
    ) -> bool:
        assembler = self._question_assembler
        if assembler is None or question is None:
            return await self._persist_suggestion(event, suggestion, request)
        key = (question.assembly_id, question.revision)
        if key in self._sealed_question_revisions:
            return await self._persist_suggestion(event, suggestion, request)
        current = assembler.current
        if current is None:
            return False
        if current.assembly_id != question.assembly_id:
            return False
        if current.revision != question.revision:
            return False
        if current.state is AssemblyState.SEALED:
            self._sealed_question_revisions.add(key)
            return await self._persist_suggestion(event, suggestion, request)
        self._pending_persistence = _PendingPersistence(
            event,
            question,
            suggestion,
            request,
        )
        return True

    async def _persist_suggestion(
        self,
        event: TranscriptEvent,
        suggestion: SuggestionEvent,
        request: GenerationRequest,
    ) -> bool:
        if self._meeting_store is None or event.type != "transcript_final":
            return True
        cited = tuple(
            source
            for identifier in suggestion.knowledge_source_ids
            for source in request.sources
            if source.source_id == identifier
        )
        persisted = await self._meeting_store.append_suggestion(suggestion, source_refs=cited)
        if not persisted:
            return False
        self._meeting_memory.rebase_generation(self._meeting_store.ledger_generation)
        return True

    def _record_quality_outcome(self, request_id: str, outcome: str) -> None:
        metrics = self._metrics
        if metrics is None:
            return
        metrics.record_nowait(
            MetricRecord(
                request_id=request_id,
                stage="quality_pass",
                monotonic_ns=self._clock.monotonic_ns(),
                status=outcome,
            )
        )

    def _record_assembly_decision(
        self,
        question: AssembledQuestion,
        reason: str,
    ) -> None:
        metrics = self._metrics
        if metrics is None:
            return
        metrics.record_nowait(
            MetricRecord(
                correlation_id=question.assembly_id,
                stage="question_assembly",
                monotonic_ns=self._clock.monotonic_ns(),
                item_count=question.revision,
                status=reason,
            )
        )

    def _record_assembly_seal(self, question: AssembledQuestion) -> None:
        metrics = self._metrics
        if metrics is None or question.seal_reason is None:
            return
        metrics.record_nowait(
            MetricRecord(
                correlation_id=question.assembly_id,
                stage="question_assembly_seal",
                monotonic_ns=self._clock.monotonic_ns(),
                item_count=question.revision,
                status=question.seal_reason.value,
            )
        )

    def _record_service_first_visible_draft(
        self,
        trigger: TranscriptEvent,
        suggestion: SuggestionEvent,
    ) -> None:
        metrics = self._metrics
        started = trigger.service_emitted_monotonic_ns
        ended = suggestion.service_emitted_monotonic_ns
        if metrics is None or ended < started:
            return
        metrics.record_nowait(
            MetricRecord(
                request_id=suggestion.request_id,
                stage="service_first_visible_draft",
                started_monotonic_ns=started,
                ended_monotonic_ns=ended,
                duration_ms=(ended - started) / 1_000_000,
                status=(
                    "cloud_streaming"
                    if suggestion.generation_origin is GenerationOrigin.CLOUD_STREAMING
                    else "complete_sentence"
                ),
            )
        )

    def _is_current(self, request_id: str, token: CancellationToken) -> bool:
        return (
            not token.cancelled
            and self._latest_request_id == request_id
            and self._active_token is token
        )

    async def _emit(self, value: SuggestionEvent | CoordinatorStatus) -> object:
        result = self._event_sink(value)
        if inspect.isawaitable(result):
            return await result
        return result

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("realtime coordinator is closed")


def _normalize(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _detach_generation_task(task: asyncio.Task[GenerationDelta | None]) -> None:
    task.cancel()
    task.add_done_callback(_consume_generation_task)


def _consume_generation_task(task: asyncio.Task[GenerationDelta | None]) -> None:
    if not task.cancelled():
        task.exception()


def _prefetch_matches(partial: TranscriptEvent, final: TranscriptEvent) -> bool:
    if (
        partial.session_id != final.session_id
        or partial.channel != final.channel
        or partial.start_sequence != final.start_sequence
    ):
        return False
    left, right = _normalize(partial.text), _normalize(final.text)
    return bool(left) and left == right


def _service_latency_ms(event: TranscriptEvent, suggestion: SuggestionEvent) -> float | None:
    transcript_emitted = event.service_emitted_monotonic_ns
    emitted = suggestion.service_emitted_monotonic_ns
    if emitted < transcript_emitted:
        return None
    return (emitted - transcript_emitted) / 1_000_000


def _local_provisional_delta(
    request: GenerationRequest,
    *,
    retrieval_available: bool,
) -> GenerationDelta:
    source = request.sources[0] if request.sources else None
    chinese = request.language == "zh" or (
        request.language == "auto" and _contains_cjk(request.question_text)
    )
    degraded = not retrieval_available
    if not retrieval_available:
        text = (
            "知识库检索暂不可用；以下仅为临时提示。"
            if chinese
            else "Knowledge retrieval is temporarily unavailable; this is only a provisional prompt."
        )
        source_ids: tuple[str, ...] = ()
    elif source is None:
        text = (
            "知识库暂未找到匹配证据；先核对问题范围。"
            if chinese
            else "No matching knowledge evidence yet; verify the question scope."
        )
        source_ids = ()
    else:
        excerpt = _bounded_excerpt(source.content or source.title, chinese=chinese)
        prefix = "知识库速答：" if chinese else "Quick knowledge draft: "
        text = prefix + excerpt
        source_ids = (source.source_id,)
    return GenerationDelta(
        type="delta",
        request_id=request.request_id,
        text=text,
        knowledge_source_ids=source_ids,
        meeting_ref_ids=(),
        degraded=degraded,
        status=("provisional_local_retrieval_unavailable" if degraded else "provisional_local"),
        generation_origin="local_provisional",
        llm_attempted=False,
        llm_succeeded=False,
    )


def _generation_deadline_delta(
    request: GenerationRequest,
    *,
    retrieval_available: bool,
) -> GenerationDelta:
    fallback = _local_provisional_delta(
        request,
        retrieval_available=retrieval_available,
    )
    return GenerationDelta(
        type="final",
        request_id=request.request_id,
        text=fallback.text,
        knowledge_source_ids=fallback.knowledge_source_ids,
        meeting_ref_ids=(),
        degraded=fallback.degraded,
        status="coordinator_generation_fallback",
        generation_origin=(
            "local_grounding_fallback" if retrieval_available else "local_retrieval_fallback"
        ),
        llm_attempted=True,
        llm_succeeded=False,
    )


def _finalize_visible_cloud_delta(suggestion: SuggestionEvent) -> GenerationDelta:
    complete = suggestion.generation_origin is GenerationOrigin.CLOUD_GROUNDED
    return GenerationDelta(
        type="final",
        request_id=suggestion.request_id,
        text=suggestion.text,
        knowledge_source_ids=suggestion.knowledge_source_ids if complete else (),
        meeting_ref_ids=(
            tuple(reference.ref_id for reference in suggestion.meeting_refs) if complete else ()
        ),
        degraded=not complete,
        status=(
            "coordinator_deadline_after_cloud_answer"
            if complete
            else "generation_interrupted"
        ),
        generation_origin=("cloud_grounded" if complete else "local_grounding_fallback"),
        llm_attempted=True,
        llm_succeeded=complete,
    )


def _normalize_final_delta(
    delta: GenerationDelta,
    request: GenerationRequest,
    *,
    retrieval_available: bool,
) -> GenerationDelta:
    normalized = _normalize_healthy_cloud_delta(delta, request)
    if normalized is not None:
        return normalized
    fallback = _local_provisional_delta(
        request,
        retrieval_available=retrieval_available,
    )
    return GenerationDelta(
        type="final",
        request_id=request.request_id,
        text=fallback.text,
        knowledge_source_ids=fallback.knowledge_source_ids,
        meeting_ref_ids=(),
        degraded=fallback.degraded,
        status=(
            "local_final_retrieval_unavailable"
            if fallback.degraded
            else "local_final_grounding_fallback"
        ),
        generation_origin=(
            "local_input_fallback"
            if delta.generation_origin == "local_input_fallback"
            else "local_retrieval_fallback"
            if not retrieval_available
            else "local_grounding_fallback"
        ),
        llm_attempted=delta.llm_attempted,
        llm_succeeded=delta.llm_succeeded,
    )


def _preserve_interrupted_visible_prefix(
    delta: GenerationDelta,
    request: GenerationRequest,
    published_cloud_deltas: Sequence[SuggestionEvent],
) -> GenerationDelta | None:
    visible_prefixes = tuple(
        suggestion
        for suggestion in published_cloud_deltas
        if suggestion.generation_origin is GenerationOrigin.CLOUD_STREAMING
    )
    has_complete_cloud_delta = any(
        suggestion.generation_origin is GenerationOrigin.CLOUD_GROUNDED
        for suggestion in published_cloud_deltas
    )
    if (
        len(visible_prefixes) != 1
        or has_complete_cloud_delta
        or delta.type != "final"
        or delta.status != "generation_interrupted"
        or delta.generation_origin != "local_grounding_fallback"
        or not delta.degraded
        or not delta.llm_attempted
        or delta.llm_succeeded
        or delta.knowledge_source_ids
        or delta.meeting_ref_ids
        or delta.text != visible_prefixes[0].text
    ):
        return None
    return GenerationDelta(
        type="final",
        request_id=request.request_id,
        text=visible_prefixes[0].text,
        knowledge_source_ids=(),
        meeting_ref_ids=(),
        degraded=True,
        status="generation_interrupted",
        generation_origin="local_grounding_fallback",
        llm_attempted=True,
        llm_succeeded=False,
    )


def _normalize_healthy_cloud_delta(
    delta: GenerationDelta,
    request: GenerationRequest,
) -> GenerationDelta | None:
    allowed_sources = {source.source_id for source in request.sources}
    allowed_meeting: set[str] = {recall.ref_id for recall in request.meeting_recalls}
    streaming_prefix = delta.type == "delta" and delta.status == "streaming_prefix"
    if streaming_prefix:
        cleaned = sanitize_streaming_prefix(delta.text)
    else:
        cleaned = sanitize_citations(
            delta.text,
            allowed=allowed_sources,
            allowed_meeting=allowed_meeting,
        )
        cleaned = " ".join(cleaned.split()).strip()
    if cleaned is None:
        return None
    answer_end = cleaned.rstrip("\"'”’）)]")
    healthy_streaming = (
        streaming_prefix
        and not delta.degraded
        and delta.generation_origin == "cloud_streaming"
        and delta.llm_attempted
        and not delta.llm_succeeded
        and not delta.knowledge_source_ids
        and not delta.meeting_ref_ids
    )
    healthy_complete = (
        not streaming_prefix
        and not delta.degraded
        and delta.generation_origin == "cloud_grounded"
        and delta.llm_attempted
        and delta.llm_succeeded
        and answer_end.endswith(("。", "！", "？", ".", "!", "?"))
    )
    if any(character.isalnum() for character in cleaned) and (
        healthy_streaming or healthy_complete
    ):
        knowledge_ids = (
            ()
            if streaming_prefix
            else tuple(
                identifier
                for identifier in ("S1", "S2", "S3", "S4", "S5")
                if f"[{identifier}]" in cleaned
            )
        )
        meeting_ids = (
            ()
            if streaming_prefix
            else tuple(
                identifier
                for identifier in ("M1", "M2", "M3", "M4")
                if f"[{identifier}]" in cleaned
            )
        )
        return GenerationDelta(
            type=delta.type,
            request_id=request.request_id,
            text=cleaned,
            knowledge_source_ids=knowledge_ids,
            meeting_ref_ids=meeting_ids,
            degraded=False,
            status=delta.status,
            generation_origin=("cloud_streaming" if streaming_prefix else "cloud_grounded"),
            llm_attempted=True,
            llm_succeeded=not streaming_prefix,
        )
    return None


def _bounded_excerpt(value: str, *, chinese: bool, limit: int = 240) -> str:
    normalized = " ".join(value.split())
    fallback = "已找到相关证据。" if chinese else "Relevant evidence found."
    if not normalized:
        return fallback
    boundaries = [
        index + 1
        for marker in ("。", "！", "？", ".", "!", "?")
        if 0 <= (index := normalized.find(marker)) < limit
    ]
    end = min(boundaries, default=min(len(normalized), max(1, limit - 1)))
    excerpt = normalized[:end].strip()
    if not excerpt:
        return fallback
    excerpt = excerpt.rstrip(" ,，;；:")
    if excerpt.endswith(("。", "！", "？", ".", "!", "?")):
        return excerpt
    return excerpt + ("。" if chinese else ".")


def _contains_cjk(value: str) -> bool:
    return any("\u3400" <= character <= "\u9fff" for character in value)


__all__ = [
    "AnswerSemanticComparator",
    "CoordinatorStatus",
    "EmbeddingAnswerSemanticComparator",
    "LoadProbe",
    "LoadSnapshot",
    "QualityAdmission",
    "RealtimeCoordinator",
]
