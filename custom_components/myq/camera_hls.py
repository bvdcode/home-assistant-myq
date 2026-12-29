"""Expose the camera's H.264 video and AAC audio to Home Assistant's stream worker."""

import asyncio
import logging
import secrets
from contextlib import suppress

from aiohttp import web
from homeassistant.components.stream.const import SOURCE_TIMEOUT

from .camera_listen import SAMPLE_RATE, CameraListener

_LOGGER = logging.getLogger(__name__)
_CHUNK_SIZE = 64 * 1024
_AUDIO_INPUT = (
    "-use_wallclock_as_timestamps",
    "1",
    "-f",
    "mulaw",
    "-ar",
    str(SAMPLE_RATE),
    "-probesize",
    "32",
    "-i",
    "pipe:0",
)
_VIDEO_INPUT = (
    "-isync",
    "0",
    "-use_wallclock_as_timestamps",
    "1",
    "-rtsp_transport",
    "tcp",
    "-allowed_media_types",
    "video",
    "-analyzeduration",
    "500000",
    "-i",
)
_MPEG_TS_OUTPUT = (
    "-map",
    "1:v:0",
    "-map",
    "0:a:0",
    "-c:v",
    "copy",
    "-af",
    "asetpts=N/SR/TB",
    "-c:a",
    "aac",
    "-ar",
    "16000",
    "-b:a",
    "32k",
    "-shortest",
    "-muxdelay",
    "0",
    "-f",
    "mpegts",
    "pipe:1",
)


class HlsAudioSource:
    """Run one local audio encoder while the stream worker is reading the source."""

    def __init__(self, binary: str, source: str) -> None:
        self._binary = binary
        self._source = source
        self._auth = secrets.token_urlsafe(24)
        self._runner: web.AppRunner | None = None
        self._active = False

    async def start(self) -> str:
        """Bind a private loopback input without starting FFmpeg or opening the camera."""
        app = web.Application()
        app.router.add_get("/live.ts", self._serve, allow_head=False)
        runner = web.AppRunner(
            app, access_log=None, handler_cancellation=True, shutdown_timeout=0.2
        )
        try:
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            self._runner = runner
            return f"{site.name}/live.ts?auth={self._auth}"
        finally:
            if self._runner is None:
                await runner.cleanup()

    async def close(self) -> None:
        """Release the listener and any active FFmpeg reader."""
        if self._runner is not None:
            runner, self._runner = self._runner, None
            await runner.cleanup()

    async def _serve(self, request: web.Request) -> web.StreamResponse:
        if request.query.get("auth") != self._auth:
            raise web.HTTPNotFound()
        if self._active:
            raise web.HTTPServiceUnavailable()
        response = web.StreamResponse(
            headers={"Content-Type": "video/mp2t", "Cache-Control": "no-store"}
        )
        self._active = True
        try:
            await self._relay(request, response)
        except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as error:
            _LOGGER.debug("Camera audio stream ended: %s", type(error).__name__)
        finally:
            self._active = False
        if not response.prepared:
            raise web.HTTPServiceUnavailable()
        return response

    async def _relay(self, request: web.Request, response: web.StreamResponse) -> None:
        process = await asyncio.create_subprocess_exec(
            self._binary,
            "-nostdin",
            *_AUDIO_INPUT,
            *_VIDEO_INPUT,
            self._source,
            *_MPEG_TS_OUTPUT,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        assert process.stdin is not None and process.stdout is not None
        listener = asyncio.create_task(CameraListener(self._source).run(process.stdin))
        relay = asyncio.create_task(_copy_stream(request, response, process.stdout))
        try:
            done, _ = await asyncio.wait((listener, relay), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            listener.cancel()
            relay.cancel()
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
            await asyncio.gather(listener, relay, return_exceptions=True)
            await process.communicate()


async def _copy_stream(
    request: web.Request, response: web.StreamResponse, output: asyncio.StreamReader
) -> None:
    while True:
        async with asyncio.timeout(SOURCE_TIMEOUT):
            chunk = await output.read(_CHUNK_SIZE)
            if not chunk:
                return
            if not response.prepared:
                await response.prepare(request)
            await response.write(chunk)
