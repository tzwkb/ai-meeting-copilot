import asyncio
import threading
import time
from collections.abc import Sequence
from uuid import UUID

import pytest

from copilot_service.domain.models import AudioChannel, TranscriptEvent
from copilot_service.ipc.audio_frame import AudioFrameFlag, AudioFrameHeader
from copilot_service.providers.asr_worker import (
    AsrBackpressureError,
    AsrWorker,
    AsrWorkerStatus,
)
from tests.factories import remote_final


PCM = bytes(640)
SESSION = UUID("11111111-1111-1111-1111-111111111111")


def frame(channel: AudioChannel, sequence: int) -> AudioFrameHeader:
    flags = AudioFrameFlag.NO_TRIGGER if channel is AudioChannel.ME else 0
    return AudioFrameHeader(channel, flags, sequence, sequence * 1_000, 320, 640)


class BlockingBackend:
    def __init__(self, *, delay_seconds: float = 0.0, return_final: bool = False) -> None:
        self.delay_seconds = delay_seconds
        self.return_final = return_final
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.calls: list[tuple[str, int | str]] = []
        self.closed = 0

    def warmup(self) -> None:
        self.calls.append(("warmup", 0))

    def push_audio(self, header: AudioFrameHeader, pcm_s16le: bytes) -> Sequence[TranscriptEvent]:
        assert len(pcm_s16le) == 640
        self.started.set()
        self.release.wait(timeout=1)
        if self.delay_seconds:
            time.sleep(self.delay_seconds)
        self.calls.append((header.channel.value, header.sequence))
        return (remote_final(),) if self.return_final else ()

    def flush(self, channel: AudioChannel) -> Sequence[TranscriptEvent]:
        self.calls.append(("flush", channel.value))
        return ()

    def reset(self, session_id: str, reason: str) -> None:
        self.calls.append(("reset", f"{session_id}:{reason}"))

    def close(self) -> None:
        self.closed += 1


@pytest.mark.asyncio
async def test_blocking_native_call_does_not_block_asyncio_heartbeat() -> None:
    backend = BlockingBackend(delay_seconds=0.05)
    worker = AsrWorker(backend, capacity=4)
    heartbeats = 0

    async def heartbeat() -> None:
        nonlocal heartbeats
        deadline = asyncio.get_running_loop().time() + 0.04
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.005)
            heartbeats += 1

    await asyncio.gather(worker.push_audio(frame(AudioChannel.REMOTE, 1), PCM), heartbeat())
    await worker.aclose()
    assert heartbeats >= 3


@pytest.mark.asyncio
async def test_full_queue_drops_microphone_before_remote_and_preserves_channel_order() -> None:
    backend = BlockingBackend()
    backend.release.clear()
    statuses: list[AsrWorkerStatus] = []
    worker = AsrWorker(backend, capacity=2, status_sink=statuses.append)
    active = asyncio.create_task(worker.push_audio(frame(AudioChannel.REMOTE, 1), PCM))
    await asyncio.to_thread(backend.started.wait, 1)
    me2 = asyncio.create_task(worker.push_audio(frame(AudioChannel.ME, 2), PCM))
    me3 = asyncio.create_task(worker.push_audio(frame(AudioChannel.ME, 3), PCM))
    await asyncio.sleep(0)
    remote4 = asyncio.create_task(worker.push_audio(frame(AudioChannel.REMOTE, 4), PCM))
    await asyncio.sleep(0)
    backend.release.set()
    await asyncio.gather(active, me2, me3, remote4)
    await worker.aclose()

    assert ("remote", 1) in backend.calls
    assert ("remote", 4) in backend.calls
    assert len([call for call in backend.calls if call[0] == "me"]) == 1
    assert [status.code for status in statuses] == ["asr_backpressure"]
    assert statuses[0].channel is AudioChannel.ME


@pytest.mark.asyncio
async def test_remote_only_saturation_reports_backpressure_without_evicting_remote() -> None:
    backend = BlockingBackend()
    backend.release.clear()
    worker = AsrWorker(backend, capacity=1)
    active = asyncio.create_task(worker.push_audio(frame(AudioChannel.REMOTE, 1), PCM))
    await asyncio.to_thread(backend.started.wait, 1)
    queued = asyncio.create_task(worker.push_audio(frame(AudioChannel.REMOTE, 2), PCM))
    await asyncio.sleep(0)
    with pytest.raises(AsrBackpressureError):
        await worker.push_audio(frame(AudioChannel.REMOTE, 3), PCM)
    backend.release.set()
    await asyncio.gather(active, queued)
    await worker.aclose()


@pytest.mark.asyncio
async def test_current_queue_depth_reports_pending_not_historical_maximum() -> None:
    backend = BlockingBackend()
    backend.release.clear()
    worker = AsrWorker(backend, capacity=3)
    active = asyncio.create_task(worker.push_audio(frame(AudioChannel.REMOTE, 1), PCM))
    await asyncio.to_thread(backend.started.wait, 1)
    queued = asyncio.create_task(worker.push_audio(frame(AudioChannel.REMOTE, 2), PCM))
    await asyncio.sleep(0)

    assert worker.current_queue_depth == 1
    backend.release.set()
    await asyncio.gather(active, queued)
    assert worker.current_queue_depth == 0
    assert worker.max_queue_depth >= 1
    await worker.aclose()


@pytest.mark.asyncio
async def test_reset_during_inference_suppresses_old_completion_and_runs_before_new_audio() -> None:
    backend = BlockingBackend(return_final=True)
    backend.release.clear()
    worker = AsrWorker(backend, capacity=4)
    old = asyncio.create_task(worker.push_audio(frame(AudioChannel.REMOTE, 1), PCM))
    await asyncio.to_thread(backend.started.wait, 1)
    reset = asyncio.create_task(worker.reset(str(SESSION), "clock_discontinuity"))
    await asyncio.sleep(0)
    new = asyncio.create_task(worker.push_audio(frame(AudioChannel.REMOTE, 2), PCM))
    backend.release.set()

    assert await old == ()
    await reset
    assert [event.type for event in await new] == ["transcript_final"]
    await worker.aclose()
    reset_index = next(index for index, call in enumerate(backend.calls) if call[0] == "reset")
    new_index = backend.calls.index(("remote", 2))
    assert reset_index < new_index


@pytest.mark.asyncio
async def test_close_is_idempotent_and_leaves_no_worker_thread() -> None:
    backend = BlockingBackend()
    worker = AsrWorker(backend, capacity=2, thread_name="test-asr-worker")
    await asyncio.gather(worker.aclose(), worker.aclose())
    assert backend.closed == 1
    assert not worker.thread_alive
    assert not any(thread.name == "test-asr-worker" for thread in threading.enumerate())
