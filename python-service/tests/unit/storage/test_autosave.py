import asyncio

from copilot_service.storage.autosave import AutosaveScheduler
from tests.unit.storage.helpers import fixed_clock


async def test_automatic_save_runs_once_at_first_five_second_deadline() -> None:
    clock = fixed_clock()
    saves: list[int] = []

    async def save() -> None:
        saves.append(clock.monotonic_ns())

    scheduler = AutosaveScheduler(clock=clock, save=save)
    await scheduler.start()
    scheduler.mark_dirty()
    await clock.advance_and_run(4.999)
    assert saves == []
    await clock.advance_and_run(0.001)
    await clock.advance_and_run(0)
    assert saves == [5_000_000_000]
    await scheduler.stop(final_checkpoint=False)


async def test_slow_writer_never_overlaps_and_append_during_write_stays_dirty() -> None:
    clock = fixed_clock()
    entered = asyncio.Event()
    release = asyncio.Event()
    active = 0
    maximum_active = 0
    saves = 0

    async def save() -> None:
        nonlocal active, maximum_active, saves
        active += 1
        maximum_active = max(maximum_active, active)
        saves += 1
        entered.set()
        await release.wait()
        active -= 1

    scheduler = AutosaveScheduler(clock=clock, save=save)
    await scheduler.start()
    scheduler.mark_dirty()
    await clock.advance_and_run(5)
    await entered.wait()
    scheduler.mark_dirty()
    forced = asyncio.create_task(scheduler.force("pause"))
    await asyncio.sleep(0)
    assert maximum_active == 1
    release.set()
    assert await forced is True
    assert maximum_active == 1
    assert saves == 2
    await scheduler.stop(final_checkpoint=False)


async def test_content_changed_during_automatic_write_waits_for_next_boundary() -> None:
    clock = fixed_clock()
    entered = asyncio.Event()
    release = asyncio.Event()
    saves = 0

    async def save() -> None:
        nonlocal saves
        saves += 1
        if saves == 1:
            entered.set()
            await release.wait()

    scheduler = AutosaveScheduler(clock=clock, save=save)
    await scheduler.start()
    scheduler.mark_dirty()
    await clock.advance_and_run(5)
    await entered.wait()
    scheduler.mark_dirty()
    release.set()
    await asyncio.sleep(0)
    await clock.advance_and_run(4.9)
    assert saves == 1
    await clock.advance_and_run(0.1)
    await clock.advance_and_run(0)
    assert saves == 2
    await scheduler.stop(final_checkpoint=False)


async def test_disk_failures_retry_after_one_two_and_five_seconds() -> None:
    clock = fixed_clock()
    attempts: list[int] = []

    async def save() -> None:
        attempts.append(clock.monotonic_ns())
        if len(attempts) < 4:
            raise OSError("unavailable")

    scheduler = AutosaveScheduler(clock=clock, save=save)
    await scheduler.start()
    scheduler.mark_dirty()
    await clock.advance_and_run(5)
    await clock.advance_and_run(1)
    await clock.advance_and_run(2)
    await clock.advance_and_run(5)
    await clock.advance_and_run(0)

    assert attempts == [5_000_000_000, 6_000_000_000, 8_000_000_000, 13_000_000_000]
    assert scheduler.last_error_code is None
    assert scheduler.dirty is False
    await scheduler.stop(final_checkpoint=False)


async def test_failed_force_reschedules_sleeping_storage_task_after_one_second() -> None:
    clock = fixed_clock()
    attempts: list[int] = []

    async def save() -> None:
        attempts.append(clock.monotonic_ns())
        if len(attempts) == 1:
            raise OSError("unavailable")

    scheduler = AutosaveScheduler(clock=clock, save=save)
    await scheduler.start()
    scheduler.mark_dirty()
    assert await scheduler.force("pause") is False
    await clock.advance_and_run(1)
    await clock.advance_and_run(0)

    assert attempts == [0, 1_000_000_000]
    assert scheduler.dirty is False
    await scheduler.stop(final_checkpoint=False)


async def test_force_reports_failure_and_stop_leaves_no_scheduler_task() -> None:
    async def fail() -> None:
        raise PermissionError("denied")

    scheduler = AutosaveScheduler(clock=fixed_clock(), save=fail)
    await scheduler.start()
    scheduler.mark_dirty()

    assert await scheduler.force("end") is False
    assert scheduler.last_error_code == "storage_write_failed"
    assert scheduler.dirty is True
    await scheduler.stop(final_checkpoint=False)
    assert scheduler.running is False
