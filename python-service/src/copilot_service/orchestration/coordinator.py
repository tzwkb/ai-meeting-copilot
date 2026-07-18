from __future__ import annotations

import asyncio
import inspect
import re
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Protocol, cast

from copilot_service.clock import Clock, SystemClock
from copilot_service.domain.cancellation import CancellationToken
from copilot_service.domain.meeting_memory import (
    MeetingMemorySnapshotV1,
    TranscriptLedgerStateV1,
)
from copilot_service.domain.models import (
    AudioChannel,
    EvidenceStatus,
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
from copilot_service.orchestration.meeting_memory import (
    MeetingAppendReservation,
    MeetingRecallSet,
)
from copilot_service.providers.protocols import EmbeddedQuery, EmbeddingProvider
from copilot_service.speech.pipeline import ProcessedTranscript
from copilot_service.vector.models import SourceRef


_SPECIAL = re.compile(
    r"(?i:\b(?:no|not|never|without|cannot|can't|won't)\b)|不|没|无|非|\d+(?:[./:-]\d+)*|\b[A-Z][A-Z0-9_-]{2,}\b"
)


class Retriever(Protocol):
    async def query(self, prepared: EmbeddedQuery) -> Sequence[SourceRef]: ...


class Generator(Protocol):
    def stream(
        self, request: GenerationRequest, cancellation: CancellationToken
    ) -> AsyncIterator[GenerationDelta]: ...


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

    async def recall(
        self, query: EmbeddedQuery, token_budget: int
    ) -> MeetingRecallSet: ...

    async def compact_if_idle(self) -> MeetingMemorySnapshotV1 | None: ...


@dataclass(frozen=True, slots=True)
class CoordinatorStatus:
    status: str
    request_id: str | None = None
    knowledge_source_ids: tuple[str, ...] = ()
    sources: tuple[SourceRef, ...] = ()


@dataclass(frozen=True, slots=True)
class _PreparedContext:
    query: EmbeddedQuery | None
    memory: MeetingRecallSet
    sources: tuple[SourceRef, ...]
    retrieval_available: bool = True


@dataclass(frozen=True, slots=True)
class _Prefetch:
    event: TranscriptEvent
    context: _PreparedContext
    completed_monotonic_ns: int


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
        material_change_threshold: float = 0.92,
    ) -> None:
        if language not in {"auto", "zh", "en"}:
            raise ValueError("unsupported answer language")
        if not 0 <= material_change_threshold <= 1:
            raise ValueError("material-change threshold must be between zero and one")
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
        self._material_change_threshold = material_change_threshold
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
        self._last_generation_context: tuple[
            tuple[object, str, int], _PreparedContext
        ] | None = None
        self._speech_epoch = 0
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    @property
    def latest_request_id(self) -> str | None:
        return self._latest_request_id

    async def on_transcript(
        self, value: TranscriptEvent | ProcessedTranscript
    ) -> None:
        self._require_open()
        if isinstance(value, ProcessedTranscript):
            processed: ProcessedTranscript | None = value
            event = value.event
        else:
            processed = None
            event = value
        if event.channel is AudioChannel.REMOTE:
            self._speech_epoch += 1
            identity = (event.session_id, event.utterance_id, event.revision)
            if self._latest_trigger is not None and identity != self._latest_trigger:
                self._invalidate_active()
                await self._emit(CoordinatorStatus("processing_new_utterance"))
        if event.type == "transcript_partial":
            if event.channel is AudioChannel.REMOTE:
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
            self._meeting_memory.rebase_generation(
                self._meeting_store.ledger_generation
            )
        if event.channel is AudioChannel.ME:
            return
        self._last_remote_final = event
        self._stable_remote = event
        self._stable_since_ns = self._clock.monotonic_ns()
        should_generate = processed is None or processed.should_generate
        if should_generate:
            self._start_generation(event)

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

    def force_generate(self, request_id: str | None = None) -> str | None:
        self._require_open()
        event = self._stable_remote or self._last_remote_final
        if event is None:
            return None
        return self._start_generation(event, request_id=request_id)

    def regenerate(self, language: str) -> str | None:
        self.set_language(language)
        event = self._last_remote_final or self._stable_remote
        if event is None:
            return None
        identity = (event.session_id, event.utterance_id, event.revision)
        cached = self._last_generation_context
        context = cached[1] if cached is not None and cached[0] == identity else None
        return self._start_generation(event, prepared=context)

    def set_language(self, language: str) -> None:
        if language not in {"auto", "zh", "en"}:
            raise ValueError("unsupported answer language")
        self._language = language

    async def checkpoint(self, *, cancel_generation: bool) -> None:
        self._require_open()
        if cancel_generation:
            self._invalidate_active()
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
        self._stable_since_ns = self._clock.monotonic_ns() if event is not None else 0

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._invalidate_active()
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        snapshot = await self._meeting_memory.compact_if_idle()
        if snapshot is not None and self._meeting_store is not None:
            await self._meeting_store.update_memory_snapshot(
                snapshot, self._meeting_store.ledger_generation
            )

    def _start_generation(
        self,
        event: TranscriptEvent,
        *,
        prepared: _PreparedContext | None = None,
        request_id: str | None = None,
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
        speech_epoch = self._speech_epoch
        task = asyncio.create_task(
            self._run_generation(
                event, resolved_request_id, token, speech_epoch, prepared=prepared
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
        request_id: str,
        token: CancellationToken,
        speech_epoch: int,
        *,
        prepared: _PreparedContext | None,
    ) -> None:
        if prepared is None:
            await self._emit(CoordinatorStatus("started", request_id))
            try:
                context = await self._context_for_final(event)
            except Exception:
                context = _PreparedContext(
                    None,
                    MeetingRecallSet((), (), None),
                    (),
                    False,
                )
        else:
            await self._emit(CoordinatorStatus("started", request_id))
            context = prepared
        if not self._is_current(request_id, token):
            return
        await self._emit(
            CoordinatorStatus(
                "complete" if context.retrieval_available else "unavailable",
                request_id,
                tuple(source.source_id for source in context.sources),
                context.sources,
            )
        )
        self._last_generation_context = (
            (event.session_id, event.utterance_id, event.revision),
            context,
        )
        recent = tuple(
            turn
            for turn in context.memory.recent_turns
            if (turn.session_id, turn.utterance_id)
            != (event.session_id, event.utterance_id)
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
        )
        final_event: SuggestionEvent | None = None
        async for delta in self._generator.stream(request, token):
            if not self._is_current(request_id, token):
                return
            suggestion = self._suggestion(event, delta, context.memory)
            await self._emit(suggestion)
            if delta.type == "final":
                final_event = suggestion
        if final_event is None or not self._is_current(request_id, token):
            return
        if self._meeting_store is not None and event.type == "transcript_final":
            cited = tuple(
                source
                for identifier in final_event.knowledge_source_ids
                for source in context.sources
                if source.source_id == identifier
            )
            await self._meeting_store.append_suggestion(
                final_event, source_refs=cited
            )
            self._meeting_memory.rebase_generation(
                self._meeting_store.ledger_generation
            )
        snapshot = await self._meeting_memory.compact_if_idle()
        if snapshot is not None and self._meeting_store is not None:
            await self._meeting_store.update_memory_snapshot(
                snapshot, self._meeting_store.ledger_generation
            )
        if self._adaptive_quality_enabled and self._is_current(request_id, token):
            task = asyncio.create_task(
                self._run_quality_pass(
                    event, final_event, request_id, token, speech_epoch
                ),
                name=f"quality-{request_id}",
            )
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _run_quality_pass(
        self,
        event: TranscriptEvent,
        fast: SuggestionEvent,
        request_id: str,
        token: CancellationToken,
        speech_epoch: int,
    ) -> None:
        await asyncio.sleep(0)
        if speech_epoch != self._speech_epoch or not self._is_current(request_id, token):
            return
        context = await self._prepare_context(event.text)
        if speech_epoch != self._speech_epoch or not self._is_current(request_id, token):
            return
        request = GenerationRequest(
            request_id=request_id,
            current_utterance=event,
            recent_turns=context.memory.recent_turns,
            meeting_recalls=context.memory.recalls,
            sources=context.sources,
            language=cast(LanguageMode, self._language),
            limits=self._context_limits,
        )
        quality: SuggestionEvent | None = None
        async for delta in self._quality_generator.stream(request, token):
            if delta.type == "final":
                quality = self._suggestion(event, delta, context.memory)
        if quality is None or not self._is_current(request_id, token):
            return
        similarity = SequenceMatcher(
            None, _normalize(fast.text), _normalize(quality.text), autojunk=False
        ).ratio()
        if (
            quality.knowledge_source_ids != fast.knowledge_source_ids
            or similarity < self._material_change_threshold
        ):
            await self._emit(quality)

    async def _context_for_final(self, event: TranscriptEvent) -> _PreparedContext:
        prefetch = self._prefetch
        if prefetch is not None and _prefetch_matches(prefetch.event, event):
            return prefetch.context
        return await self._prepare_context(event.text)

    async def _prepare_context(self, text: str) -> _PreparedContext:
        query = await self._embedding_provider.embed_query(text)
        memory_result, source_result = await asyncio.gather(
            self._meeting_memory.recall(query, token_budget=500),
            self._retriever.query(query),
            return_exceptions=True,
        )
        memory = (
            memory_result
            if isinstance(memory_result, MeetingRecallSet)
            else MeetingRecallSet((), (), None)
        )
        if isinstance(source_result, BaseException):
            retrieval_available = False
            sources: tuple[SourceRef, ...] = ()
        else:
            retrieval_available = True
            sources = tuple(source_result)
        return _PreparedContext(query, memory, sources, retrieval_available)

    def _suggestion(
        self,
        trigger: TranscriptEvent,
        delta: GenerationDelta,
        memory: MeetingRecallSet,
    ) -> SuggestionEvent:
        refs_by_id = {recall.ref_id: recall for recall in memory.recalls}
        meeting_refs = tuple(
            MeetingRef(
                ref_id=identifier,
                session_id=refs_by_id[identifier].session_id,
                utterance_id=refs_by_id[identifier].utterance_id,
                capture_end_monotonic_ns=refs_by_id[
                    identifier
                ].capture_end_monotonic_ns,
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
                "end_sequence": trigger.end_sequence,
            }
        )

    def _invalidate_active(self) -> None:
        if self._active_token is not None:
            self._active_token.cancel()
        if self._active_task is not None and self._active_task is not asyncio.current_task():
            self._active_task.cancel()
        self._active_token = None
        self._active_task = None
        self._latest_request_id = None
        self._latest_trigger = None

    def _generation_finished(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if self._active_task is task:
            self._active_task = None

    def _is_current(self, request_id: str, token: CancellationToken) -> bool:
        return (
            not token.cancelled
            and self._latest_request_id == request_id
            and self._active_token is token
        )

    async def _emit(self, value: SuggestionEvent | CoordinatorStatus) -> None:
        result = self._event_sink(value)
        if inspect.isawaitable(result):
            await result

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("realtime coordinator is closed")


def _normalize(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _prefetch_matches(partial: TranscriptEvent, final: TranscriptEvent) -> bool:
    if (
        partial.session_id != final.session_id
        or partial.channel != final.channel
        or partial.start_sequence != final.start_sequence
    ):
        return False
    left, right = _normalize(partial.text), _normalize(final.text)
    if not left or not right:
        return False
    if SequenceMatcher(None, left, right, autojunk=False).ratio() < 0.90:
        return False
    return set(_SPECIAL.findall(left)) == set(_SPECIAL.findall(right))


__all__ = ["CoordinatorStatus", "RealtimeCoordinator"]
