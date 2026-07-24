from __future__ import annotations

import asyncio
import threading
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol, cast

from copilot_service.domain.models import AudioChannel, TranscriptEvent
from copilot_service.ipc.audio_frame import AudioFrameHeader


class BlockingSpeechToTextBackend(Protocol):
    def warmup(self) -> None: ...

    def push_audio(
        self, header: AudioFrameHeader, pcm_s16le: bytes
    ) -> Sequence[TranscriptEvent]: ...

    def flush(self, channel: AudioChannel) -> Sequence[TranscriptEvent]: ...

    def reset(self, session_id: str, reason: str) -> None: ...

    def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class AsrWorkerStatus:
    code: Literal["asr_backpressure"]
    channel: AudioChannel
    sequence: int


class AsrBackpressureError(RuntimeError):
    pass


@dataclass(slots=True)
class _Command:
    kind: Literal["warmup", "audio", "flush", "reset", "close"]
    generation: int
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future[object]
    header: AudioFrameHeader | None = None
    pcm: bytes | None = None
    channel: AudioChannel | None = None
    session_id: str | None = None
    reason: str | None = None


class AsrWorker:
    def __init__(
        self,
        backend: BlockingSpeechToTextBackend,
        *,
        capacity: int = 100,
        status_sink: Callable[[AsrWorkerStatus], None] | None = None,
        thread_name: str = "meeting-copilot-asr-worker",
    ) -> None:
        if capacity <= 0:
            raise ValueError("ASR worker capacity must be positive")
        self._backend = backend
        self._capacity = capacity
        self._status_sink = status_sink
        self._commands: deque[_Command] = deque()
        self._condition = threading.Condition()
        self._generation = 0
        self._max_queue_depth = 0
        self._closed = False
        self._close_future: asyncio.Future[object] | None = None
        self._thread = threading.Thread(target=self._run, name=thread_name, daemon=False)
        self._thread.start()

    @property
    def thread_alive(self) -> bool:
        return self._thread.is_alive()

    @property
    def max_queue_depth(self) -> int:
        with self._condition:
            return self._max_queue_depth

    @property
    def current_queue_depth(self) -> int:
        with self._condition:
            return len(self._commands)

    async def warmup(self) -> None:
        await self._submit(self._new_command("warmup"))

    async def push_audio(
        self, header: AudioFrameHeader, pcm_s16le: bytes
    ) -> Sequence[TranscriptEvent]:
        if len(pcm_s16le) != header.payload_bytes:
            raise ValueError("PCM payload length does not match its audio header")
        command = self._new_command("audio", header=header, pcm=pcm_s16le)
        with self._condition:
            self._require_open_locked()
            if len(self._commands) >= self._capacity:
                if header.channel is AudioChannel.ME:
                    self._emit_backpressure_locked(header)
                    return ()
                microphone_index = next(
                    (
                        index
                        for index in range(len(self._commands) - 1, -1, -1)
                        if self._commands[index].kind == "audio"
                        and getattr(self._commands[index].header, "channel", None)
                        is AudioChannel.ME
                    ),
                    None,
                )
                if microphone_index is None:
                    self._emit_backpressure_locked(header)
                    raise AsrBackpressureError("ASR remote queue is saturated")
                dropped = self._commands[microphone_index]
                del self._commands[microphone_index]
                assert dropped.header is not None
                self._resolve(dropped, ())
                self._emit_backpressure_locked(dropped.header)
            self._insert_audio_locked(command)
            self._max_queue_depth = max(self._max_queue_depth, len(self._commands))
            self._condition.notify()
        return cast(Sequence[TranscriptEvent], await command.future)

    async def flush(self, channel: AudioChannel) -> Sequence[TranscriptEvent]:
        result = await self._submit(self._new_command("flush", channel=channel))
        return cast(Sequence[TranscriptEvent], result)

    async def reset(self, session_id: str, reason: str) -> None:
        if not session_id or not reason:
            raise ValueError("reset session and reason are required")
        with self._condition:
            self._require_open_locked()
            self._generation += 1
            generation = self._generation
            stale = list(self._commands)
            self._commands.clear()
            command = self._new_command(
                "reset",
                generation=generation,
                session_id=session_id,
                reason=reason,
            )
            self._commands.appendleft(command)
            self._condition.notify()
        for queued in stale:
            self._resolve(queued, ())
        await command.future

    async def aclose(self) -> None:
        with self._condition:
            if self._close_future is not None:
                future = self._close_future
            else:
                self._closed = True
                self._generation += 1
                stale = list(self._commands)
                self._commands.clear()
                command = self._new_command(
                    "close",
                    generation=self._generation,
                )
                self._close_future = command.future
                future = command.future
                self._commands.appendleft(command)
                self._condition.notify()
                for queued in stale:
                    self._resolve(queued, ())
        await future
        self._thread.join()

    def _new_command(
        self,
        kind: Literal["warmup", "audio", "flush", "reset", "close"],
        *,
        generation: int | None = None,
        header: AudioFrameHeader | None = None,
        pcm: bytes | None = None,
        channel: AudioChannel | None = None,
        session_id: str | None = None,
        reason: str | None = None,
    ) -> _Command:
        loop = asyncio.get_running_loop()
        return _Command(
            kind=kind,
            generation=self._generation if generation is None else generation,
            loop=loop,
            future=loop.create_future(),
            header=header,
            pcm=pcm,
            channel=channel,
            session_id=session_id,
            reason=reason,
        )

    async def _submit(self, command: _Command) -> object:
        with self._condition:
            self._require_open_locked()
            if len(self._commands) >= self._capacity:
                raise AsrBackpressureError("ASR command queue is saturated")
            self._commands.append(command)
            self._max_queue_depth = max(self._max_queue_depth, len(self._commands))
            self._condition.notify()
        return await command.future

    def _insert_audio_locked(self, command: _Command) -> None:
        if command.header is None or command.header.channel is AudioChannel.ME:
            self._commands.append(command)
            return
        index = next(
            (
                position
                for position, queued in enumerate(self._commands)
                if queued.kind == "audio"
                and queued.header is not None
                and queued.header.channel is AudioChannel.ME
            ),
            len(self._commands),
        )
        self._commands.insert(index, command)

    def _emit_backpressure_locked(self, header: AudioFrameHeader) -> None:
        if self._status_sink is not None:
            self._status_sink(
                AsrWorkerStatus(
                    code="asr_backpressure",
                    channel=header.channel,
                    sequence=header.sequence,
                )
            )

    def _require_open_locked(self) -> None:
        if self._closed:
            raise RuntimeError("ASR worker is closed")

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._commands:
                    self._condition.wait()
                command = self._commands.popleft()
            try:
                if command.kind == "warmup":
                    self._backend.warmup()
                    result: object = None
                elif command.kind == "audio":
                    assert command.header is not None and command.pcm is not None
                    result = self._backend.push_audio(command.header, command.pcm)
                elif command.kind == "flush":
                    assert command.channel is not None
                    result = self._backend.flush(command.channel)
                elif command.kind == "reset":
                    assert command.session_id is not None and command.reason is not None
                    self._backend.reset(command.session_id, command.reason)
                    result = None
                else:
                    try:
                        self._backend.close()
                    except BaseException as error:
                        self._reject(command, error)
                    else:
                        self._resolve(command, None)
                    return
                if command.generation != self._generation:
                    result = () if command.kind in {"audio", "flush"} else None
                self._resolve(command, result)
            except BaseException as error:
                self._reject(command, error)

    @staticmethod
    def _resolve(command: _Command, result: object) -> None:
        def resolve() -> None:
            if not command.future.done():
                command.future.set_result(result)

        command.loop.call_soon_threadsafe(resolve)

    @staticmethod
    def _reject(command: _Command, error: BaseException) -> None:
        def reject() -> None:
            if not command.future.done():
                command.future.set_exception(error)

        command.loop.call_soon_threadsafe(reject)


__all__ = [
    "AsrBackpressureError",
    "AsrWorker",
    "AsrWorkerStatus",
    "BlockingSpeechToTextBackend",
]
