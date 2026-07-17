from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from copilot_service.clock import Clock


SaveCallback = Callable[[], Awaitable[None]]


class AutosaveScheduler:
    def __init__(
        self,
        *,
        clock: Clock,
        save: SaveCallback,
        interval_seconds: float = 5.0,
        retry_delays_seconds: tuple[float, ...] = (1.0, 2.0, 5.0),
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("autosave interval must be positive")
        if not retry_delays_seconds or any(delay <= 0 for delay in retry_delays_seconds):
            raise ValueError("autosave retry delays must be positive")
        self._clock = clock
        self._save = save
        self._interval_ns = round(interval_seconds * 1_000_000_000)
        self._retry_delays_ns = tuple(
            round(delay * 1_000_000_000) for delay in retry_delays_seconds
        )
        self._wake = asyncio.Event()
        self._write_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._change_generation = 0
        self._saved_generation = 0
        self._last_success_ns = 0
        self._next_retry_ns: int | None = None
        self._failure_count = 0
        self._last_error_code: str | None = None

    @property
    def dirty(self) -> bool:
        return self._change_generation > self._saved_generation

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def last_error_code(self) -> str | None:
        return self._last_error_code

    async def start(self) -> None:
        if self.running:
            return
        self._last_success_ns = self._clock.monotonic_ns()
        self._task = asyncio.create_task(self._run(), name="meeting-autosave")
        await asyncio.sleep(0)

    def mark_dirty(self) -> None:
        self._change_generation += 1
        self._wake.set()

    async def force(self, reason: str) -> bool:
        if not reason:
            raise ValueError("force reason must not be empty")
        return await self._attempt_save(force=True)

    async def stop(self, final_checkpoint: bool) -> None:
        if final_checkpoint:
            await self.force("normal_shutdown")
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _run(self) -> None:
        while True:
            await self._wait_until_due()
            await self._attempt_save(force=False)

    async def _wait_until_due(self) -> None:
        while not self.dirty:
            self._wake.clear()
            if self.dirty:
                break
            await self._wake.wait()
        while self.dirty:
            deadline = self._next_retry_ns
            if deadline is None:
                deadline = self._last_success_ns + self._interval_ns
            if self._clock.monotonic_ns() >= deadline:
                return
            self._wake.clear()
            sleeper = asyncio.create_task(self._clock.sleep_until(deadline))
            waker = asyncio.create_task(self._wake.wait())
            deadline_reached = False
            try:
                done, _ = await asyncio.wait(
                    (sleeper, waker), return_when=asyncio.FIRST_COMPLETED
                )
                deadline_reached = sleeper in done
            finally:
                sleeper.cancel()
                waker.cancel()
                await asyncio.gather(sleeper, waker, return_exceptions=True)
            if deadline_reached:
                return

    async def _attempt_save(self, *, force: bool) -> bool:
        async with self._write_lock:
            if not force and not self.dirty:
                return True
            captured_generation = self._change_generation
            try:
                await self._save()
            except asyncio.CancelledError:
                raise
            except Exception:
                self._failure_count += 1
                delay_index = min(self._failure_count - 1, len(self._retry_delays_ns) - 1)
                self._next_retry_ns = (
                    self._clock.monotonic_ns() + self._retry_delays_ns[delay_index]
                )
                self._last_error_code = "storage_write_failed"
                self._wake.set()
                return False
            self._saved_generation = max(self._saved_generation, captured_generation)
            self._last_success_ns = self._clock.monotonic_ns()
            self._next_retry_ns = None
            self._failure_count = 0
            self._last_error_code = None
            if self.dirty:
                self._wake.set()
            return True
