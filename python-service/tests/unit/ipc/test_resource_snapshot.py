from __future__ import annotations

import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any, cast

import pytest

from copilot_service.domain.models import ReadyEvent
from copilot_service.ipc import gateway as gateway_module
from copilot_service.ipc.gateway import IPCGateway, _OutboundBuffer
from copilot_service.ipc.messages import CLIENT_COMMAND_ADAPTER, SERVER_EVENT_ADAPTER


class _Context:
    def __init__(self, outbound: _OutboundBuffer) -> None:
        self.audio_queue: asyncio.Queue[object] = asyncio.Queue()
        self.outbound = outbound
        self.events: list[object] = []

    async def emit(self, event: object, *, wait: bool = False) -> bool:
        assert wait is False
        self.events.append(event)
        return True


class _ResourceApplication:
    def __init__(self, queue_depth: object) -> None:
        self.queue_depth = queue_depth

    def current_resource_queue_depth(self) -> object:
        return self.queue_depth


class _BarrierWebSocket:
    def __init__(self, context: _BarrierContext) -> None:
        self.context = context
        self.closed = False
        self.sent: list[str] = []

    async def send(self, message: str) -> None:
        assert self.context.close_completed is True
        self.sent.append(message)

    async def close(self, code: int, reason: str) -> None:
        assert code == 1000
        assert reason == "Lifecycle drained"
        assert len(self.sent) == 1
        self.closed = True


class _BarrierContext:
    def __init__(self) -> None:
        self.close_started = asyncio.Event()
        self.allow_close = asyncio.Event()
        self.close_completed = False
        self.websocket = _BarrierWebSocket(self)
        self.events: list[object] = []

    async def emit(self, event: object, *, wait: bool = False) -> bool:
        del wait
        self.events.append(event)
        return True

    async def close(self, *, require_full_drain: bool = False) -> None:
        assert require_full_drain is True
        self.close_started.set()
        await self.allow_close.wait()
        self.close_completed = True


def test_resource_snapshot_messages_are_strict_and_content_free() -> None:
    command = CLIENT_COMMAND_ADAPTER.validate_python(
        {"protocol_version": 1, "type": "resource_snapshot", "snapshot_id": "sample-1"}
    )
    event = SERVER_EVENT_ADAPTER.validate_python(
        {
            "protocol_version": 1,
            "type": "resource_snapshot",
            "snapshot_id": "sample-1",
            "queue_depth": 3,
            "orphan_connections": 0,
            "service_process_id": 123,
            "service_rss_mib": 12.5,
        }
    )

    assert command.snapshot_id == "sample-1"
    assert event.queue_depth == 3
    assert event.service_rss_mib == 12.5
    with pytest.raises(ValueError):
        SERVER_EVENT_ADAPTER.validate_python(
            {
                **event.model_dump(mode="json"),
                "transcript": "must never be accepted",
            }
        )


@pytest.mark.parametrize("invalid", [-1.0, float("nan"), float("inf")])
def test_resource_snapshot_rejects_invalid_service_rss(invalid: float) -> None:
    with pytest.raises(ValueError):
        SERVER_EVENT_ADAPTER.validate_python(
            {
                "protocol_version": 1,
                "type": "resource_snapshot",
                "snapshot_id": "sample-1",
                "queue_depth": 0,
                "orphan_connections": 0,
                "service_process_id": 123,
                "service_rss_mib": invalid,
            }
        )


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_current_process_rss_uses_current_resident_bytes(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
) -> None:
    monkeypatch.setattr(gateway_module.sys, "platform", platform)
    probe = (
        "_darwin_current_process_rss_bytes"
        if platform == "darwin"
        else "_linux_current_process_rss_bytes"
    )
    monkeypatch.setattr(gateway_module, probe, lambda: 2 * 1024 * 1024)

    assert gateway_module._current_process_rss_mib() == 2.0


def test_linux_current_rss_reads_resident_pages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    statm = tmp_path / "statm"
    statm.write_text("100 25 10 2 0 20 0\n", encoding="ascii")
    monkeypatch.setattr(gateway_module.os, "sysconf", lambda _: 4096)

    assert gateway_module._linux_current_process_rss_bytes(statm) == 25 * 4096


@pytest.mark.parametrize("content", ["", "100", "100 invalid", "100 0"])
def test_linux_current_rss_fails_closed_on_invalid_statm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    content: str,
) -> None:
    statm = tmp_path / "statm"
    statm.write_text(content, encoding="ascii")
    monkeypatch.setattr(gateway_module.os, "sysconf", lambda _: 4096)

    with pytest.raises(RuntimeError, match="current process RSS unavailable"):
        gateway_module._linux_current_process_rss_bytes(statm)


@pytest.mark.parametrize(
    ("platform", "resident_bytes"),
    [("win32", 1024), ("darwin", 0), ("linux", -1)],
)
def test_current_process_rss_fails_closed_when_unsupported_or_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    resident_bytes: int,
) -> None:
    monkeypatch.setattr(gateway_module.sys, "platform", platform)
    if platform == "darwin":
        monkeypatch.setattr(
            gateway_module, "_darwin_current_process_rss_bytes", lambda: resident_bytes
        )
    if platform == "linux":
        monkeypatch.setattr(
            gateway_module, "_linux_current_process_rss_bytes", lambda: resident_bytes
        )

    with pytest.raises(RuntimeError, match="current process RSS unavailable"):
        gateway_module._current_process_rss_mib()


@pytest.mark.skipif(sys.platform != "darwin", reason="requires proc_pidinfo")
def test_darwin_current_rss_probe_returns_positive_resident_bytes() -> None:
    assert gateway_module._darwin_current_process_rss_bytes() > 0


@pytest.mark.asyncio
async def test_gateway_resource_snapshot_reports_python_process_rss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = IPCGateway(
        expected_token="token",
        configurator=cast(Any, SimpleNamespace()),
        application=cast(Any, _ResourceApplication(0)),
    )
    context = _Context(_OutboundBuffer(capacity=8))
    gateway._live_connections.add(cast(Any, context))
    monkeypatch.setattr(gateway_module, "_current_process_rss_mib", lambda: 12.5)
    command = CLIENT_COMMAND_ADAPTER.validate_python(
        {"protocol_version": 1, "type": "resource_snapshot", "snapshot_id": "sample-1"}
    )

    await gateway._dispatch_command(cast(Any, context), command)

    assert len(context.events) == 1
    assert getattr(context.events[0], "service_rss_mib") == 12.5


def test_resource_close_barrier_messages_are_strict_and_content_free() -> None:
    command = CLIENT_COMMAND_ADAPTER.validate_python(
        {
            "protocol_version": 1,
            "type": "resource_close_barrier",
            "barrier_id": "barrier-1",
        }
    )
    event = SERVER_EVENT_ADAPTER.validate_python(
        {
            "protocol_version": 1,
            "type": "resource_close_barrier",
            "barrier_id": "barrier-1",
            "lifecycle_drained": True,
        }
    )

    assert command.barrier_id == "barrier-1"
    assert event.lifecycle_drained is True
    with pytest.raises(ValueError):
        SERVER_EVENT_ADAPTER.validate_python(
            {**event.model_dump(mode="json"), "transcript": "forbidden"}
        )


@pytest.mark.asyncio
async def test_close_barrier_acks_only_after_gateway_lifecycle_is_drained() -> None:
    gateway = IPCGateway(
        expected_token="token",
        configurator=cast(Any, SimpleNamespace()),
    )
    context = _BarrierContext()
    gateway._connection = cast(Any, context)
    gateway._live_connections.add(cast(Any, context))
    command = CLIENT_COMMAND_ADAPTER.validate_python(
        {
            "protocol_version": 1,
            "type": "resource_close_barrier",
            "barrier_id": "barrier-1",
        }
    )

    dispatch = asyncio.create_task(
        gateway._dispatch_command(cast(Any, context), command)
    )
    await asyncio.wait_for(context.close_started.wait(), timeout=0.1)
    await asyncio.sleep(0)

    assert gateway._connection is context
    assert gateway._live_connections == {context}
    assert context.websocket.sent == []
    assert context.websocket.closed is False

    context.allow_close.set()
    await dispatch

    assert gateway._connection is None
    assert gateway._live_connections == set()
    assert context.websocket.closed is True
    assert context.events == []
    assert len(context.websocket.sent) == 1
    event = SERVER_EVENT_ADAPTER.validate_json(context.websocket.sent[0])
    assert event.type == "resource_close_barrier"
    assert event.lifecycle_drained is True


@pytest.mark.asyncio
async def test_gateway_resource_counts_use_current_queue_and_connection_lifecycle() -> None:
    gateway = IPCGateway(
        expected_token="token",
        configurator=cast(Any, SimpleNamespace()),
    )
    outbound = _OutboundBuffer(capacity=8)
    delivered = await outbound.put(
        ReadyEvent(protocol_version=1, type="ready", service_version="test")
    )
    context = _Context(outbound)
    context.audio_queue.put_nowait(object())
    orphan = object()
    gateway._live_connections.update({context, orphan})

    queue_depth, orphan_connections = await gateway._resource_counts(context)

    assert queue_depth == 2
    assert orphan_connections == 1
    delivered.cancel()
    await outbound.close()


@pytest.mark.asyncio
async def test_gateway_resource_counts_add_runtime_internal_queues_exactly() -> None:
    gateway = IPCGateway(
        expected_token="token",
        configurator=cast(Any, SimpleNamespace()),
        application=cast(Any, _ResourceApplication(5)),
    )
    outbound = _OutboundBuffer(capacity=8)
    delivered = await outbound.put(
        ReadyEvent(protocol_version=1, type="ready", service_version="test")
    )
    context = _Context(outbound)
    context.audio_queue.put_nowait(object())

    queue_depth, orphan_connections = await gateway._resource_counts(context)

    assert queue_depth == 7
    assert orphan_connections == 0
    delivered.cancel()
    await outbound.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("application", [object(), _ResourceApplication(None), _ResourceApplication(True), _ResourceApplication(-1)])
async def test_gateway_resource_counts_fail_closed_without_valid_runtime_probe(
    application: object,
) -> None:
    gateway = IPCGateway(
        expected_token="token",
        configurator=cast(Any, SimpleNamespace()),
        application=cast(Any, application),
    )
    context = _Context(_OutboundBuffer(capacity=8))

    with pytest.raises(RuntimeError, match="resource queue probe"):
        await gateway._resource_counts(context)
