import asyncio

import pytest

from copilot_service.knowledge.rwlock import AsyncRWLock


@pytest.mark.asyncio
async def test_multiple_readers_coexist() -> None:
    lock = AsyncRWLock()
    entered = 0
    both_entered = asyncio.Event()
    release = asyncio.Event()

    async def reader() -> None:
        nonlocal entered
        async with lock.read():
            entered += 1
            if entered == 2:
                both_entered.set()
            await release.wait()

    tasks = [asyncio.create_task(reader()), asyncio.create_task(reader())]
    await asyncio.wait_for(both_entered.wait(), timeout=1)
    assert lock.active_readers == 2
    release.set()
    await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_queued_writer_excludes_new_readers_and_cannot_starve() -> None:
    lock = AsyncRWLock()
    release_first = asyncio.Event()
    writer_entered = asyncio.Event()
    release_writer = asyncio.Event()
    order: list[str] = []

    async def first_reader() -> None:
        async with lock.read():
            order.append("reader-1")
            await release_first.wait()

    async def writer() -> None:
        async with lock.write():
            order.append("writer")
            writer_entered.set()
            await release_writer.wait()

    async def late_reader() -> None:
        async with lock.read():
            order.append("reader-2")

    first = asyncio.create_task(first_reader())
    await asyncio.sleep(0)
    queued_writer = asyncio.create_task(writer())
    while lock.waiting_writers == 0:
        await asyncio.sleep(0)
    late = asyncio.create_task(late_reader())
    release_first.set()
    await asyncio.wait_for(writer_entered.wait(), timeout=1)
    assert order == ["reader-1", "writer"]
    release_writer.set()
    await asyncio.gather(first, queued_writer, late)
    assert order == ["reader-1", "writer", "reader-2"]


@pytest.mark.asyncio
async def test_cancellation_releases_waiters_and_held_locks() -> None:
    lock = AsyncRWLock()
    release_reader = asyncio.Event()

    async def reader() -> None:
        async with lock.read():
            await release_reader.wait()

    held = asyncio.create_task(reader())
    await asyncio.sleep(0)
    waiting = asyncio.create_task(_write_once(lock))
    while lock.waiting_writers == 0:
        await asyncio.sleep(0)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert lock.waiting_writers == 0
    release_reader.set()
    await held
    holder = asyncio.create_task(_hold_write(lock))
    await asyncio.sleep(0)
    holder.cancel()
    with pytest.raises(asyncio.CancelledError):
        await holder
    async with asyncio.timeout(1):
        async with lock.read():
            assert lock.active_readers == 1


async def _write_once(lock: AsyncRWLock) -> None:
    async with lock.write():
        return


async def _hold_write(lock: AsyncRWLock) -> None:
    async with lock.write():
        await asyncio.Event().wait()
