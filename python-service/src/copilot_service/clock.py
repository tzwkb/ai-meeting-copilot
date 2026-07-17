import asyncio
import time
from datetime import UTC, datetime
from typing import Protocol


class Clock(Protocol):
    def monotonic_ns(self) -> int: ...

    def wall_now(self) -> datetime: ...

    async def sleep_until(self, deadline_ns: int) -> None: ...


class SystemClock:
    def monotonic_ns(self) -> int:
        return time.monotonic_ns()

    def wall_now(self) -> datetime:
        return datetime.now(UTC)

    async def sleep_until(self, deadline_ns: int) -> None:
        remaining_seconds = max(0.0, (deadline_ns - self.monotonic_ns()) / 1_000_000_000)
        await asyncio.sleep(remaining_seconds)
