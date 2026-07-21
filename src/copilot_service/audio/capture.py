from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass


FRAME_SAMPLES = 320
BYTES_PER_SAMPLE = 2
FRAME_BYTES = FRAME_SAMPLES * BYTES_PER_SAMPLE


@dataclass(frozen=True, slots=True)
class AudioChunk:
    pcm_s16le: bytes
    sample_rate: int


async def list_devices() -> list[dict[str, object]]:
    import sounddevice as sd
    devices = await asyncio.to_thread(sd.query_devices)
    result: list[dict[str, object]] = []
    for idx, device in enumerate(devices):
        result.append({
            "id": idx,
            "name": str(device["name"]),
            "max_input_channels": int(device["max_input_channels"]),
            "default_samplerate": float(device["default_samplerate"]),
        })
    return result


async def capture_audio_frames(
    *,
    device_id: int | None = None,
    sample_rate: int = 16000,
    buffer_duration_ms: int = 200,
) -> AsyncIterator[bytes]:
    import sounddevice as sd
    import numpy as np

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=64)
    buffer_samples = int(sample_rate * buffer_duration_ms / 1000)
    buffer = bytearray()

    device_info = await asyncio.to_thread(sd.query_devices, device_id)
    channels = min(int(device_info["max_input_channels"]), 2) if device_info["max_input_channels"] > 0 else 1

    def callback(indata: np.ndarray, frames: int, time_info: object, status: object) -> None:
        del frames, time_info
        if status:
            return
        mono = indata[:, 0] if indata.ndim > 1 and indata.shape[1] > 1 else indata.flatten()
        s16 = (mono * 32767).clip(-32768, 32767).astype("<i2")
        loop.call_soon_threadsafe(lambda d=s16.tobytes(): queue.put_nowait(d))

    stream = sd.InputStream(
        device=device_id,
        channels=channels,
        samplerate=sample_rate,
        dtype="float32",
        blocksize=int(sample_rate * buffer_duration_ms / 1000),
        callback=callback,
    )

    with stream:
        while True:
            try:
                data = await asyncio.wait_for(queue.get(), timeout=1.0)
                buffer.extend(data)
                while len(buffer) >= FRAME_BYTES:
                    frame = bytes(buffer[:FRAME_BYTES])
                    del buffer[:FRAME_BYTES]
                    yield frame
            except asyncio.TimeoutError:
                continue


def find_blackhole_device() -> int | None:
    import sounddevice as sd
    devices = sd.query_devices()
    for idx, device in enumerate(devices):
        name = str(device["name"]).lower()
        if "blackhole" in name and device["max_input_channels"] > 0:
            return idx
    return None


__all__ = ["AudioChunk", "capture_audio_frames", "find_blackhole_device", "list_devices"]
