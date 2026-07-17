from __future__ import annotations

import pytest

from copilot_service.orchestration.meeting_memory import MeetingMemory
from tests.factories import remote_final
from tests.unit.orchestration.fakes import FakeEmbeddingProvider


@pytest.mark.asyncio
async def test_two_hour_memory_remains_bounded_and_compaction_tracks_generation() -> None:
    memory = MeetingMemory(FakeEmbeddingProvider())
    for index in range(240):
        start = index * 10
        await memory.append_final(
            remote_final(
                utterance_id=f"remote:{start}:{start + 9}",
                end_sequence=start + 9,
                text=f"We decided action ORION-{index}",
                capture_start_monotonic_ns=index * 30_000_000_000,
                capture_end_monotonic_ns=index * 30_000_000_000 + 1_000_000_000,
            )
        )
    snapshot = await memory.compact_if_idle()
    assert memory.event_count == 240
    assert memory.transcript_bytes <= 16 * 1024 * 1024
    assert snapshot is not None
    assert snapshot.ledger_generation == 240
    assert len(snapshot.items) <= 128
    await memory.aclose()
