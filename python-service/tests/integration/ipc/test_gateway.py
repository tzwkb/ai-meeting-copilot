import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK, InvalidStatus

from copilot_service.config import RuntimeConfigurationError, RuntimeConfigurator
from copilot_service.domain.models import (
    AudioChannel,
    CheckpointEvent,
    ClientCommand,
    ServerEvent,
)
from copilot_service.ipc.audio_frame import (
    HEADER,
    MAGIC,
    PROTOCOL_VERSION,
    AudioFrameFlag,
    AudioFrameHeader,
)
from copilot_service.ipc import gateway as gateway_module
from copilot_service.ipc.gateway import (
    MAX_MESSAGE_BYTES,
    GatewayApplication,
    IPCGateway,
    IngressAudioFrame,
    MeetingRestorer,
    _ConnectionContext,
    _OutboundBuffer,
    _QueuedAudio,
)
from copilot_service.ipc.messages import CLIENT_COMMAND_ADAPTER, decode_server_event
from copilot_service.knowledge.root_identity import canonical_path_sha256
from copilot_service.storage.meeting_markdown import RecoveredMeeting
from copilot_service.storage.meeting_store import MeetingStore
from tests.factories import remote_final, remote_partial, source_ref, suggestion_final
from tests.unit.storage.helpers import MEETING_ID, fixed_clock, make_store
from tests.unit.test_config import _runtime_profile


TOKEN = "test-session-token"
SESSION_ID = UUID("11111111-1111-1111-1111-111111111111")


@dataclass(slots=True)
class FakeGatewayApplication(GatewayApplication):
    command_types: asyncio.Queue[str] = field(default_factory=asyncio.Queue)
    audio_frames: asyncio.Queue[IngressAudioFrame] = field(default_factory=asyncio.Queue)
    restored: asyncio.Queue[RecoveredMeeting] = field(default_factory=asyncio.Queue)
    reset_calls: list[tuple[UUID, str]] = field(default_factory=list)
    ingress_probe: Callable[[], int | None] | None = None
    command_events: dict[str, tuple[ServerEvent, ...]] = field(default_factory=dict)
    command_errors: dict[str, str] = field(default_factory=dict)
    audio_gate: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self) -> None:
        self.audio_gate.set()

    async def on_configuration(self, configuration: Any) -> None:
        del configuration

    async def on_command(self, command: ClientCommand) -> Sequence[ServerEvent]:
        if code := self.command_errors.get(command.type):
            raise RuntimeConfigurationError(code)
        await self.command_types.put(command.type)
        return self.command_events.get(command.type, ())

    async def on_audio(self, frame: IngressAudioFrame) -> Sequence[ServerEvent]:
        await self.audio_frames.put(frame)
        await self.audio_gate.wait()
        return ()

    async def on_restore(self, recovered: RecoveredMeeting) -> None:
        await self.restored.put(recovered)

    async def reset_audio(self, session_id: UUID, reason: str) -> None:
        self.reset_calls.append((session_id, reason))

    def attach_audio_ingress_probe(self, probe: Callable[[], int | None]) -> None:
        self.ingress_probe = probe


@dataclass(slots=True)
class SpyMeetingRestorer:
    store: MeetingStore
    calls: list[str] = field(default_factory=list)

    async def restore(self, meeting_id: str) -> RecoveredMeeting:
        self.calls.append(meeting_id)
        return await self.store.restore(meeting_id)


@dataclass(frozen=True, slots=True)
class RunningGateway:
    gateway: IPCGateway
    application: FakeGatewayApplication
    port: int
    close: Any


@dataclass(slots=True)
class BlockingWebSocket:
    send_started: asyncio.Event = field(default_factory=asyncio.Event)
    allow_send: asyncio.Event = field(default_factory=asyncio.Event)
    sent: list[str] = field(default_factory=list)

    async def send(self, message: str) -> None:
        self.send_started.set()
        await self.allow_send.wait()
        self.sent.append(message)


@dataclass(slots=True)
class CancellationResistantWebSocket:
    send_started: asyncio.Event = field(default_factory=asyncio.Event)
    release_send: asyncio.Event = field(default_factory=asyncio.Event)
    sent: list[str] = field(default_factory=list)

    async def send(self, message: str) -> None:
        self.send_started.set()
        while not self.release_send.is_set():
            try:
                await self.release_send.wait()
            except asyncio.CancelledError:
                continue
        self.sent.append(message)


@dataclass(slots=True)
class FailingWebSocket:
    async def send(self, message: str) -> None:
        del message
        raise RuntimeError("send failed")


@dataclass(slots=True)
class LifecycleBarrierWebSocket:
    send_started: asyncio.Event = field(default_factory=asyncio.Event)
    release_send: asyncio.Event = field(default_factory=asyncio.Event)
    sent: list[str] = field(default_factory=list)
    closed: bool = False
    context: _ConnectionContext | None = None
    sender_done_at_barrier: bool | None = None
    audio_done_at_barrier: bool | None = None
    audio_depth_at_barrier: int | None = None
    outbound_depth_at_barrier: int | None = None
    connection_owned_at_barrier: bool | None = None

    async def send(self, message: str) -> None:
        event = decode_server_event(message)
        if event.type != "resource_close_barrier":
            self.send_started.set()
            await self.release_send.wait()
        else:
            assert self.context is not None
            self.sender_done_at_barrier = self.context.sender_task.done()
            self.audio_done_at_barrier = self.context.audio_task.done()
            self.audio_depth_at_barrier = self.context.audio_queue.qsize()
            self.outbound_depth_at_barrier = await self.context.outbound.current_depth()
            self.connection_owned_at_barrier = (
                self.context.gateway._connection is self.context
                and self.context in self.context.gateway._live_connections
            )
        self.sent.append(message)

    async def close(self, code: int, reason: str) -> None:
        assert code == 1000
        assert reason == "Lifecycle drained"
        self.closed = True


def _connection_context(websocket: Any) -> _ConnectionContext:
    gateway = IPCGateway(
        expected_token=TOKEN,
        configurator=RuntimeConfigurator(_runtime_profile()),
        application=FakeGatewayApplication(),
        outbound_queue_capacity=4,
    )
    return _ConnectionContext(gateway, websocket)


def _activate_replay_guard(context: _ConnectionContext) -> None:
    context.active_session_id = SESSION_ID
    context.replay_guard.active_session_id = SESSION_ID


def _final_may_trigger(context: _ConnectionContext, event: Any) -> bool:
    return context.replay_guard.may_trigger_final(
        session_id=event.session_id,
        utterance_id=event.utterance_id,
        revision=event.revision,
        end_sequence=event.end_sequence,
    )


async def test_resource_close_barrier_follows_in_flight_sender_and_audio_drain() -> None:
    websocket = LifecycleBarrierWebSocket()
    context = _connection_context(websocket)
    websocket.context = context
    application = context.gateway.application
    assert isinstance(application, FakeGatewayApplication)
    application.audio_gate.clear()
    release_audio = asyncio.Event()
    release_audio.set()
    context.audio_queue.put_nowait(
        _QueuedAudio(
            frame=IngressAudioFrame(
                session_id=SESSION_ID,
                header=AudioFrameHeader(
                    channel=AudioChannel.REMOTE,
                    flags=0,
                    sequence=0,
                    capture_monotonic_ns=1_000_000_000,
                    sample_count=320,
                    payload_bytes=640,
                ),
                pcm_s16le=bytes(640),
            ),
            release=release_audio,
            generation=0,
        )
    )
    await application.audio_frames.get()
    context.audio_queue.put_nowait(
        _QueuedAudio(
            frame=IngressAudioFrame(
                session_id=SESSION_ID,
                header=AudioFrameHeader(
                    channel=AudioChannel.REMOTE,
                    flags=0,
                    sequence=1,
                    capture_monotonic_ns=1_000_000_001,
                    sample_count=320,
                    payload_bytes=640,
                ),
                pcm_s16le=bytes(640),
            ),
            release=release_audio,
            generation=0,
        )
    )
    await context.emit(remote_partial(text="sender blocker"))
    await websocket.send_started.wait()
    context.gateway._connection = context
    context.gateway._live_connections.add(context)
    command = CLIENT_COMMAND_ADAPTER.validate_python(
        {
            "protocol_version": 1,
            "type": "resource_close_barrier",
            "barrier_id": "barrier-in-flight",
        }
    )

    dispatch = asyncio.create_task(context.gateway._dispatch_command(context, command))
    try:
        await asyncio.sleep(0)
        assert websocket.sent == []

        websocket.release_send.set()
        await asyncio.wait_for(dispatch, timeout=0.5)

        assert websocket.sender_done_at_barrier is True
        assert websocket.audio_done_at_barrier is True
        assert websocket.audio_depth_at_barrier == 0
        assert websocket.outbound_depth_at_barrier == 0
        assert websocket.connection_owned_at_barrier is True
        assert websocket.closed is True
    finally:
        websocket.release_send.set()
        application.audio_gate.set()
        if not dispatch.done():
            dispatch.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await dispatch
        await context.close()


async def test_resource_close_barrier_times_out_without_false_attestation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        gateway_module,
        "_RESOURCE_BARRIER_DRAIN_TIMEOUT_SECONDS",
        0.01,
    )
    websocket = CancellationResistantWebSocket()
    context = _connection_context(websocket)
    await context.emit(remote_partial(text="cancellation-resistant sender"))
    await websocket.send_started.wait()
    context.gateway._connection = context
    context.gateway._live_connections.add(context)
    command = CLIENT_COMMAND_ADAPTER.validate_python(
        {
            "protocol_version": 1,
            "type": "resource_close_barrier",
            "barrier_id": "barrier-timeout",
        }
    )

    try:
        with pytest.raises(RuntimeError, match="resource lifecycle drain timed out"):
            await asyncio.wait_for(
                context.gateway._dispatch_command(context, command),
                timeout=0.2,
            )
        assert [decode_server_event(value).type for value in websocket.sent] == []
        assert context.gateway._connection is context
    finally:
        websocket.release_send.set()
        await context.close()
        context.gateway._connection = None
        context.gateway._live_connections.discard(context)


async def _start_gateway(
    *,
    audio_capacity: int = 100,
    meeting_restorer: MeetingRestorer | None = None,
) -> RunningGateway:
    application = FakeGatewayApplication()
    gateway = IPCGateway(
        expected_token=TOKEN,
        configurator=RuntimeConfigurator(_runtime_profile()),
        application=application,
        meeting_restorer=meeting_restorer,
        audio_queue_capacity=audio_capacity,
    )
    server = await gateway.serve()

    async def close() -> None:
        server.close()
        await server.wait_closed()

    return RunningGateway(gateway, application, server.port, close)


@pytest.fixture
async def running_gateway() -> AsyncIterator[RunningGateway]:
    running = await _start_gateway()
    try:
        yield running
    finally:
        await running.close()


def _connect(
    port: int,
    *,
    token: str | None = TOKEN,
    origin: str | None = "copilot://native",
    subprotocol: str | None = "ai-meeting-copilot.v1",
) -> Any:
    headers = [] if token is None else [("Authorization", f"Bearer {token}")]
    subprotocols = None if subprotocol is None else [subprotocol]
    return connect(
        f"ws://127.0.0.1:{port}",
        origin=origin,
        subprotocols=subprotocols,
        additional_headers=headers,
        compression=None,
        proxy=None,
    )


async def _receive(connection: ClientConnection) -> ServerEvent:
    value = await connection.recv()
    assert isinstance(value, str)
    return decode_server_event(value)


async def _hello(connection: ClientConnection) -> None:
    await connection.send(
        json.dumps(
            {
                "protocol_version": 1,
                "type": "hello",
                "client_name": "native-tests",
                "client_version": "1.0",
            }
        )
    )
    assert (await _receive(connection)).type == "ready"


def _configure_payload(tmp_path: Path, output_root: Path | None = None) -> dict[str, object]:
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir(exist_ok=True)
    output = output_root or tmp_path / "meeting-output"
    output.mkdir(exist_ok=True)
    model_root = tmp_path / "Library" / "Application Support" / "AI Meeting Copilot" / "models"
    model_root.mkdir(parents=True, exist_ok=True)
    return {
        "protocol_version": 1,
        "type": "configure_runtime",
        "knowledge_root": str(knowledge),
        "knowledge_root_identity": {
            "schema_version": 1,
            "root_uuid": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "volume_uuid": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
            "identity_kind": "document_identifier",
            "identity_proof_sha256": "a" * 64,
            "canonical_path_sha256": canonical_path_sha256(knowledge),
        },
        "meeting_output_root": str(output),
        "model_root": str(model_root),
        "llm": {
            "provider_id": "deepseek",
            "base_url": "https://api.deepseek.com",
            "model_id": "deepseek-v4-flash",
            "context_window_tokens": 8192,
            "connect_timeout_ms": 300,
            "total_timeout_ms": 1500,
            "credential_reference_id": "keychain-deepseek",
        },
        "adaptive_quality_enabled": True,
    }


async def _configure(
    connection: ClientConnection,
    tmp_path: Path,
    output_root: Path | None = None,
) -> None:
    await connection.send(json.dumps(_configure_payload(tmp_path, output_root)))
    event = await _receive(connection)
    assert event.type == "config_applied"


async def _start_session(connection: ClientConnection) -> None:
    await connection.send(
        json.dumps(
            {
                "protocol_version": 1,
                "type": "start_session",
                "session_id": str(SESSION_ID),
                "meeting_title": "Review",
                "language": "auto",
            }
        )
    )


def _audio(sequence: int, *, flags: int = 0) -> bytes:
    header = AudioFrameHeader(
        channel=AudioChannel.REMOTE,
        flags=flags,
        sequence=sequence,
        capture_monotonic_ns=1_000_000_000 + sequence,
        sample_count=320,
        payload_bytes=640,
    )
    return header.encode() + bytes(640)


@pytest.mark.parametrize(
    ("token", "origin", "subprotocol"),
    [
        (None, "copilot://native", "ai-meeting-copilot.v1"),
        ("wrong", "copilot://native", "ai-meeting-copilot.v1"),
        (TOKEN, "https://localhost", "ai-meeting-copilot.v1"),
        (TOKEN, "copilot://native", None),
        (TOKEN, "copilot://native", "v0"),
    ],
)
async def test_handshake_rejects_any_missing_or_wrong_credential(
    running_gateway: RunningGateway,
    token: str | None,
    origin: str | None,
    subprotocol: str | None,
) -> None:
    with pytest.raises(InvalidStatus):
        async with _connect(
            running_gateway.port,
            token=token,
            origin=origin,
            subprotocol=subprotocol,
        ):
            pass


async def test_correct_handshake_negotiates_exact_protocol(
    running_gateway: RunningGateway,
) -> None:
    async with _connect(running_gateway.port) as connection:
        assert connection.subprotocol == "ai-meeting-copilot.v1"
        await _hello(connection)


async def test_resource_close_barrier_is_delivered_before_live_connection_closes(
    running_gateway: RunningGateway,
) -> None:
    async with _connect(running_gateway.port) as connection:
        await _hello(connection)
        await connection.send(
            json.dumps(
                {
                    "protocol_version": 1,
                    "type": "resource_close_barrier",
                    "barrier_id": "barrier-live-connection",
                }
            )
        )

        barrier = await _receive(connection)
        assert barrier.type == "resource_close_barrier"
        assert barrier.lifecycle_drained is True
        with pytest.raises(ConnectionClosedOK):
            await connection.recv()

    for _ in range(10):
        if running_gateway.gateway._live_connections == set():
            break
        await asyncio.sleep(0)
    assert running_gateway.gateway._connection is None
    assert running_gateway.gateway._live_connections == set()


async def test_gateway_accepts_commands_heartbeat_audio_ack_and_idempotent_reset(
    running_gateway: RunningGateway,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    async with _connect(running_gateway.port) as connection:
        await _hello(connection)
        await _configure(connection, tmp_path)
        await _start_session(connection)
        assert await running_gateway.application.command_types.get() == "start_session"

        for command in (
            {
                "protocol_version": 1,
                "type": "set_language",
                "session_id": str(SESSION_ID),
                "language": "zh",
            },
            {
                "protocol_version": 1,
                "type": "force_generate",
                "session_id": str(SESSION_ID),
                "request_id": "manual-1",
            },
            {
                "protocol_version": 1,
                "type": "pause_session",
                "session_id": str(SESSION_ID),
                "operation_id": "pause-gateway-test",
            },
        ):
            await connection.send(json.dumps(command))
            assert await running_gateway.application.command_types.get() == command["type"]

        await connection.send(
            json.dumps(
                {
                    "protocol_version": 1,
                    "type": "heartbeat",
                    "heartbeat_id": "hb-1",
                    "client_monotonic_ns": 100,
                }
            )
        )
        heartbeat = await _receive(connection)
        assert heartbeat.type == "heartbeat_ack"
        assert heartbeat.heartbeat_id == "hb-1"

        await connection.send(_audio(0))
        acknowledgement = await _receive(connection)
        assert acknowledgement.type == "audio_ack"
        assert acknowledgement.acknowledged.sequence == 0

        reset = {
            "protocol_version": 1,
            "type": "reset_audio_stream",
            "session_id": str(SESSION_ID),
            "reset_id": "reset-1",
            "dropped_after_sequence": 0,
            "resume_from_sequence": 10,
            "reason": "capture_overrun",
        }
        await connection.send(json.dumps(reset))
        first_reset = await _receive(connection)
        await connection.send(json.dumps(reset))
        duplicate_reset = await _receive(connection)
        assert first_reset == duplicate_reset
        assert running_gateway.application.reset_calls == [(SESSION_ID, "capture_overrun")]

        conflicting_reset = {**reset, "resume_from_sequence": 11}
        await connection.send(json.dumps(conflicting_reset))
        conflict = await _receive(connection)
        assert conflict.type == "error"
        assert conflict.code == "audio_reset_id_conflict"

        await connection.send(_audio(10, flags=int(AudioFrameFlag.DISCONTINUITY)))
        acknowledgement = await _receive(connection)
        assert acknowledgement.type == "audio_ack"
        assert acknowledgement.acknowledged.sequence == 10

        await connection.send(
            json.dumps(
                {
                    "protocol_version": 1,
                    "type": "end_session",
                    "session_id": str(SESSION_ID),
                    "operation_id": "end-gateway-test",
                }
            )
        )
        assert await running_gateway.application.command_types.get() == "end_session"


async def test_rejected_start_error_precedes_matching_heartbeat_ack(
    running_gateway: RunningGateway,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    start = {
        "protocol_version": 1,
        "type": "start_session",
        "session_id": str(SESSION_ID),
        "meeting_title": "Review",
        "language": "auto",
    }

    async with _connect(running_gateway.port) as connection:
        await _hello(connection)
        await _configure(connection, tmp_path)
        running_gateway.application.command_errors["start_session"] = (
            "knowledge_index_not_ready"
        )

        await connection.send(json.dumps(start))
        await connection.send(json.dumps({
            "protocol_version": 1,
            "type": "heartbeat",
            "heartbeat_id": "start-barrier-1",
            "client_monotonic_ns": 100,
        }))
        rejection = await _receive(connection)
        acknowledgement = await _receive(connection)
        assert rejection.type == "error"
        assert rejection.code == "knowledge_index_not_ready"
        assert acknowledgement.type == "heartbeat_ack"
        assert acknowledgement.heartbeat_id == "start-barrier-1"

        del running_gateway.application.command_errors["start_session"]
        await connection.send(json.dumps(start))
        await connection.send(json.dumps({
            "protocol_version": 1,
            "type": "heartbeat",
            "heartbeat_id": "start-barrier-2",
            "client_monotonic_ns": 200,
        }))
        assert await running_gateway.application.command_types.get() == "start_session"
        acknowledgement = await _receive(connection)
        assert acknowledgement.type == "heartbeat_ack"
        assert acknowledgement.heartbeat_id == "start-barrier-2"
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(connection.recv(), timeout=0.02)


async def test_lifecycle_checkpoint_requires_exact_command_operation_id(
    running_gateway: RunningGateway,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    async with _connect(running_gateway.port) as connection:
        await _hello(connection)
        await _configure(connection, tmp_path)
        await _start_session(connection)
        await running_gateway.application.command_types.get()

        expected = "pause-gateway-correlation"
        running_gateway.application.command_events["pause_session"] = (
            CheckpointEvent(
                protocol_version=1,
                type="checkpoint",
                meeting_id="meeting-gateway-correlation",
                ledger_generation=1,
                operation_id=expected,
            ),
        )
        await connection.send(
            json.dumps(
                {
                    "protocol_version": 1,
                    "type": "pause_session",
                    "session_id": str(SESSION_ID),
                    "operation_id": expected,
                }
            )
        )
        correlated = await _receive(connection)
        assert correlated.type == "checkpoint"
        assert correlated.operation_id == expected

        running_gateway.application.command_events["pause_session"] = (
            CheckpointEvent(
                protocol_version=1,
                type="checkpoint",
                meeting_id="meeting-gateway-correlation",
                ledger_generation=2,
                operation_id="stale-operation",
            ),
        )
        await connection.send(
            json.dumps(
                {
                    "protocol_version": 1,
                    "type": "pause_session",
                    "session_id": str(SESSION_ID),
                    "operation_id": "new-operation",
                }
            )
        )
        mismatch = await _receive(connection)
        assert mismatch.type == "error"
        assert mismatch.code == "checkpoint_operation_mismatch"

        assert (
            await running_gateway.gateway.publish(
                CheckpointEvent(
                    protocol_version=1,
                    type="checkpoint",
                    meeting_id="meeting-gateway-correlation",
                    ledger_generation=3,
                    operation_id="unsolicited-operation",
                )
            )
            is False
        )


@pytest.mark.parametrize(
    "reason",
    ["replay_overflow", "capture_overrun", "device_change", "clock_discontinuity"],
)
async def test_all_audio_reset_reasons_require_exact_resume_sequence(
    running_gateway: RunningGateway,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    async with _connect(running_gateway.port) as connection:
        await _hello(connection)
        await _configure(connection, tmp_path)
        await _start_session(connection)
        await running_gateway.application.command_types.get()
        await connection.send(
            json.dumps(
                {
                    "protocol_version": 1,
                    "type": "reset_audio_stream",
                    "session_id": str(SESSION_ID),
                    "reset_id": f"reset-{reason}",
                    "dropped_after_sequence": 3,
                    "resume_from_sequence": 20,
                    "reason": reason,
                }
            )
        )
        assert (await _receive(connection)).type == "audio_reset_ack"

        await connection.send(_audio(19))
        error = await _receive(connection)
        assert error.type == "error"
        assert error.code == "audio_sequence_rejected"
        await connection.send(_audio(20, flags=int(AudioFrameFlag.DISCONTINUITY)))
        assert (await _receive(connection)).type == "audio_ack"


@pytest.mark.parametrize(
    "invalid",
    [
        b"\x00" * 32,
        HEADER.pack(MAGIC, PROTOCOL_VERSION, 1, 0x8000, 0, 0, 320, 640) + bytes(640),
        AudioFrameHeader(AudioChannel.REMOTE, 0, 0, 0, 320, 640).encode() + bytes(639),
    ],
    ids=["header", "flags", "payload-length"],
)
async def test_invalid_binary_audio_is_rejected_without_reaching_application(
    running_gateway: RunningGateway,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    invalid: bytes,
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    async with _connect(running_gateway.port) as connection:
        await _hello(connection)
        await _configure(connection, tmp_path)
        await _start_session(connection)
        await running_gateway.application.command_types.get()
        await connection.send(invalid)
        error = await _receive(connection)
        assert error.type == "error"
        assert error.code == "audio_frame_invalid"
        assert running_gateway.application.audio_frames.empty()


async def test_oversized_and_extra_field_json_are_closed_or_rejected(
    running_gateway: RunningGateway,
) -> None:
    async with _connect(running_gateway.port) as connection:
        await _hello(connection)
        await connection.send(
            json.dumps(
                {
                    "protocol_version": 1,
                    "type": "heartbeat",
                    "heartbeat_id": "hb",
                    "client_monotonic_ns": 1,
                    "extra": "not accepted",
                }
            )
        )
        error = await _receive(connection)
        assert error.type == "error"
        assert error.code == "protocol_invalid"

    async with _connect(running_gateway.port) as connection:
        await _hello(connection)
        await connection.send("x" * (MAX_MESSAGE_BYTES + 1))
        with pytest.raises(ConnectionClosedError) as raised:
            await connection.recv()
        assert raised.value.code == 1009


async def test_bounded_ingress_withholds_ack_until_frame_enters_queue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    running = await _start_gateway(audio_capacity=1)
    running.application.audio_gate.clear()
    try:
        async with _connect(running.port) as connection:
            await _hello(connection)
            await _configure(connection, tmp_path)
            await _start_session(connection)
            await running.application.command_types.get()

            await connection.send(_audio(0))
            assert (await _receive(connection)).acknowledged.sequence == 0
            await running.application.audio_frames.get()
            await connection.send(_audio(1))
            assert (await _receive(connection)).acknowledged.sequence == 1
            assert running.gateway.current_audio_ingress_pending() == 1
            assert running.application.ingress_probe is not None
            assert running.application.ingress_probe() == 1
            await connection.send(_audio(2))
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(connection.recv(), timeout=0.05)

            running.application.audio_gate.set()
            assert (await _receive(connection)).acknowledged.sequence == 2
    finally:
        await running.close()


async def test_outbound_buffer_coalesces_deltas_but_never_drops_finals() -> None:
    buffer = _OutboundBuffer(capacity=1)
    first_partial = await buffer.put(remote_partial(text="old"))
    latest_partial = await buffer.put(remote_partial(text="latest"))

    assert await first_partial is False
    queued_partial = await buffer.get()
    assert queued_partial.event.type == "transcript_partial"
    assert queued_partial.event.text == "latest"
    queued_partial.delivered.set_result(True)
    assert await latest_partial is True

    first_final = await buffer.put(remote_final(text="first"))
    blocked_put = asyncio.create_task(buffer.put(remote_final(text="second")))
    await asyncio.sleep(0)
    assert not blocked_put.done()
    queued_first = await buffer.get()
    queued_first.delivered.set_result(True)
    second_final = await blocked_put
    queued_second = await buffer.get()
    queued_second.delivered.set_result(True)

    assert await first_final is True
    assert await second_final is True
    assert queued_first.event.text == "first"
    assert queued_second.event.text == "second"
    await buffer.close()


async def test_cancelled_essential_emit_retracts_exact_queued_event() -> None:
    websocket = BlockingWebSocket()
    context = _connection_context(websocket)
    try:
        assert await context.emit(remote_partial(text="sender blocker")) is True
        await websocket.send_started.wait()

        retained = asyncio.create_task(
            context.emit(suggestion_final(request_id="retained"))
        )
        cancelled = asyncio.create_task(
            context.emit(suggestion_final(request_id="cancelled"))
        )
        while await context.outbound.current_depth() < 2:
            await asyncio.sleep(0)

        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert await context.outbound.current_depth() == 1

        websocket.allow_send.set()
        assert await retained is True
        await asyncio.sleep(0)

        sent = [decode_server_event(payload) for payload in websocket.sent]
        assert [event.type for event in sent] == [
            "transcript_partial",
            "suggestion_final",
        ]
        assert sent[1].request_id == "retained"
    finally:
        await context.close()


async def test_cancelled_essential_emit_returns_delivery_after_dequeue() -> None:
    websocket = BlockingWebSocket()
    context = _connection_context(websocket)
    try:
        emitting = asyncio.create_task(
            context.emit(suggestion_final(request_id="already-dequeued"))
        )
        await websocket.send_started.wait()

        emitting.cancel()
        await asyncio.sleep(0)
        assert not emitting.done()

        websocket.allow_send.set()
        assert await emitting is True
        assert len(websocket.sent) == 1
        sent = decode_server_event(websocket.sent[0])
        assert sent.type == "suggestion_final"
        assert sent.request_id == "already-dequeued"
    finally:
        await context.close()


async def test_cancelled_dequeued_public_final_finishes_false_when_connection_closes() -> None:
    websocket = BlockingWebSocket()
    context = _connection_context(websocket)
    _activate_replay_guard(context)
    context.gateway._connection = context
    event = suggestion_final(request_id="closed-in-flight")
    publishing = asyncio.create_task(context.gateway.publish(event))
    try:
        await websocket.send_started.wait()

        publishing.cancel()
        await asyncio.sleep(0)
        assert not publishing.done()

        await context.close()
        await asyncio.sleep(0)

        assert publishing.done()
        assert await publishing is False
        assert _final_may_trigger(context, event) is True
        assert context.replay_guard.completed_cursor is None
    finally:
        if not publishing.done():
            publishing.cancel()
            await asyncio.sleep(0)
            publishing.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await publishing
        if not context.sender_task.done():
            await context.close()


async def test_close_fail_closed_bounds_cancellation_resistant_in_flight_final() -> None:
    websocket = CancellationResistantWebSocket()
    context = _connection_context(websocket)
    _activate_replay_guard(context)
    context.gateway._connection = context
    event = suggestion_final(request_id="cancellation-resistant-close")
    publishing = asyncio.create_task(context.gateway.publish(event))
    close_task: asyncio.Task[None] | None = None
    try:
        await websocket.send_started.wait()

        close_task = asyncio.create_task(context.close())
        closed, delivered = await asyncio.wait_for(
            asyncio.gather(
                asyncio.shield(close_task),
                asyncio.shield(publishing),
            ),
            timeout=0.25,
        )

        assert closed is None
        assert delivered is False
        assert not context.sender_task.done()
        assert _final_may_trigger(context, event) is True
        assert context.replay_guard.completed_cursor is None

        websocket.release_send.set()
        done, _pending = await asyncio.wait((context.sender_task,), timeout=0.5)
        assert context.sender_task in done
        assert await publishing is False
        assert _final_may_trigger(context, event) is True
        assert context.replay_guard.completed_cursor is None
    finally:
        websocket.release_send.set()
        if close_task is not None and not close_task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await close_task
        if not publishing.done():
            publishing.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await publishing
        if not context.sender_task.done():
            await context.close()


async def test_sender_cancellation_settles_dequeued_essential_emit_false() -> None:
    websocket = BlockingWebSocket()
    context = _connection_context(websocket)
    emitting = asyncio.create_task(
        context.emit(suggestion_final(request_id="cancelled-sender"))
    )
    try:
        await websocket.send_started.wait()

        context.sender_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await context.sender_task

        assert await emitting is False
    finally:
        if not emitting.done():
            emitting.cancel()
        await context.close()


async def test_send_error_settles_dequeued_essential_emit_false() -> None:
    context = _connection_context(FailingWebSocket())
    try:
        assert (
            await context.emit(suggestion_final(request_id="failed-sender")) is False
        )
    finally:
        await context.close()


async def test_public_publish_marks_final_only_after_successful_delivery() -> None:
    websocket = BlockingWebSocket()
    context = _connection_context(websocket)
    _activate_replay_guard(context)
    context.gateway._connection = context
    event = suggestion_final(request_id="public-success")
    try:
        publishing = asyncio.create_task(context.gateway.publish(event))
        await websocket.send_started.wait()

        assert _final_may_trigger(context, event) is True
        assert context.replay_guard.completed_cursor is None

        websocket.allow_send.set()
        assert await publishing is True
        assert _final_may_trigger(context, event) is False
        assert context.replay_guard.completed_cursor is not None
    finally:
        await context.close()


async def test_retracted_public_final_does_not_advance_replay_guard() -> None:
    websocket = BlockingWebSocket()
    context = _connection_context(websocket)
    _activate_replay_guard(context)
    context.gateway._connection = context
    event = suggestion_final(request_id="public-retracted")
    try:
        assert await context.emit(remote_partial(text="sender blocker")) is True
        await websocket.send_started.wait()
        publishing = asyncio.create_task(context.gateway.publish(event))
        while await context.outbound.current_depth() < 1:
            await asyncio.sleep(0)

        publishing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await publishing

        assert _final_may_trigger(context, event) is True
        assert context.replay_guard.completed_cursor is None
        websocket.allow_send.set()
    finally:
        await context.close()


async def test_emit_events_marks_final_only_after_successful_delivery() -> None:
    websocket = BlockingWebSocket()
    context = _connection_context(websocket)
    _activate_replay_guard(context)
    event = suggestion_final(request_id="command-success")
    try:
        emitting = asyncio.create_task(context.gateway._emit_events(context, (event,)))
        await websocket.send_started.wait()

        assert _final_may_trigger(context, event) is True
        assert context.replay_guard.completed_cursor is None

        websocket.allow_send.set()
        await emitting
        assert _final_may_trigger(context, event) is False
        assert context.replay_guard.completed_cursor is not None
    finally:
        await context.close()


async def test_failed_emit_events_final_does_not_advance_replay_guard() -> None:
    context = _connection_context(FailingWebSocket())
    _activate_replay_guard(context)
    event = suggestion_final(request_id="command-failed")
    try:
        await context.gateway._emit_events(context, (event,))

        assert _final_may_trigger(context, event) is True
        assert context.replay_guard.completed_cursor is None
    finally:
        await context.close()


async def test_audio_reset_discards_queued_partials_but_preserves_finals() -> None:
    buffer = _OutboundBuffer(capacity=2)
    partial_delivery = await buffer.put(remote_partial(text="stale partial"))
    final_delivery = await buffer.put(remote_final(text="persisted final"))

    await buffer.discard_realtime_deltas(SESSION_ID)

    assert await partial_delivery is False
    queued = await buffer.get()
    assert queued.event.type == "transcript_final"
    queued.delivered.set_result(True)
    assert await final_delivery is True
    await buffer.close()


async def test_checkpoint_is_restored_before_replay_and_persisted_generation_wins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    output = tmp_path / "meeting-output"
    store = make_store(output, fixed_clock())
    await store.start("Recovery")
    await store.append_transcript(remote_final())
    await store.append_suggestion(suggestion_final(), source_refs=(source_ref(),))
    await store.checkpoint(force=True)
    restorer = SpyMeetingRestorer(store)
    running = await _start_gateway(meeting_restorer=restorer)
    try:
        async with _connect(running.port) as connection:
            await _hello(connection)
            await _configure(connection, tmp_path, output)
            resume = {
                "protocol_version": 1,
                "type": "resume_checkpoint",
                "meeting_id": MEETING_ID,
                "ledger_generation": 1,
                "last_audio_ack": {"session_id": str(SESSION_ID), "sequence": 99},
                "latest_silence": {"session_id": str(SESSION_ID), "sequence": 90},
                "last_context_final": None,
                "last_suggestion": None,
            }
            await connection.send(json.dumps(resume))
            await connection.send(_audio(100, flags=int(AudioFrameFlag.REPLAY)))

            restored = await _receive(connection)
            assert restored.type == "checkpoint_restored"
            assert restored.ledger_generation == 2
            assert restored.last_suggestion is not None
            assert (await _receive(connection)).type == "audio_ack"
            replayed = await running.application.audio_frames.get()
            assert replayed.no_trigger is True
            assert (await running.application.restored.get()).meeting_id == MEETING_ID
            assert restorer.calls == [MEETING_ID]
    finally:
        await running.close()
        await store.stop(final_checkpoint=False)


async def test_recovery_ids_are_listed_resumed_and_archived_without_path_resolution(
    running_gateway: RunningGateway,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    output = tmp_path / "meeting-output"
    store = make_store(output, fixed_clock())
    await store.start("Recovery")
    await store.append_transcript(remote_final())
    await store.checkpoint(force=True)
    try:
        async with _connect(running_gateway.port) as connection:
            await _hello(connection)
            await _configure(connection, tmp_path, output)
            await connection.send(
                json.dumps({"protocol_version": 1, "type": "list_recoverable_meetings"})
            )
            listed = await _receive(connection)
            assert listed.type == "recoverable_meetings"
            assert [meeting.meeting_id for meeting in listed.meetings] == [MEETING_ID]

            await connection.send(
                json.dumps(
                    {
                        "protocol_version": 1,
                        "type": "resume_recovered_meeting",
                        "meeting_id": MEETING_ID,
                    }
                )
            )
            assert (await _receive(connection)).type == "checkpoint_restored"

            await connection.send(
                json.dumps(
                    {
                        "protocol_version": 1,
                        "type": "archive_recovered_meeting",
                        "meeting_id": MEETING_ID,
                    }
                )
            )
            archived = await _receive(connection)
            assert archived.type == "recoverable_meetings"
            assert archived.meetings == ()

            await connection.send(
                json.dumps(
                    {
                        "protocol_version": 1,
                        "type": "resume_recovered_meeting",
                        "meeting_id": "../outside",
                    }
                )
            )
            error = await _receive(connection)
            assert error.type == "error"
            assert error.code == "protocol_invalid"
    finally:
        await store.stop(final_checkpoint=False)
