from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Sequence
from typing import cast

from websockets.asyncio.client import connect
from websockets.typing import Origin, Subprotocol

from copilot_service.ipc.auth import take_session_token_from_environment


async def heartbeat(*, port: int, token: str) -> None:
    async with connect(
        f"ws://127.0.0.1:{port}",
        origin=cast(Origin, "copilot://native"),
        subprotocols=[cast(Subprotocol, "ai-meeting-copilot.v1")],
        additional_headers=[("Authorization", f"Bearer {token}")],
        compression=None,
        proxy=None,
        max_size=16 * 1024,
    ) as connection:
        await connection.send(
            json.dumps(
                {
                    "protocol_version": 1,
                    "type": "hello",
                    "client_name": "packaged-smoke",
                    "client_version": "0.1.0",
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        ready = json.loads(await asyncio.wait_for(connection.recv(), timeout=2.0))
        if ready.get("type") != "ready":
            raise RuntimeError("diagnostic_protocol_failed")
        await connection.send(
            json.dumps(
                {
                    "protocol_version": 1,
                    "type": "heartbeat",
                    "heartbeat_id": "packaged-smoke-heartbeat",
                    "client_monotonic_ns": 1,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        response = json.loads(await asyncio.wait_for(connection.recv(), timeout=2.0))
        if (
            response.get("type") != "heartbeat_ack"
            or response.get("heartbeat_id") != "packaged-smoke-heartbeat"
        ):
            raise RuntimeError("diagnostic_protocol_failed")


def diagnostics_main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="copilot-service diagnostics")
    subparsers = parser.add_subparsers(dest="command", required=True)
    heartbeat_parser = subparsers.add_parser("heartbeat")
    heartbeat_parser.add_argument("--port", type=int, required=True)
    arguments = parser.parse_args(argv)
    if arguments.command != "heartbeat" or not 1 <= arguments.port <= 65535:
        return 2
    try:
        token = take_session_token_from_environment()
        asyncio.run(heartbeat(port=arguments.port, token=token))
    except Exception:
        return 2
    return 0


__all__ = ["diagnostics_main", "heartbeat"]
