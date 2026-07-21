from __future__ import annotations

import asyncio
import time

import pytest

from tests.factories import remote_final
from tests.unit.orchestration.coordinator_fakes import ImmediateGenerator, coordinator_with


@pytest.mark.asyncio
async def test_fake_python_fast_path_emits_a_complete_sentence_under_budget() -> None:
    coordinator, sink, _retriever = coordinator_with(ImmediateGenerator())
    started = time.perf_counter()
    await coordinator.on_transcript(remote_final(text="The deadline moved to Thursday"))
    while not sink.suggestions:
        await asyncio.sleep(0)
    elapsed = time.perf_counter() - started
    assert sink.suggestions[0].text.endswith(".")
    assert elapsed < 0.25
    await coordinator.aclose()
