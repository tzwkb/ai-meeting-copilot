from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator


class AsyncRWLock:
    def __init__(self) -> None:
        self._condition = asyncio.Condition()
        self._active_readers = 0
        self._active_writer = False
        self._waiting_writers = 0

    @property
    def active_readers(self) -> int:
        return self._active_readers

    @property
    def waiting_writers(self) -> int:
        return self._waiting_writers

    @property
    def writer_active(self) -> bool:
        return self._active_writer

    @asynccontextmanager
    async def read(self) -> AsyncIterator[None]:
        async with self._condition:
            await self._condition.wait_for(
                lambda: not self._active_writer and self._waiting_writers == 0
            )
            self._active_readers += 1
        try:
            yield
        finally:
            async with self._condition:
                self._active_readers -= 1
                if self._active_readers < 0:
                    raise RuntimeError("RWLock reader count became negative")
                if self._active_readers == 0:
                    self._condition.notify_all()

    @asynccontextmanager
    async def write(self) -> AsyncIterator[None]:
        acquired = False
        async with self._condition:
            self._waiting_writers += 1
            try:
                await self._condition.wait_for(
                    lambda: not self._active_writer and self._active_readers == 0
                )
                self._active_writer = True
                acquired = True
            finally:
                self._waiting_writers -= 1
                if not acquired:
                    self._condition.notify_all()
        try:
            yield
        finally:
            async with self._condition:
                if not self._active_writer:
                    raise RuntimeError("RWLock writer was released twice")
                self._active_writer = False
                self._condition.notify_all()
