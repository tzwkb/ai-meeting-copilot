from __future__ import annotations

import asyncio
import contextlib
import ctypes
import http
import logging
import math
import os
from pathlib import Path
import sys
import time
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal, Protocol
from uuid import UUID

from pydantic import ValidationError
from websockets.asyncio.server import Server, ServerConnection, serve as websocket_serve
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response
from websockets.typing import Origin, Subprotocol

from copilot_service import __version__
from copilot_service.config import (
    RecoveryCatalog,
    RuntimeConfiguration,
    RuntimeConfigurationError,
    RuntimeConfigurator,
)
from copilot_service.domain.models import (
    ArchiveRecoveredMeetingCommand,
    AudioAckEvent,
    AudioChannel,
    AudioResetAckEvent,
    CheckpointEvent,
    CheckpointRestoredEvent,
    ClientCommand,
    ConfigAppliedEvent,
    ConfigureRuntimeCommand,
    EndSessionCommand,
    ErrorEvent,
    ForceGenerateCommand,
    HeartbeatAckEvent,
    HeartbeatCommand,
    HelloCommand,
    ListRecoverableMeetingsCommand,
    PauseSessionCommand,
    ReadyEvent,
    RecoverableMeetingsEvent,
    ResetAudioStreamCommand,
    ResourceCloseBarrierCommand,
    ResourceCloseBarrierEvent,
    ResourceSnapshotCommand,
    ResourceSnapshotEvent,
    ResumeCheckpointCommand,
    ResumeRecoveredMeetingCommand,
    SequenceCursor,
    ServerEvent,
    SetLanguageCommand,
    StartSessionCommand,
    SuggestionCursor,
    SuggestionEvent,
    TranscriptEvent,
)
from copilot_service.ipc.audio_frame import AudioFrameFlag, AudioFrameHeader, decode_frame
from copilot_service.ipc.auth import (
    EXPECTED_ORIGIN,
    EXPECTED_SUBPROTOCOL,
    Handshake,
    authorize,
)
from copilot_service.ipc.messages import (
    CLIENT_COMMAND_ADAPTER,
    SERVER_EVENT_ADAPTER,
)
from copilot_service.metrics.schema import MetricRecord
from copilot_service.storage.meeting_markdown import RecoveredMeeting
from copilot_service.storage.meeting_store import MeetingRecoveryError


PROTOCOL_VERSION: Literal[1] = 1
MAX_MESSAGE_BYTES = 16 * 1024
DEFAULT_AUDIO_QUEUE_CAPACITY = 100
DEFAULT_OUTBOUND_QUEUE_CAPACITY = 256
_SENDER_CLOSE_TIMEOUT_SECONDS = 0.05
_RESOURCE_BARRIER_DRAIN_TIMEOUT_SECONDS = 1.0
_ESSENTIAL_EVENT_TYPES = {
    "audio_ack",
    "audio_reset_ack",
    "checkpoint",
    "checkpoint_restored",
    "config_applied",
    "degraded",
    "error",
    "heartbeat_ack",
    "health",
    "ready",
    "recoverable_meetings",
    "resource_close_barrier",
    "retrieval_status",
    "resource_snapshot",
    "suggestion_final",
    "transcript_final",
}


class _ProcTaskInfo(ctypes.Structure):
    _fields_ = [
        ("pti_virtual_size", ctypes.c_uint64),
        ("pti_resident_size", ctypes.c_uint64),
        ("pti_total_user", ctypes.c_uint64),
        ("pti_total_system", ctypes.c_uint64),
        ("pti_threads_user", ctypes.c_uint64),
        ("pti_threads_system", ctypes.c_uint64),
        ("pti_policy", ctypes.c_int32),
        ("pti_faults", ctypes.c_int32),
        ("pti_pageins", ctypes.c_int32),
        ("pti_cow_faults", ctypes.c_int32),
        ("pti_messages_sent", ctypes.c_int32),
        ("pti_messages_received", ctypes.c_int32),
        ("pti_syscalls_mach", ctypes.c_int32),
        ("pti_syscalls_unix", ctypes.c_int32),
        ("pti_csw", ctypes.c_int32),
        ("pti_threadnum", ctypes.c_int32),
        ("pti_numrunning", ctypes.c_int32),
        ("pti_priority", ctypes.c_int32),
    ]


def _darwin_current_process_rss_bytes() -> int:
    try:
        proc_pidinfo = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pidinfo
        proc_pidinfo.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        proc_pidinfo.restype = ctypes.c_int
        info = _ProcTaskInfo()
        size = ctypes.sizeof(info)
        copied = proc_pidinfo(os.getpid(), 4, 0, ctypes.byref(info), size)
    except (AttributeError, OSError, TypeError, ValueError) as error:
        raise RuntimeError("current process RSS unavailable") from error
    if copied != size or info.pti_resident_size <= 0:
        raise RuntimeError("current process RSS unavailable")
    return int(info.pti_resident_size)


def _linux_current_process_rss_bytes(statm_path: Path | None = None) -> int:
    try:
        fields = (statm_path or Path("/proc/self/statm")).read_text(
            encoding="ascii"
        ).split()
        resident_pages = int(fields[1])
        page_size = os.sysconf("SC_PAGE_SIZE")
    except (IndexError, OSError, UnicodeError, ValueError) as error:
        raise RuntimeError("current process RSS unavailable") from error
    if resident_pages <= 0 or page_size <= 0:
        raise RuntimeError("current process RSS unavailable")
    return resident_pages * page_size


def _current_process_rss_mib() -> float:
    if sys.platform == "darwin":
        resident_bytes = _darwin_current_process_rss_bytes()
    elif sys.platform.startswith("linux"):
        resident_bytes = _linux_current_process_rss_bytes()
    else:
        raise RuntimeError("current process RSS unavailable")
    if isinstance(resident_bytes, bool) or resident_bytes <= 0:
        raise RuntimeError("current process RSS unavailable")
    value = resident_bytes / (1024 * 1024)
    if not math.isfinite(value) or value <= 0:
        raise RuntimeError("current process RSS unavailable")
    return value


class MetricSink(Protocol):
    def record_nowait(self, record: MetricRecord) -> bool: ...


class MeetingRestorer(Protocol):
    async def restore(self, meeting_id: str) -> RecoveredMeeting: ...


@dataclass(frozen=True, slots=True)
class IngressAudioFrame:
    session_id: UUID
    header: AudioFrameHeader
    pcm_s16le: bytes

    @property
    def no_trigger(self) -> bool:
        return bool(self.header.flags & AudioFrameFlag.NO_TRIGGER)


class GatewayApplication(Protocol):
    def current_resource_queue_depth(self) -> int: ...

    async def on_configuration(self, configuration: RuntimeConfiguration) -> None: ...

    async def on_command(self, command: ClientCommand) -> Sequence[ServerEvent]: ...

    async def on_audio(self, frame: IngressAudioFrame) -> Sequence[ServerEvent]: ...

    async def on_restore(self, recovered: RecoveredMeeting) -> None: ...

    async def reset_audio(self, session_id: UUID, reason: str) -> None: ...


class NullGatewayApplication:
    def current_resource_queue_depth(self) -> int:
        return 0

    async def on_configuration(self, configuration: RuntimeConfiguration) -> None:
        del configuration

    async def on_command(self, command: ClientCommand) -> Sequence[ServerEvent]:
        del command
        return ()

    async def on_audio(self, frame: IngressAudioFrame) -> Sequence[ServerEvent]:
        del frame
        return ()

    async def on_restore(self, recovered: RecoveredMeeting) -> None:
        del recovered

    async def reset_audio(self, session_id: UUID, reason: str) -> None:
        del session_id, reason


def deterministic_utterance_id(
    channel: AudioChannel,
    first_sequence: int,
    final_sequence: int,
) -> str:
    if first_sequence < 0 or final_sequence < first_sequence:
        raise ValueError("invalid utterance sequence interval")
    return f"{channel.value}:{first_sequence}:{final_sequence}"


@dataclass(slots=True)
class ReplayGuard:
    active_session_id: UUID | None = None
    completed_cursor: SuggestionCursor | None = None
    completed_identities: set[tuple[UUID, str, int]] | None = None

    def __post_init__(self) -> None:
        if self.completed_identities is None:
            self.completed_identities = set()

    @classmethod
    def from_recovered(
        cls,
        recovered: RecoveredMeeting,
        active_session_id: UUID | None,
    ) -> ReplayGuard:
        identities = {
            (
                suggestion.session_id,
                suggestion.trigger_utterance_id,
                suggestion.trigger_revision,
            )
            for suggestion in recovered.suggestions
        }
        return cls(
            active_session_id=active_session_id,
            completed_cursor=recovered.completed_suggestion_cursor,
            completed_identities=identities,
        )

    def apply_to_replay_header(self, header: AudioFrameHeader) -> AudioFrameHeader:
        cursor = self.completed_cursor
        if (
            cursor is None
            or self.active_session_id != cursor.session_id
            or header.sequence > cursor.end_sequence
        ):
            return header
        return replace(header, flags=header.flags | int(AudioFrameFlag.NO_TRIGGER))

    def may_trigger_final(
        self,
        *,
        session_id: UUID,
        utterance_id: str,
        revision: int,
        end_sequence: int,
        no_trigger: bool = False,
    ) -> bool:
        if no_trigger:
            return False
        identities = self.completed_identities
        assert identities is not None
        if (session_id, utterance_id, revision) in identities:
            return False
        cursor = self.completed_cursor
        return not (
            cursor is not None
            and cursor.session_id == session_id
            and end_sequence <= cursor.end_sequence
        )

    def mark_completed(
        self,
        *,
        session_id: UUID,
        utterance_id: str,
        revision: int,
        end_sequence: int,
    ) -> None:
        identities = self.completed_identities
        assert identities is not None
        identities.add((session_id, utterance_id, revision))
        candidate = SuggestionCursor(
            session_id=session_id,
            trigger_utterance_id=utterance_id,
            trigger_revision=revision,
            end_sequence=end_sequence,
        )
        current = self.completed_cursor
        if self.active_session_id != session_id:
            return
        if (
            current is None
            or current.session_id != session_id
            or end_sequence >= current.end_sequence
        ):
            self.completed_cursor = candidate


@dataclass(slots=True)
class AudioSequenceWindow:
    expected_sequence: int | None = None

    def start_epoch(self) -> None:
        self.expected_sequence = 0

    def clear(self) -> None:
        self.expected_sequence = None

    def restore_after_ack(self, cursor: SequenceCursor | None) -> None:
        self.expected_sequence = cursor.sequence + 1 if cursor is not None else 0

    def reset(self, resume_from_sequence: int) -> None:
        if resume_from_sequence < 0:
            raise ValueError("resume sequence must be non-negative")
        self.expected_sequence = resume_from_sequence

    def accepts(self, sequence: int) -> bool:
        return sequence >= 0 and (
            self.expected_sequence is None or sequence == self.expected_sequence
        )

    def commit(self, sequence: int) -> None:
        if not self.accepts(sequence):
            raise ValueError("audio sequence is outside the active window")
        self.expected_sequence = sequence + 1


class AudioResetLedger:
    def __init__(self, capacity: int = 128) -> None:
        if capacity <= 0:
            raise ValueError("reset ledger capacity must be positive")
        self._capacity = capacity
        self._history: dict[
            str,
            tuple[ResetAudioStreamCommand, AudioResetAckEvent],
        ] = {}

    def clear(self) -> None:
        self._history.clear()

    def prepare(self, command: ResetAudioStreamCommand) -> AudioResetAckEvent | None:
        prior = self._history.get(command.reset_id)
        if prior is not None:
            prior_command, acknowledgement = prior
            if prior_command != command:
                raise RuntimeConfigurationError("audio_reset_id_conflict")
            return acknowledgement
        if (
            command.dropped_after_sequence is not None
            and command.resume_from_sequence <= command.dropped_after_sequence
        ):
            raise RuntimeConfigurationError("audio_reset_bounds_invalid")
        return None

    def commit(self, command: ResetAudioStreamCommand) -> AudioResetAckEvent:
        prior = self.prepare(command)
        if prior is not None:
            return prior
        acknowledgement = AudioResetAckEvent(
            protocol_version=PROTOCOL_VERSION,
            type="audio_reset_ack",
            reset_id=command.reset_id,
            session_id=command.session_id,
            resume_from_sequence=command.resume_from_sequence,
        )
        if len(self._history) >= self._capacity:
            oldest = next(iter(self._history))
            del self._history[oldest]
        self._history[command.reset_id] = (command, acknowledgement)
        return acknowledgement


def restore_checkpoint_state(
    command: ResumeCheckpointCommand,
    recovered: RecoveredMeeting,
) -> tuple[CheckpointRestoredEvent, UUID | None]:
    if command.meeting_id != recovered.meeting_id:
        raise RuntimeConfigurationError("recovery_not_found")
    if command.ledger_generation > recovered.ledger_generation:
        raise RuntimeConfigurationError("checkpoint_generation_ahead")
    if (
        command.last_audio_ack is not None
        and command.latest_silence is not None
        and command.last_audio_ack.session_id != command.latest_silence.session_id
    ):
        raise RuntimeConfigurationError("checkpoint_epoch_mismatch")
    active_session_id = (
        command.last_audio_ack.session_id
        if command.last_audio_ack is not None
        else command.latest_silence.session_id
        if command.latest_silence is not None
        else recovered.last_final_revision_cursor.session_id
        if recovered.last_final_revision_cursor is not None
        else None
    )
    return (
        CheckpointRestoredEvent(
            protocol_version=PROTOCOL_VERSION,
            type="checkpoint_restored",
            meeting_id=recovered.meeting_id,
            ledger_generation=recovered.ledger_generation,
            last_audio_ack=command.last_audio_ack,
            latest_silence=command.latest_silence,
            last_context_final=recovered.last_final_revision_cursor,
            last_suggestion=recovered.completed_suggestion_cursor,
        ),
        active_session_id,
    )


@dataclass(slots=True)
class _QueuedEvent:
    event: ServerEvent
    delivered: asyncio.Future[bool]


def _coalescing_key(event: ServerEvent) -> tuple[object, ...] | None:
    if isinstance(event, TranscriptEvent) and event.type == "transcript_partial":
        return (event.type, event.session_id, event.utterance_id)
    if isinstance(event, SuggestionEvent) and event.type == "suggestion_delta":
        return (event.type, event.session_id, event.request_id)
    return None


class _OutboundBuffer:
    def __init__(self, capacity: int) -> None:
        if capacity <= 0:
            raise ValueError("outbound queue capacity must be positive")
        self._capacity = capacity
        self._items: deque[_QueuedEvent] = deque()
        self._condition = asyncio.Condition()
        self._closed = False

    async def put(self, event: ServerEvent) -> asyncio.Future[bool]:
        loop = asyncio.get_running_loop()
        delivered: asyncio.Future[bool] = loop.create_future()
        key = _coalescing_key(event)
        async with self._condition:
            if self._closed:
                raise RuntimeError("outbound queue is closed")
            if key is not None:
                for index in range(len(self._items) - 1, -1, -1):
                    existing = self._items[index]
                    if _coalescing_key(existing.event) == key:
                        if not existing.delivered.done():
                            existing.delivered.set_result(False)
                        self._items[index] = _QueuedEvent(event, delivered)
                        return delivered
            while len(self._items) >= self._capacity and not self._closed:
                await self._condition.wait()
            if self._closed:
                raise RuntimeError("outbound queue is closed")
            self._items.append(_QueuedEvent(event, delivered))
            self._condition.notify_all()
        return delivered

    async def get(self) -> _QueuedEvent:
        async with self._condition:
            while not self._items and not self._closed:
                await self._condition.wait()
            if not self._items:
                raise RuntimeError("outbound queue is closed")
            item = self._items.popleft()
            self._condition.notify_all()
            return item

    async def discard_pending(self, delivered: asyncio.Future[bool]) -> bool:
        async with self._condition:
            for index, item in enumerate(self._items):
                if item.delivered is not delivered:
                    continue
                del self._items[index]
                if not delivered.done():
                    delivered.set_result(False)
                self._condition.notify_all()
                return True
            return False

    async def discard_realtime_deltas(self, session_id: UUID) -> None:
        async with self._condition:
            retained: deque[_QueuedEvent] = deque()
            while self._items:
                item = self._items.popleft()
                event_session = getattr(item.event, "session_id", None)
                if _coalescing_key(item.event) is not None and event_session == session_id:
                    if not item.delivered.done():
                        item.delivered.set_result(False)
                    continue
                retained.append(item)
            self._items = retained
            self._condition.notify_all()

    async def current_depth(self) -> int:
        async with self._condition:
            return len(self._items)

    async def close(self) -> None:
        async with self._condition:
            self._closed = True
            while self._items:
                item = self._items.popleft()
                if not item.delivered.done():
                    item.delivered.set_result(False)
            self._condition.notify_all()


@dataclass(slots=True)
class _QueuedAudio:
    frame: IngressAudioFrame
    release: asyncio.Event
    generation: int


class _ConnectionContext:
    def __init__(
        self,
        gateway: IPCGateway,
        websocket: ServerConnection,
    ) -> None:
        self.gateway = gateway
        self.websocket = websocket
        self.hello_received = False
        self.active_session_id: UUID | None = None
        self.sequence_window = AudioSequenceWindow()
        self.last_audio_ack: SequenceCursor | None = None
        self.latest_silence: SequenceCursor | None = None
        self.replay_guard = ReplayGuard()
        self.replay_ready = True
        self.reset_history = AudioResetLedger()
        self.audio_queue: asyncio.Queue[_QueuedAudio] = asyncio.Queue(
            maxsize=gateway.audio_queue_capacity
        )
        self.outbound = _OutboundBuffer(gateway.outbound_queue_capacity)
        self.processing_lock = asyncio.Lock()
        self.reset_lock = asyncio.Lock()
        self.audio_generation = 0
        self._sender_in_flight: _QueuedEvent | None = None
        self._close_lock = asyncio.Lock()
        self.sender_task = asyncio.create_task(self._send_events(), name="ipc-event-sender")
        self.audio_task = asyncio.create_task(self._consume_audio(), name="ipc-audio-ingress")

    async def emit(self, event: ServerEvent, *, wait: bool = False) -> bool:
        validated = SERVER_EVENT_ADAPTER.validate_python(event)
        delivered = await self.outbound.put(validated)
        if wait or validated.type in _ESSENTIAL_EVENT_TYPES:
            try:
                return await asyncio.shield(delivered)
            except asyncio.CancelledError:
                if await self.outbound.discard_pending(delivered):
                    raise
                return await asyncio.shield(delivered)
        return True

    async def close(self, *, require_full_drain: bool = False) -> None:
        async with self._close_lock:
            self._settle_sender_in_flight(False)
            self.sender_task.cancel()
            self.audio_task.cancel()
            await self.outbound.close()
            tasks = (self.sender_task, self.audio_task)
            timeout = (
                _RESOURCE_BARRIER_DRAIN_TIMEOUT_SECONDS
                if require_full_drain
                else _SENDER_CLOSE_TIMEOUT_SECONDS
            )
            done, pending = await asyncio.wait(tasks, timeout=timeout)
            for task in done:
                _consume_background_task(task)
            for task in pending:
                task.add_done_callback(_consume_background_task)
            if pending:
                if require_full_drain:
                    raise RuntimeError("resource lifecycle drain timed out")
                return
            while True:
                try:
                    queued = self.audio_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                queued.release.set()
                self.audio_queue.task_done()

    def _settle_sender_in_flight(self, delivered: bool) -> None:
        item = self._sender_in_flight
        self._sender_in_flight = None
        if item is not None and not item.delivered.done():
            item.delivered.set_result(delivered)

    async def _send_events(self) -> None:
        while True:
            try:
                item = await self.outbound.get()
            except RuntimeError:
                return
            self._sender_in_flight = item
            try:
                await self.websocket.send(item.event.model_dump_json())
            except ConnectionClosed:
                await self.outbound.close()
                return
            except Exception:
                self.gateway._record("ipc_send", "failed", "ipc_send_failed")
                await self.outbound.close()
                return
            else:
                self._settle_sender_in_flight(True)
            finally:
                self._settle_sender_in_flight(False)

    async def _consume_audio(self) -> None:
        while True:
            queued = await self.audio_queue.get()
            try:
                await queued.release.wait()
                async with self.processing_lock:
                    if queued.generation != self.audio_generation:
                        continue
                    events = await self.gateway.application.on_audio(queued.frame)
                for event in events:
                    await self.emit(event)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.gateway._record("audio_process", "failed", "audio_processing_failed")
                try:
                    await self.emit(
                        _error_event(
                            "audio_processing_failed",
                            "Audio processing failed.",
                            retryable=True,
                        )
                    )
                except RuntimeError:
                    return
            finally:
                self.audio_queue.task_done()


def _consume_background_task(task: asyncio.Task[None]) -> None:
    with contextlib.suppress(asyncio.CancelledError, Exception):
        task.result()


def _checkpoint_with_connection_state(
    context: _ConnectionContext,
    event: CheckpointEvent,
) -> CheckpointEvent:
    return event.model_copy(
        update={
            "last_audio_ack": context.last_audio_ack,
            "latest_silence": context.latest_silence,
        }
    )


class GatewayServer:
    def __init__(self, server: Server) -> None:
        self._server = server
        sockets = server.sockets
        if len(sockets) != 1:
            server.close()
            raise RuntimeError("gateway did not bind exactly one loopback socket")
        address = sockets[0].getsockname()
        self.port = int(address[1])

    def close(self) -> None:
        self._server.close()

    async def wait_closed(self) -> None:
        await self._server.wait_closed()

    async def serve_forever(self) -> None:
        await self._server.serve_forever()

    async def __aenter__(self) -> GatewayServer:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object,
    ) -> None:
        del exc_type, exc_value, traceback
        self.close()
        await self.wait_closed()


def _error_event(code: str, message: str, *, retryable: bool) -> ErrorEvent:
    return ErrorEvent(
        protocol_version=PROTOCOL_VERSION,
        type="error",
        code=code,
        message=message,
        retryable=retryable,
    )


class IPCGateway:
    def __init__(
        self,
        *,
        expected_token: str,
        configurator: RuntimeConfigurator,
        application: GatewayApplication | None = None,
        meeting_restorer: MeetingRestorer | None = None,
        metrics: MetricSink | None = None,
        audio_queue_capacity: int = DEFAULT_AUDIO_QUEUE_CAPACITY,
        outbound_queue_capacity: int = DEFAULT_OUTBOUND_QUEUE_CAPACITY,
    ) -> None:
        if not expected_token:
            raise ValueError("gateway session token is required")
        if audio_queue_capacity <= 0 or outbound_queue_capacity <= 0:
            raise ValueError("gateway queue capacities must be positive")
        self._expected_token = expected_token
        self._configurator = configurator
        self.application: GatewayApplication = application or NullGatewayApplication()
        attach_ingress_probe = getattr(
            self.application,
            "attach_audio_ingress_probe",
            None,
        )
        if callable(attach_ingress_probe):
            attach_ingress_probe(self.current_audio_ingress_pending)
        self._meeting_restorer = meeting_restorer
        self._metrics = metrics
        self.audio_queue_capacity = audio_queue_capacity
        self.outbound_queue_capacity = outbound_queue_capacity
        self._connection_lock = asyncio.Lock()
        self._connection: _ConnectionContext | None = None
        self._live_connections: set[_ConnectionContext] = set()
        self._logger = logging.getLogger(f"copilot_service.ipc.{id(self)}")
        self._logger.handlers = [logging.NullHandler()]
        self._logger.propagate = False

    def current_audio_ingress_pending(self) -> int | None:
        connection = self._connection
        if connection is None:
            return None
        return connection.audio_queue.qsize()

    async def serve(self, host: str = "127.0.0.1", port: int = 0) -> GatewayServer:
        if host != "127.0.0.1":
            raise ValueError("gateway may bind only IPv4 loopback")
        if not 0 <= port <= 65535:
            raise ValueError("invalid gateway port")
        server = await websocket_serve(
            self._handle_connection,
            host,
            port,
            origins=[Origin(EXPECTED_ORIGIN)],
            subprotocols=[Subprotocol(EXPECTED_SUBPROTOCOL)],
            select_subprotocol=self._select_subprotocol,
            process_request=self._process_request,
            compression=None,
            max_size=MAX_MESSAGE_BYTES,
            max_queue=(32, 8),
            ping_interval=None,
            close_timeout=2,
            server_header=None,
            logger=self._logger,
        )
        return GatewayServer(server)

    async def publish(self, event: ServerEvent) -> bool:
        async with self._connection_lock:
            connection = self._connection
        if connection is None:
            return False
        if isinstance(event, CheckpointEvent):
            if event.operation_id is not None:
                self._record(
                    "ipc_publish",
                    "rejected",
                    "checkpoint_operation_unsolicited",
                )
                return False
            event = _checkpoint_with_connection_state(connection, event)
        try:
            delivered = await connection.emit(event)
        except RuntimeError:
            return False
        if delivered and isinstance(event, SuggestionEvent) and event.type == "suggestion_final":
            connection.replay_guard.mark_completed(
                session_id=event.session_id,
                utterance_id=event.utterance_id,
                revision=event.revision,
                end_sequence=event.end_sequence,
            )
        return delivered

    async def mark_latest_silence(self, cursor: SequenceCursor) -> bool:
        async with self._connection_lock:
            connection = self._connection
        if connection is None or connection.active_session_id != cursor.session_id:
            return False
        current = connection.latest_silence
        if current is not None and cursor.sequence < current.sequence:
            return False
        connection.latest_silence = cursor
        return True

    def _process_request(
        self,
        connection: ServerConnection,
        request: Request,
    ) -> Response | None:
        try:
            handshake = Handshake(
                request.headers.get("Authorization"),
                request.headers.get("Origin"),
                request.headers.get("Sec-WebSocket-Protocol"),
            )
        except (LookupError, ValueError):
            return connection.respond(http.HTTPStatus.UNAUTHORIZED, "Unauthorized\n")
        if not authorize(handshake, expected_token=self._expected_token):
            return connection.respond(http.HTTPStatus.UNAUTHORIZED, "Unauthorized\n")
        return None

    @staticmethod
    def _select_subprotocol(
        connection: ServerConnection,
        offered: Sequence[Subprotocol],
    ) -> Subprotocol | None:
        del connection
        if tuple(offered) == (Subprotocol(EXPECTED_SUBPROTOCOL),):
            return Subprotocol(EXPECTED_SUBPROTOCOL)
        return None

    async def _handle_connection(self, websocket: ServerConnection) -> None:
        context = _ConnectionContext(self, websocket)
        accepted = False
        async with self._connection_lock:
            self._live_connections.add(context)
        try:
            async with self._connection_lock:
                if self._connection is not None:
                    await websocket.close(1013, "Service already connected")
                    return
                self._connection = context
                accepted = True
            self._record("ipc_connection", "started")
            async for message in websocket:
                if isinstance(message, bytes):
                    await self._handle_audio(context, message)
                else:
                    await self._handle_command(context, message)
        except ConnectionClosed:
            pass
        finally:
            await context.close()
            async with self._connection_lock:
                if self._connection is context:
                    self._connection = None
                self._live_connections.discard(context)
            if accepted:
                self._record("ipc_connection", "closed")

    async def _resource_counts(self, context: _ConnectionContext) -> tuple[int, int]:
        probe = getattr(self.application, "current_resource_queue_depth", None)
        if not callable(probe):
            raise RuntimeError("resource queue probe unavailable")
        runtime_depth = probe()
        if (
            isinstance(runtime_depth, bool)
            or not isinstance(runtime_depth, int)
            or runtime_depth < 0
        ):
            raise RuntimeError("resource queue probe invalid")
        queue_depth = (
            context.audio_queue.qsize()
            + await context.outbound.current_depth()
            + runtime_depth
        )
        async with self._connection_lock:
            orphan_connections = sum(
                candidate is not context for candidate in self._live_connections
            )
        return queue_depth, orphan_connections

    async def _handle_command(self, context: _ConnectionContext, value: str) -> None:
        try:
            command = CLIENT_COMMAND_ADAPTER.validate_json(value)
        except (ValidationError, ValueError, TypeError):
            self._record("ipc_decode", "failed", "protocol_invalid")
            await context.emit(
                _error_event(
                    "protocol_invalid",
                    "Invalid protocol message.",
                    retryable=False,
                )
            )
            return
        if not context.hello_received and not isinstance(command, HelloCommand):
            await context.emit(
                _error_event(
                    "hello_required",
                    "Hello must be the first protocol command.",
                    retryable=False,
                )
            )
            return
        try:
            await self._dispatch_command(context, command)
        except RuntimeConfigurationError as error:
            self._record("ipc_command", "rejected", error.code)
            await context.emit(_error_event(error.code, "Command was rejected.", retryable=False))
        except Exception:
            self._record("ipc_command", "failed", "command_failed")
            await context.emit(
                _error_event(
                    "command_failed",
                    "Command processing failed.",
                    retryable=True,
                )
            )

    async def _dispatch_command(
        self,
        context: _ConnectionContext,
        command: ClientCommand,
    ) -> None:
        if isinstance(command, HelloCommand):
            if context.hello_received:
                raise RuntimeConfigurationError("hello_already_received")
            context.hello_received = True
            await context.emit(
                ReadyEvent(
                    protocol_version=PROTOCOL_VERSION,
                    type="ready",
                    service_version=__version__,
                )
            )
            return
        if isinstance(command, HeartbeatCommand):
            await context.emit(
                HeartbeatAckEvent(
                    protocol_version=PROTOCOL_VERSION,
                    type="heartbeat_ack",
                    heartbeat_id=command.heartbeat_id,
                    service_monotonic_ns=time.monotonic_ns(),
                )
            )
            return
        if isinstance(command, ResourceSnapshotCommand):
            queue_depth, orphan_connections = await self._resource_counts(context)
            await context.emit(
                ResourceSnapshotEvent(
                    protocol_version=PROTOCOL_VERSION,
                    type="resource_snapshot",
                    snapshot_id=command.snapshot_id,
                    queue_depth=queue_depth,
                    orphan_connections=orphan_connections,
                    service_process_id=os.getpid(),
                    service_rss_mib=_current_process_rss_mib(),
                )
            )
            return
        if isinstance(command, ResourceCloseBarrierCommand):
            async with self._connection_lock:
                if self._connection is not context or context not in self._live_connections:
                    raise RuntimeError("resource lifecycle unavailable")
            await context.close(require_full_drain=True)
            event = SERVER_EVENT_ADAPTER.validate_python(
                ResourceCloseBarrierEvent(
                    protocol_version=PROTOCOL_VERSION,
                    type="resource_close_barrier",
                    barrier_id=command.barrier_id,
                    lifecycle_drained=True,
                )
            )
            await context.websocket.send(event.model_dump_json())
            await context.websocket.close(1000, "Lifecycle drained")
            async with self._connection_lock:
                if self._connection is not context:
                    raise RuntimeError("resource lifecycle ownership changed")
                self._connection = None
                self._live_connections.discard(context)
            return
        if isinstance(command, ConfigureRuntimeCommand):
            if context.active_session_id is not None:
                raise RuntimeConfigurationError("session_already_active")
            if self._configurator.current is not None:
                raise RuntimeConfigurationError("runtime_already_configured")
            configuration = self._configurator.apply(command)
            try:
                await self.application.on_configuration(configuration)
            except BaseException:
                self._configurator.rollback(configuration)
                raise
            await context.emit(
                ConfigAppliedEvent(
                    protocol_version=PROTOCOL_VERSION,
                    type="config_applied",
                    config_revision=configuration.revision,
                )
            )
            return
        if isinstance(command, ListRecoverableMeetingsCommand):
            catalog = self._recovery_catalog()
            meetings = await asyncio.to_thread(catalog.list)
            await context.emit(
                RecoverableMeetingsEvent(
                    protocol_version=PROTOCOL_VERSION,
                    type="recoverable_meetings",
                    meetings=meetings,
                )
            )
            return
        if isinstance(command, ResumeCheckpointCommand):
            await self._resume_checkpoint(context, command)
            return
        if isinstance(command, ResumeRecoveredMeetingCommand):
            await self._resume_recovered(context, command)
            return
        if isinstance(command, ArchiveRecoveredMeetingCommand):
            if context.active_session_id is not None:
                raise RuntimeConfigurationError("session_already_active")
            catalog = self._recovery_catalog()
            await asyncio.to_thread(catalog.archive, command.meeting_id)
            meetings = await asyncio.to_thread(catalog.list)
            await context.emit(
                RecoverableMeetingsEvent(
                    protocol_version=PROTOCOL_VERSION,
                    type="recoverable_meetings",
                    meetings=meetings,
                )
            )
            return
        if isinstance(command, StartSessionCommand):
            self._require_configured()
            if context.active_session_id is not None:
                raise RuntimeConfigurationError("session_already_active")
            events = await self.application.on_command(command)
            context.active_session_id = command.session_id
            context.sequence_window.start_epoch()
            context.last_audio_ack = None
            context.latest_silence = None
            context.replay_guard = ReplayGuard(active_session_id=command.session_id)
            context.replay_ready = True
            context.reset_history.clear()
            await self._emit_events(context, events)
            return
        if isinstance(command, ResetAudioStreamCommand):
            await self._reset_audio(context, command)
            return
        if isinstance(command, (PauseSessionCommand, EndSessionCommand)):
            self._require_session(context, command.session_id)
            await context.audio_queue.join()
            async with context.processing_lock:
                events = await self.application.on_command(command)
            await self._emit_events(
                context,
                events,
                lifecycle_operation_id=command.operation_id,
            )
            if isinstance(command, EndSessionCommand):
                context.active_session_id = None
                context.sequence_window.clear()
            return
        if isinstance(command, (SetLanguageCommand, ForceGenerateCommand)):
            self._require_session(context, command.session_id)
            events = await self.application.on_command(command)
            await self._emit_events(context, events)
            return
        raise RuntimeConfigurationError("command_unsupported")

    async def _resume_checkpoint(
        self,
        context: _ConnectionContext,
        command: ResumeCheckpointCommand,
    ) -> None:
        if context.active_session_id is not None:
            raise RuntimeConfigurationError("session_already_active")
        catalog = self._recovery_catalog()
        context.replay_ready = False
        try:
            recovered = await self._restore_meeting(catalog, command.meeting_id)
            restored, active_session_id = restore_checkpoint_state(command, recovered)
            await self.application.on_restore(recovered)
            if active_session_id is not None:
                await self.application.reset_audio(active_session_id, "checkpoint_restore")
            context.active_session_id = active_session_id
            context.last_audio_ack = restored.last_audio_ack
            context.latest_silence = restored.latest_silence
            context.sequence_window.restore_after_ack(restored.last_audio_ack)
            context.replay_guard = ReplayGuard.from_recovered(recovered, active_session_id)
            context.reset_history.clear()
            delivered = await context.emit(restored, wait=True)
            if not delivered:
                raise RuntimeConfigurationError("checkpoint_restore_delivery_failed")
        except Exception:
            context.active_session_id = None
            context.last_audio_ack = None
            context.latest_silence = None
            context.sequence_window.clear()
            context.replay_guard = ReplayGuard()
            context.replay_ready = True
            raise
        context.replay_ready = True

    async def _resume_recovered(
        self,
        context: _ConnectionContext,
        command: ResumeRecoveredMeetingCommand,
    ) -> None:
        if context.active_session_id is not None:
            raise RuntimeConfigurationError("session_already_active")
        catalog = self._recovery_catalog()
        recovered = await self._restore_meeting(catalog, command.meeting_id)
        if recovered.meeting_id != command.meeting_id:
            raise RuntimeConfigurationError("recovery_not_found")
        await self.application.on_restore(recovered)
        delivered = await context.emit(
            CheckpointRestoredEvent(
                protocol_version=PROTOCOL_VERSION,
                type="checkpoint_restored",
                meeting_id=recovered.meeting_id,
                ledger_generation=recovered.ledger_generation,
                last_audio_ack=None,
                latest_silence=None,
                last_context_final=recovered.last_final_revision_cursor,
                last_suggestion=recovered.completed_suggestion_cursor,
            ),
            wait=True,
        )
        if not delivered:
            raise RuntimeConfigurationError("checkpoint_restore_delivery_failed")

    async def _reset_audio(
        self,
        context: _ConnectionContext,
        command: ResetAudioStreamCommand,
    ) -> None:
        self._require_session(context, command.session_id)
        prior = context.reset_history.prepare(command)
        if prior is not None:
            delivered = await context.emit(prior, wait=True)
            if not delivered:
                raise RuntimeConfigurationError("audio_reset_ack_delivery_failed")
            return
        if context.reset_lock.locked():
            raise RuntimeConfigurationError("audio_reset_in_progress")
        async with context.reset_lock:
            async with context.processing_lock:
                context.audio_generation += 1
                while True:
                    try:
                        queued = context.audio_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    queued.release.set()
                    context.audio_queue.task_done()
                await context.outbound.discard_realtime_deltas(command.session_id)
                await self.application.reset_audio(command.session_id, command.reason.value)
            context.sequence_window.reset(command.resume_from_sequence)
            context.last_audio_ack = None
            context.latest_silence = None
            acknowledgement = context.reset_history.commit(command)
            delivered = await context.emit(acknowledgement, wait=True)
            if not delivered:
                raise RuntimeConfigurationError("audio_reset_ack_delivery_failed")

    async def _handle_audio(self, context: _ConnectionContext, message: bytes) -> None:
        try:
            if not context.hello_received:
                raise RuntimeConfigurationError("hello_required")
            if not context.replay_ready:
                raise RuntimeConfigurationError("checkpoint_restore_pending")
            session_id = context.active_session_id
            if session_id is None:
                raise RuntimeConfigurationError("session_not_active")
            header, pcm = decode_frame(message)
            if not context.sequence_window.accepts(header.sequence):
                raise RuntimeConfigurationError("audio_sequence_rejected")
            header = context.replay_guard.apply_to_replay_header(header)
            frame = IngressAudioFrame(session_id=session_id, header=header, pcm_s16le=pcm)
            release = asyncio.Event()
            await context.audio_queue.put(
                _QueuedAudio(
                    frame=frame,
                    release=release,
                    generation=context.audio_generation,
                )
            )
            context.sequence_window.commit(header.sequence)
            context.last_audio_ack = SequenceCursor(
                session_id=session_id,
                sequence=header.sequence,
            )
            try:
                delivered = await context.emit(
                    AudioAckEvent(
                        protocol_version=PROTOCOL_VERSION,
                        type="audio_ack",
                        acknowledged=context.last_audio_ack,
                        latest_silence=context.latest_silence,
                    ),
                    wait=True,
                )
                if not delivered:
                    raise RuntimeConfigurationError("audio_ack_delivery_failed")
            finally:
                release.set()
        except RuntimeConfigurationError as error:
            self._record("audio_ingress", "rejected", error.code)
            await context.emit(
                _error_event(error.code, "Audio frame was rejected.", retryable=False)
            )
        except ValueError:
            self._record("audio_ingress", "rejected", "audio_frame_invalid")
            await context.emit(
                _error_event(
                    "audio_frame_invalid",
                    "Invalid audio frame.",
                    retryable=False,
                )
            )

    async def _emit_events(
        self,
        context: _ConnectionContext,
        events: Sequence[ServerEvent],
        *,
        lifecycle_operation_id: str | None = None,
    ) -> None:
        for event in events:
            if isinstance(event, CheckpointEvent):
                if event.operation_id != lifecycle_operation_id:
                    raise RuntimeConfigurationError("checkpoint_operation_mismatch")
                event = _checkpoint_with_connection_state(context, event)
            delivered = await context.emit(event)
            if (
                delivered
                and isinstance(event, SuggestionEvent)
                and event.type == "suggestion_final"
            ):
                context.replay_guard.mark_completed(
                    session_id=event.session_id,
                    utterance_id=event.utterance_id,
                    revision=event.revision,
                    end_sequence=event.end_sequence,
                )

    def _require_configured(self) -> RuntimeConfiguration:
        configured = self._configurator.current
        if configured is None:
            raise RuntimeConfigurationError("runtime_not_configured")
        return configured

    def _recovery_catalog(self) -> RecoveryCatalog:
        configured = self._require_configured()
        return RecoveryCatalog(configured.meeting_output_root)

    async def _restore_meeting(
        self,
        catalog: RecoveryCatalog,
        meeting_id: str,
    ) -> RecoveredMeeting:
        if self._meeting_restorer is not None:
            try:
                recovered = await self._meeting_restorer.restore(meeting_id)
            except MeetingRecoveryError as error:
                raise RuntimeConfigurationError(error.code) from error
            if not isinstance(recovered, RecoveredMeeting):
                raise RuntimeConfigurationError("recovery_state_unavailable")
            return recovered
        return await asyncio.to_thread(catalog.restore, meeting_id)

    @staticmethod
    def _require_session(context: _ConnectionContext, session_id: UUID) -> None:
        if context.active_session_id != session_id:
            raise RuntimeConfigurationError("session_mismatch")

    def _record(self, stage: str, status: str, error_code: str | None = None) -> None:
        if self._metrics is None:
            return
        with contextlib.suppress(ValueError):
            self._metrics.record_nowait(
                MetricRecord(
                    stage=stage,
                    status=status,
                    error_code=error_code,
                    monotonic_ns=time.monotonic_ns(),
                )
            )


__all__ = [
    "DEFAULT_AUDIO_QUEUE_CAPACITY",
    "AudioResetLedger",
    "AudioSequenceWindow",
    "GatewayApplication",
    "GatewayServer",
    "IPCGateway",
    "IngressAudioFrame",
    "MAX_MESSAGE_BYTES",
    "MeetingRestorer",
    "NullGatewayApplication",
    "PROTOCOL_VERSION",
    "ReplayGuard",
    "deterministic_utterance_id",
    "restore_checkpoint_state",
]
