from __future__ import annotations

import asyncio
import socket

import pytest

from copilot_service.domain.cancellation import CancellationToken
from copilot_service.domain.meeting_memory import MemoryItemKind
from copilot_service.orchestration.memory_compactor import ExtractiveMemoryCompactor
from tests.factories import remote_final


@pytest.mark.asyncio
async def test_compactor_stores_only_extractive_anchor_not_freeform_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden_network(*_args, **_kwargs):
        raise AssertionError("extractive compaction must not open a network connection")

    monkeypatch.setattr(socket, "create_connection", forbidden_network)
    event = remote_final(text="We decided to ship Thursday")
    snapshot = await ExtractiveMemoryCompactor().compact(
        None, (event,), CancellationToken()
    )
    assert snapshot.ledger_generation == 1
    assert snapshot.items[0].kind is MemoryItemKind.DECISION
    anchor = snapshot.items[0].anchors[0]
    assert (anchor.start_char, anchor.end_char) == (0, len(event.text))
    assert not hasattr(snapshot.items[0], "text")


@pytest.mark.asyncio
async def test_cancelled_compaction_cannot_publish() -> None:
    token = CancellationToken()
    token.cancel()
    with pytest.raises(asyncio.CancelledError):
        await ExtractiveMemoryCompactor().compact(
            None, (remote_final(text="We decided Thursday"),), token
        )
