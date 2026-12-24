"""Check microphone timing before HLS audio encoding."""

import struct

import pytest

from custom_components.myq.camera_listen import _BUFFER_SAMPLES, _PcmuBuffer

_FIRST = b"a" * 160
_SECOND = b"b" * 160
_SILENCE = b"\xff"


def _packet(timestamp: int, payload: bytes) -> bytes:
    return struct.pack(">BBHII", 0x80, 0, 1, timestamp, 123) + payload


@pytest.mark.parametrize("start", [0, (1 << 32) - 240])
def test_gap_precedes_next_packet_even_across_timestamp_wrap(start: int) -> None:
    audio = _PcmuBuffer()
    audio.append(_packet(start, _FIRST))
    audio.append(_packet((start + 320) % (1 << 32), _SECOND))

    assert audio.read(400) == _FIRST + _SILENCE * 160 + _SECOND[:80]
    assert audio.read(80) == _SECOND[80:]


@pytest.mark.parametrize("padded", [80, 160, 240])
def test_gap_excludes_silence_already_sent_to_ffmpeg(padded: int) -> None:
    audio = _PcmuBuffer()
    audio.append(_packet(100, _FIRST))
    assert audio.read(160 + padded) == _FIRST + _SILENCE * padded
    audio.append(_packet(420, _SECOND))

    remaining = max(0, 160 - padded)
    assert audio.read(remaining + 160) == _SILENCE * remaining + _SECOND


def test_initial_silence_and_invalid_packets_do_not_shift_audio() -> None:
    audio = _PcmuBuffer()
    assert audio.read(400) == _SILENCE * 400
    audio.append(_packet(700, _FIRST))
    audio.append(b"")
    audio.append(_packet(860, _SECOND))
    assert audio.read(320) == _FIRST + _SECOND


def test_long_gap_keeps_only_the_latest_buffer_of_audio() -> None:
    audio = _PcmuBuffer()
    audio.append(_packet(0, _FIRST))
    audio.append(_packet(1 << 30, _SECOND))
    assert audio.read(_BUFFER_SAMPLES) == _SILENCE * (_BUFFER_SAMPLES - 160) + _SECOND
