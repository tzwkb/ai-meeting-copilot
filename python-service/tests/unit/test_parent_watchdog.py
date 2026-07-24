import asyncio

import pytest

from copilot_service.bootstrap import (
    _serve_until_parent_exit,
    _wait_for_parent_exit,
)


class StubGatewayServer:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def serve_forever(self) -> None:
        self.started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


async def test_parent_watchdog_keeps_service_alive_while_parent_is_unchanged() -> None:
    parent_pid = 123
    task = asyncio.create_task(
        _wait_for_parent_exit(
            parent_pid,
            parent_pid_reader=lambda: parent_pid,
            poll_interval_seconds=0,
        )
    )

    await asyncio.sleep(0)

    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_parent_watchdog_stops_service_when_parent_disappears() -> None:
    parent_pids = iter((123, 123, 1))
    server = StubGatewayServer()

    reason = await _serve_until_parent_exit(
        server,  # type: ignore[arg-type]
        expected_parent_pid=123,
        parent_pid_reader=lambda: next(parent_pids),
        poll_interval_seconds=0,
    )

    assert reason == "parent_exited"
    assert server.started.is_set()
    assert server.cancelled.is_set()


async def test_parent_watchdog_fails_closed_if_service_starts_orphaned() -> None:
    server = StubGatewayServer()

    reason = await _serve_until_parent_exit(
        server,  # type: ignore[arg-type]
        expected_parent_pid=1,
        parent_pid_reader=lambda: 1,
        poll_interval_seconds=0,
    )

    assert reason == "parent_exited"
    assert server.cancelled.is_set()
