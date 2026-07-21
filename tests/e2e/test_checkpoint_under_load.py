from __future__ import annotations

import asyncio
import math
import time
from pathlib import Path

import pytest

from tests.factories import remote_final
from tests.integration.knowledge.test_indexer import build_stack
from tests.unit.storage.helpers import fixed_clock, make_store


@pytest.mark.asyncio
async def test_five_second_checkpoint_changes_saturated_retrieval_p95_by_at_most_50_ms(
    tmp_path: Path,
) -> None:
    stack = build_stack(tmp_path)
    (stack.root / "plan.md").write_text(
        "# Release\nOrion delivery is Thursday.\n# 发布\nOrion 周四发布。",
        encoding="utf-8",
    )
    assert (await stack.indexer.scan()).activated
    query = await stack.embedding.embed_query("Orion delivery Thursday 周四发布")
    baseline = await saturated_batch(stack.retriever.query, query, count=96, workers=8)

    clock = fixed_clock()
    store = make_store(tmp_path / "meeting-output", clock)
    await store.start("Checkpoint Load")
    await store.append_transcript(remote_final(text="Orion checkpoint marker"))
    checkpoint_task = asyncio.create_task(clock.advance_and_run(5.0))
    under_checkpoint = await saturated_batch(
        stack.retriever.query, query, count=96, workers=8
    )
    await checkpoint_task

    assert store.autosave.dirty is False
    assert percentile(under_checkpoint, 0.95) - percentile(baseline, 0.95) <= 50.0
    await store.stop(final_checkpoint=False)
    await stack.indexer.aclose()


async def saturated_batch(query, prepared, *, count: int, workers: int) -> list[float]:
    queue: asyncio.Queue[int | None] = asyncio.Queue()
    for index in range(count):
        queue.put_nowait(index)
    for _ in range(workers):
        queue.put_nowait(None)
    durations: list[float] = []

    async def worker() -> None:
        while (item := await queue.get()) is not None:
            del item
            started = time.perf_counter_ns()
            await query(prepared)
            durations.append((time.perf_counter_ns() - started) / 1_000_000)
            await asyncio.sleep(0)

    await asyncio.gather(*(worker() for _ in range(workers)))
    assert len(durations) == count
    return durations


def percentile(values: list[float], quantile: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, math.ceil(len(ordered) * quantile) - 1)]
