"""Receive only the camera microphone from the local ONVIF RTSP source."""

import asyncio
import struct
from urllib.parse import urlsplit

from tendcam.packets import microphone_samples

SAMPLE_RATE = 8000
_SILENCE = b"\xff"
_FRAME_SAMPLES = SAMPLE_RATE // 20
_BUFFER_SAMPLES = SAMPLE_RATE // 2
_TIMESTAMP_MODULUS = 1 << 32
_KEEPALIVE = 3


class _PcmuBuffer:
    """Preserve the RTP timeline of the local, ordered PCMU track."""

    def __init__(self) -> None:
        self._samples = bytearray()
        self._next_timestamp: int | None = None

    def append(self, packet: bytes) -> None:
        """Place silence before the next payload when the RTP clock skips samples."""
        if not (samples := microphone_samples(packet)):
            return
        timestamp = int.from_bytes(packet[4:8], "big")
        if self._next_timestamp is not None:
            gap = (timestamp - self._next_timestamp) % _TIMESTAMP_MODULUS
            if 0 < gap < _TIMESTAMP_MODULUS // 2:
                self._samples.extend(_SILENCE * min(gap, _BUFFER_SAMPLES))
        self._samples.extend(samples)
        del self._samples[:-_BUFFER_SAMPLES]
        self._next_timestamp = (timestamp + len(samples)) % _TIMESTAMP_MODULUS

    def read(self, count: int) -> bytearray:
        """Count padding already sent to FFmpeg toward the next gap."""
        samples = self._samples[:count]
        del self._samples[:count]
        if self._next_timestamp is not None and len(samples) < count:
            self._next_timestamp = (
                self._next_timestamp + count - len(samples)
            ) % _TIMESTAMP_MODULUS
        return samples.ljust(count, _SILENCE)


class CameraListener:
    """Keep the AAC input clock running across gaps in the camera's PCMU audio."""

    def __init__(self, url: str) -> None:
        self._url = url
        self._audio = _PcmuBuffer()
        self._sequence = 0

    async def run(self, output: asyncio.StreamWriter) -> None:
        """Subscribe to the local audio track for the lifetime of the FFmpeg input."""
        parts = urlsplit(self._url)
        if parts.scheme != "rtsp" or parts.hostname != "127.0.0.1" or parts.port is None:
            raise ValueError("Expected a local camera stream")
        reader, writer = await asyncio.open_connection(parts.hostname, parts.port)
        try:
            async with asyncio.timeout(10):
                await self._setup(reader, writer)
            receive = asyncio.create_task(self._receive(reader))
            try:
                await self._write_audio(output, writer, receive)
            finally:
                receive.cancel()
                await asyncio.gather(receive, return_exceptions=True)
        finally:
            writer.close()
            await writer.wait_closed()

    def _send(
        self, writer: asyncio.StreamWriter, method: str, path: str = "", headers: str = ""
    ) -> None:
        self._sequence += 1
        writer.write(
            f"{method} {self._url}{path} RTSP/1.0\r\nCSeq: {self._sequence}\r\n"
            f"{headers}\r\n".encode("ascii")
        )

    async def _setup(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._send(writer, "DESCRIBE", headers="Require: www.onvif.org/ver20/backchannel\r\n")
        description = await _response(reader)
        if b"a=control:audio\r\n" not in description or b"PCMU/8000" not in description:
            raise ConnectionError("Camera audio is unavailable")
        self._send(writer, "SETUP", "/audio", "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n")
        await _response(reader)
        self._send(writer, "PLAY")
        await _response(reader)

    async def _receive(self, reader: asyncio.StreamReader) -> None:
        while True:
            prefix = await reader.readexactly(1)
            if prefix != b"$":
                await _response(reader, prefix)
                continue
            channel, size = struct.unpack(">BH", await reader.readexactly(3))
            packet = await reader.readexactly(size)
            if channel == 0:
                self._audio.append(packet)

    async def _write_audio(
        self,
        output: asyncio.StreamWriter,
        writer: asyncio.StreamWriter,
        receive: asyncio.Task[None],
    ) -> None:
        loop = asyncio.get_running_loop()
        start = loop.time()
        renew = start + _KEEPALIVE
        written = 0
        while not receive.done():
            now = loop.time()
            if now >= renew:
                self._send(writer, "GET_PARAMETER")
                renew = now + _KEEPALIVE
            count = min(
                _BUFFER_SAMPLES, max(_FRAME_SAMPLES, round((now - start) * SAMPLE_RATE) - written)
            )
            output.write(self._audio.read(count))
            await output.drain()
            written += count
            await asyncio.sleep(max(0, start + written / SAMPLE_RATE - loop.time()))
        receive.result()


async def _response(reader: asyncio.StreamReader, prefix: bytes = b"") -> bytes:
    head = prefix + await reader.readuntil(b"\r\n\r\n")
    if not head.startswith(b"RTSP/1.0 200 "):
        raise ConnectionError("Local camera rejected the audio request")
    for line in head.splitlines():
        if line.lower().startswith(b"content-length:"):
            return await reader.readexactly(int(line.partition(b":")[2]))
    return b""
