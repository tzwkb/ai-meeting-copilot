from __future__ import annotations

import asyncio

import pytest

from tests.factories import remote_final, remote_partial
from tests.unit.orchestration.coordinator_fakes import ImmediateGenerator, coordinator_with


@pytest.mark.asyncio
async def test_ten_thousand_seeded_events_never_publish_a_stale_request() -> None:
    coordinator, sink, _retriever = coordinator_with(ImmediateGenerator())
    for index in range(9_999):
        await coordinator.on_transcript(
            remote_partial(
                utterance_id=f"remote:{index}:{index + 1}",
                revision=1,
                text=f"partial {index}",
                end_sequence=index + 1,
                start_sequence=index,
            )
        )
    final = remote_final(
        utterance_id="remote:10000:10001",
        text="Final eligible statement",
        end_sequence=10_001,
        start_sequence=10_000,
    )
    await coordinator.on_transcript(final)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert all(event.request_id == coordinator.latest_request_id for event in sink.suggestions)
    await coordinator.aclose()
