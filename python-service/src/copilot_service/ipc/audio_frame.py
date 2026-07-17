from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import IntFlag

from copilot_service.domain.models import AudioChannel

HEADER = struct.Struct(">4sBBHQQII")
MAGIC = b"AMCP"
PROTOCOL_VERSION = 1

CHANNEL_CODE = {AudioChannel.REMOTE: 1, AudioChannel.ME: 2}
CHANNEL_FROM_CODE = {value: key for key, value in CHANNEL_CODE.items()}
ALLOWED_FLAGS = 0x0007


class AudioFrameFlag(IntFlag):
    REPLAY = 0x0001
    NO_TRIGGER = 0x0002
    DISCONTINUITY = 0x0004


@dataclass(frozen=True, slots=True)
class AudioFrameHeader:
    channel: AudioChannel
    flags: int
    sequence: int
    capture_monotonic_ns: int
    sample_count: int
    payload_bytes: int

    def encode(self) -> bytes:
        if self.flags & ~ALLOWED_FLAGS:
            raise ValueError("invalid audio flags")
        if self.channel is AudioChannel.ME and not self.flags & AudioFrameFlag.NO_TRIGGER:
            raise ValueError("microphone audio requires no_trigger")
        if self.sample_count != 320 or self.payload_bytes != 640:
            raise ValueError("audio frames must contain exactly 20 ms")
        if self.payload_bytes != self.sample_count * 2:
            raise ValueError("PCM S16LE payload must contain two bytes per sample")
        return HEADER.pack(
            MAGIC,
            PROTOCOL_VERSION,
            CHANNEL_CODE[self.channel],
            self.flags,
            self.sequence,
            self.capture_monotonic_ns,
            self.sample_count,
            self.payload_bytes,
        )

    @classmethod
    def decode(cls, value: bytes) -> AudioFrameHeader:
        if len(value) != HEADER.size:
            raise ValueError("audio header must be 32 bytes")
        magic, version, channel, flags, sequence, capture_timestamp, samples, payload = (
            HEADER.unpack(value)
        )
        if magic != MAGIC or version != PROTOCOL_VERSION:
            raise ValueError("unsupported audio frame")
        if channel not in CHANNEL_FROM_CODE or flags & ~ALLOWED_FLAGS:
            raise ValueError("invalid audio channel or flags")
        decoded_channel = CHANNEL_FROM_CODE[channel]
        if decoded_channel is AudioChannel.ME and not flags & AudioFrameFlag.NO_TRIGGER:
            raise ValueError("microphone audio requires no_trigger")
        if samples != 320 or payload != 640 or payload != samples * 2:
            raise ValueError("invalid 20 ms PCM S16LE payload")
        return cls(
            decoded_channel,
            flags,
            sequence,
            capture_timestamp,
            samples,
            payload,
        )


def decode_frame(message: bytes) -> tuple[AudioFrameHeader, bytes]:
    if len(message) < HEADER.size:
        raise ValueError("audio frame message length is shorter than its header")
    header = AudioFrameHeader.decode(message[: HEADER.size])
    if len(message) != HEADER.size + header.payload_bytes:
        raise ValueError("audio frame message length does not match payload_bytes")
    return header, message[HEADER.size :]


__all__ = ["AudioChannel", "AudioFrameFlag", "AudioFrameHeader", "decode_frame"]
