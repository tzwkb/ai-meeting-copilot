from pathlib import Path

import pytest

from copilot_service.ipc.audio_frame import AudioChannel, AudioFrameHeader, decode_frame


def test_audio_header_matches_cross_language_fixture() -> None:
    encoded = AudioFrameHeader(
        channel=AudioChannel.REMOTE,
        flags=1,
        sequence=1,
        capture_monotonic_ns=1_000_000,
        sample_count=320,
        payload_bytes=640,
    ).encode()
    expected = bytes.fromhex(
        Path("../contracts/fixtures/audio-header-v1.hex").read_text().strip()
    )
    assert len(encoded) == 32
    assert encoded == expected
    assert AudioFrameHeader.decode(encoded) == AudioFrameHeader.decode(expected)


def test_audio_header_rejects_unknown_flags() -> None:
    header = AudioFrameHeader(AudioChannel.ME, 0x0008, 1, 1_000_000, 320, 640)
    with pytest.raises(ValueError, match="invalid audio flags"):
        header.encode()


def test_audio_header_rejects_non_twenty_millisecond_payload() -> None:
    header = AudioFrameHeader(AudioChannel.REMOTE, 0, 1, 1_000_000, 160, 320)
    with pytest.raises(ValueError, match="exactly 20 ms"):
        header.encode()


def test_microphone_audio_requires_no_trigger_on_encode() -> None:
    header = AudioFrameHeader(AudioChannel.ME, 0, 1, 1_000_000, 320, 640)
    with pytest.raises(ValueError, match="microphone audio requires no_trigger"):
        header.encode()


def test_microphone_audio_requires_no_trigger_on_decode() -> None:
    encoded = bytearray(
        AudioFrameHeader(AudioChannel.REMOTE, 0, 1, 1_000_000, 320, 640).encode()
    )
    encoded[5] = 2
    with pytest.raises(ValueError, match="microphone audio requires no_trigger"):
        AudioFrameHeader.decode(bytes(encoded))


def test_remote_audio_allows_replay_and_no_trigger() -> None:
    header = AudioFrameHeader(AudioChannel.REMOTE, 0x0003, 1, 1_000_000, 320, 640)
    assert AudioFrameHeader.decode(header.encode()) == header


def test_decode_frame_requires_complete_payload() -> None:
    header = AudioFrameHeader(AudioChannel.REMOTE, 0, 1, 1_000_000, 320, 640)
    with pytest.raises(ValueError, match="message length"):
        decode_frame(header.encode() + bytes(639))


def test_decode_frame_returns_header_and_payload() -> None:
    header = AudioFrameHeader(AudioChannel.ME, 0x0003, 9, 2_000_000, 320, 640)
    payload = bytes(640)
    assert decode_frame(header.encode() + payload) == (header, payload)
