"""Exercise Home Assistant recording and playlist consumers through a stream restart."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import av
import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.camera import async_handle_record_service
from homeassistant.components.camera.prefs import DynamicStreamSettings
from homeassistant.components.stream import Stream
from homeassistant.components.stream.const import (
    HLS_PROVIDER,
    OUTPUT_STARTUP_TIMEOUT,
    RECORDER_PROVIDER,
)
from homeassistant.components.stream.core import STREAM_SETTINGS_NON_LL_HLS, Segment
from homeassistant.components.stream.hls import HlsMasterPlaylistView, HlsStreamOutput
from homeassistant.components.stream.recorder import RecorderOutput
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.template import Template
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.myq.camera import MyQCameraEntity

from .test_camera_playback import _audio_entity


@pytest.fixture(scope="module")
def video() -> bytes:
    """Encode a single black frame for the real playlist and MP4 writers."""
    data = BytesIO()
    with av.open(data, mode="w", format="mp4") as mux:
        track = mux.add_stream("libx264", rate=1)
        track.width = track.height = 32
        frame = av.VideoFrame(32, 32, "yuv420p")
        for plane in frame.planes:
            plane.update(bytes(plane.buffer_size))
        mux.mux(track.encode(frame))
        mux.mux(track.encode())
    return data.getvalue()


@pytest.fixture
async def camera(hass: HomeAssistant) -> AsyncIterator[MyQCameraEntity]:
    entity = _audio_entity()
    entity.hass = hass
    entity.entity_id = "camera.test"
    entity._media.live = MagicMock(
        prepare_for_playback=AsyncMock(return_value=True), close=AsyncMock()
    )
    stream = Stream(
        hass, "rtsp://127.0.0.1/test", {}, STREAM_SETTINGS_NON_LL_HLS, DynamicStreamSettings()
    )
    entity.stream = stream
    with (
        patch.object(entity, "async_write_ha_state"),
        patch.object(stream, "start", side_effect=lambda: stream._async_update_state(True)),
        patch.object(hass.config, "is_allowed_path", return_value=True),
    ):
        try:
            yield entity
        finally:
            if entity.stream is not None:
                await entity.async_will_remove_from_hass()


async def _advance(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: int) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def _publish(stream: Stream, video: bytes, sequence: int) -> None:
    Segment(sequence, video, 1, datetime.now(UTC), stream.outputs().values(), duration=1)
    await asyncio.sleep(0)
    await stream.hass.async_block_till_done()


@asynccontextmanager
async def _record(
    camera: MyQCameraEntity, path: Path, *, running: bool = False
) -> AsyncIterator[asyncio.Task[None]]:
    call = ServiceCall(
        camera.hass,
        "camera",
        "record",
        {"filename": Template(str(path), camera.hass), "duration": 120, "lookback": 5},
    )
    stream = camera.stream
    assert stream is not None
    started = asyncio.Event()

    async def start() -> None:
        if not running:
            stream._async_update_state(True)
        started.set()

    with patch.object(stream, "start", side_effect=start):
        task = asyncio.create_task(async_handle_record_service(camera, call))
        task.add_done_callback(lambda _: started.set())
        await started.wait()
        if task.done():
            await task
        assert isinstance(stream.outputs().get(RECORDER_PROVIDER), RecorderOutput)
    try:
        yield task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(("preload", "running"), [(False, False), (True, False), (True, True)])
async def test_record_timeout_releases_hls_lookback(
    camera: MyQCameraEntity, tmp_path: Path, video: bytes, preload: bool, running: bool
) -> None:
    stream = camera.stream
    assert stream is not None
    stream.dynamic_stream_settings.preload_stream = preload
    hls = stream.add_provider(HLS_PROVIDER)
    assert isinstance(hls, HlsStreamOutput)
    stream.access_token = "test"
    if running:
        await _publish(stream, video, 1)
    path = tmp_path / "empty.mp4"
    async with _record(camera, path, running=running) as task:
        if running:
            hls.discontinuity()
            await camera.hass.async_block_till_done()
        async_fire_time_changed(
            camera.hass, datetime.now(UTC) + timedelta(seconds=OUTPUT_STARTUP_TIMEOUT + 1)
        )
        await camera.hass.async_block_till_done()
        assert RECORDER_PROVIDER not in stream.outputs()
        assert (HLS_PROVIDER in stream.outputs()) is preload
        await asyncio.wait_for(task, 2)
        assert not path.exists()
    if preload:
        assert stream.access_token == "test"
        await _publish(stream, video, 2)
        await _publish(stream, video, 3)
        response = await HlsMasterPlaylistView().handle(MagicMock(), stream, "", "")
        assert response.status == 200


@pytest.mark.parametrize("preload", [False, True])
async def test_removing_camera_finishes_active_recording(
    camera: MyQCameraEntity, tmp_path: Path, video: bytes, preload: bool
) -> None:
    stream = camera.stream
    assert stream is not None
    stream.dynamic_stream_settings.preload_stream = preload
    if preload:
        stream.add_provider(HLS_PROVIDER)
    path = tmp_path / "video.mp4"
    async with _record(camera, path) as task:
        recorder = stream.outputs()[RECORDER_PROVIDER]
        await _publish(stream, video, 1)
        assert recorder.last_segment is not None and not task.done()
        await camera.async_will_remove_from_hass()
        await camera.hass.async_block_till_done()
        await asyncio.wait_for(task, 2)
        with av.open(str(path)) as result:
            assert next(result.decode(video=0)).width == 32


async def test_first_segment_before_deadline_keeps_playlist_alive(
    camera: MyQCameraEntity, freezer: FrozenDateTimeFactory, video: bytes
) -> None:
    stream = await camera.async_create_stream()
    assert stream is not None
    pending = asyncio.create_task(HlsMasterPlaylistView().handle(MagicMock(), stream, "", ""))
    try:
        await camera.hass.async_block_till_done()
        await _advance(camera.hass, freezer, OUTPUT_STARTUP_TIMEOUT - 1)
        await _publish(stream, video, 1)
        assert not pending.done()
        await _advance(camera.hass, freezer, 2)
        await _publish(stream, video, 2)
        assert pending.done()
        assert (await pending).status == 200
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


async def test_late_start_preserves_recording_duration(
    camera: MyQCameraEntity, freezer: FrozenDateTimeFactory, tmp_path: Path, video: bytes
) -> None:
    stream = camera.stream
    assert stream is not None
    stream.add_provider(HLS_PROVIDER)
    path = tmp_path / "late.mp4"
    async with _record(camera, path) as task:
        await _advance(camera.hass, freezer, OUTPUT_STARTUP_TIMEOUT - 1)
        await _publish(stream, video, 1)
        await _advance(camera.hass, freezer, 119)
        assert RECORDER_PROVIDER in stream.outputs() and not task.done()
        await _advance(camera.hass, freezer, 2)
        assert RECORDER_PROVIDER not in stream.outputs()
        await task
        with av.open(str(path)) as result:
            assert next(result.decode(video=0)).width == 32
