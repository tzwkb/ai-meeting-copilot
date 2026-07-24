import asyncio
import heapq
import math
from datetime import UTC, datetime, timedelta


class FakeClock:
    def __init__(
        self,
        *,
        start_monotonic_ns: int = 0,
        start_wall: datetime | None = None,
    ) -> None:
        if start_monotonic_ns < 0:
            raise ValueError("start monotonic time must be non-negative")
        self._monotonic_ns = start_monotonic_ns
        self._start_monotonic_ns = start_monotonic_ns
        self._start_wall = start_wall or datetime(2026, 1, 1, tzinfo=UTC)
        if self._start_wall.tzinfo is None or self._start_wall.utcoffset() is None:
            raise ValueError("start wall time must be timezone-aware")
        self._sequence = 0
        self._waiters: list[tuple[int, int, asyncio.Future[None]]] = []

    def monotonic_ns(self) -> int:
        return self._monotonic_ns

    def wall_now(self) -> datetime:
        elapsed = self._monotonic_ns - self._start_monotonic_ns
        return self._start_wall + timedelta(microseconds=elapsed / 1_000)

    @property
    def pending_sleep_deadlines_ns(self) -> tuple[int, ...]:
        return tuple(
            deadline
            for deadline, _, future in self._waiters
            if not future.done()
        )

    async def sleep_until(self, deadline_ns: int) -> None:
        if deadline_ns <= self._monotonic_ns:
            return
        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()
        self._sequence += 1
        heapq.heappush(self._waiters, (deadline_ns, self._sequence, future))
        try:
            await future
        finally:
            if future.cancelled():
                self._waiters = [entry for entry in self._waiters if entry[2] is not future]
                heapq.heapify(self._waiters)

    def advance(self, seconds: float) -> None:
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("advance seconds must be finite and non-negative")
        self._monotonic_ns += round(seconds * 1_000_000_000)
        while self._waiters and self._waiters[0][0] <= self._monotonic_ns:
            _, _, future = heapq.heappop(self._waiters)
            if not future.done():
                future.set_result(None)

    def advance_ms(self, milliseconds: float) -> None:
        self.advance(milliseconds / 1_000)

    async def advance_and_run(self, seconds: float) -> None:
        self.advance(seconds)
        for _ in range(8):
            await asyncio.sleep(0)
