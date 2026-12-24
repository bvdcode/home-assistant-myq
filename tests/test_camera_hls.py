"""Exercise the Home Assistant HLS worker with a local TC camera session."""

import asyncio
import shutil
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock, patch

import av
import pytest
from aiohttp import ClientSession
from homeassistant.components.camera import Camera
from homeassistant.components.camera.const import DATA_COMPONENT
from homeassistant.components.camera.prefs import (
    DynamicStreamSettings,
    get_dynamic_camera_stream_settings,
)
from homeassistant.components.stream import HLS_PROVIDER, Stream
from homeassistant.components.stream.const import ATTR_SETTINGS, ATTR_STREAMS
from homeassistant.components.stream.core import STREAM_SETTINGS_NON_LL_HLS
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component
from tendcam import TendCameraTarget, TendLiveStream
from tendcam.playout import AudioFrame

from custom_components.myq.camera_hls import HlsAudioSource

from .rtsp import RtspViewers
from .tend import TEND_CONFIG
from .test_camera_playback import _audio_entity


async def test_ffmpeg_failure_does_not_interrupt_other_camera_preloads(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    assert await async_setup_component(hass, "camera", {})
    first = _audio_entity()
    first.hass = hass
    first.entity_id = "camera.test_audio"
    second = MagicMock(spec=Camera, entity_id="camera.second")
    stream = second.async_create_stream.return_value = MagicMock(spec=Stream)
    for camera in (first, second):
        settings = await get_dynamic_camera_stream_settings(hass, camera.entity_id)
        settings.preload_stream = True

    with (
        patch.object(type(hass.data[DATA_COMPONENT]), "entities", (first, second)),
        patch.object(first, "stream_source", return_value="rtsp://127.0.0.1/test"),
        patch("custom_components.myq.camera.async_setup_component", return_value=False),
    ):
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()

    stream.add_provider.assert_called_once_with(HLS_PROVIDER)
    stream.start.assert_awaited_once()
    assert first.stream is None
    assert (
        f"Skipping preload for {first.entity_id} because FFmpeg is unavailable" in caplog.messages
    )


async def test_ffmpeg_failure_reports_on_demand_playback_error(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "camera", {})
    entity = _audio_entity()
    entity.hass = hass
    entity.entity_id = "camera.test_audio"
    with (
        patch.object(entity, "stream_source", return_value="rtsp://127.0.0.1/test"),
        patch("custom_components.myq.camera.async_setup_component", return_value=False),
        pytest.raises(HomeAssistantError) as raised,
    ):
        await entity.async_create_stream()
    assert raised.value.translation_key == "camera_stream_failed"


async def test_loopback_requires_private_url(socket_enabled: None) -> None:
    del socket_enabled
    audio = HlsAudioSource("ffmpeg", "rtsp://127.0.0.1/test")
    url = await audio.start()
    try:
        with patch("asyncio.create_subprocess_exec") as launch:
            async with ClientSession() as http, http.get(url.partition("?")[0]) as response:
                assert response.status == 404
            launch.assert_not_called()
    finally:
        await audio.close()


async def test_failed_listener_releases_encoder_and_allows_retry(socket_enabled: None) -> None:
    del socket_enabled
    audio = HlsAudioSource("ffmpeg", "rtsp://127.0.0.1:1234/test")
    disconnected = asyncio.Event()

    async def listen(_output: asyncio.StreamWriter) -> None:
        await disconnected.wait()
        raise ConnectionError

    output = asyncio.StreamReader()
    process = MagicMock(returncode=None, stdout=output, communicate=AsyncMock())
    url = await audio.start()
    try:
        with (
            patch("asyncio.create_subprocess_exec", return_value=process) as launch,
            patch("custom_components.myq.camera_hls.CameraListener.run", side_effect=listen),
        ):
            async with ClientSession() as http, asyncio.timeout(3):
                disconnected.set()
                async with http.get(url) as failed:
                    assert failed.status == 503
                process.kill.assert_called_once()
                process.communicate.assert_awaited_once()

                disconnected.clear()
                output.feed_data(b"video")
                async with http.get(url) as response:
                    assert response.status == 200
                    async with http.get(url) as duplicate:
                        assert duplicate.status == 503
                    disconnected.set()
                    assert await response.read() == b"video"
                assert launch.await_count == 2
                assert process.kill.call_count == 2
                assert process.communicate.await_count == 2
    finally:
        await audio.close()


def _video_frames() -> list[bytes]:
    encoder = av.CodecContext.create("libx264", "w")
    encoder.width = encoder.height = 64
    encoder.pix_fmt = "yuv420p"
    encoder.options = {"tune": "zerolatency", "preset": "ultrafast", "g": "10"}
    frame = av.VideoFrame(64, 64, "yuv420p")
    for plane in frame.planes:
        plane.update(bytes(plane.buffer_size))
    return [bytes(packet) for _ in range(10) for packet in encoder.encode(frame)]


async def _feed_camera(live: TendLiveStream, audio: MagicMock, send_audio: bool) -> None:
    frames = _video_frames()
    index = 0
    while True:
        if index % 5 == 0:
            live._on_frame(frames[index // 5 % len(frames)])
        if send_audio and audio.subscribe.called:
            audio.subscribe.call_args.args[0](AudioFrame(b"camera" * 26 + b"\xff" * 4))
        index += 1
        await asyncio.sleep(0.02)


async def _first_segment(stream: Stream) -> bytes:
    output = stream.add_provider(HLS_PROVIDER)
    await stream.start()
    async with asyncio.timeout(18):
        while True:
            for segment in output.get_segments():
                if segment.complete:
                    return segment.init + b"".join(part.data for part in segment.parts)
            await asyncio.sleep(0.05)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="Requires the FFmpeg binary")
@pytest.mark.parametrize("send_audio", [True, False])
async def test_hls_preserves_video_and_webrtc(
    hass: HomeAssistant, socket_enabled: None, open_session: AsyncMock, send_audio: bool
) -> None:
    del socket_enabled
    entity = _audio_entity()
    entity.hass = hass
    entity.entity_id = "camera.test_audio"
    hass.config.components.add("stream")
    hass.data["stream"] = {ATTR_SETTINGS: STREAM_SETTINGS_NON_LL_HLS, ATTR_STREAMS: []}
    live = TendLiveStream(
        AsyncMock(return_value=TendCameraTarget(destination="account:camera")),
        AsyncMock(return_value="token"),
        config=TEND_CONFIG,
    )
    entity._media.live = live
    audio = open_session.return_value.audio
    unsubscribed = asyncio.Event()
    audio.unsubscribe.side_effect = lambda _listener: unsubscribed.set()
    webrtc = await entity.stream_source()
    assert webrtc and webrtc.startswith("rtsp://127.0.0.1:")
    with (
        patch("custom_components.myq.camera.async_setup_component", return_value=True),
        patch(
            "custom_components.myq.camera.get_ffmpeg_manager",
            return_value=MagicMock(binary="ffmpeg"),
        ),
        patch(
            "custom_components.myq.camera.get_dynamic_camera_stream_settings",
            return_value=DynamicStreamSettings(),
        ),
        patch.object(entity, "async_write_ha_state"),
    ):
        try:
            stream, other = await asyncio.gather(
                entity.async_create_stream(), entity.async_create_stream()
            )
            assert stream is not None and stream is other
            assert await entity.stream_source() == webrtc
            audio.subscribe.assert_not_called()
            async with asyncio.TaskGroup() as group:
                sender = group.create_task(_feed_camera(live, audio, send_audio))
                segment = await _first_segment(stream)
                audio.speak.assert_not_called()
                async with RtspViewers() as clients:
                    caller = await clients.play(webrtc, tracks=("audio", "speaker"))
                    assert caller.status == 200
                    assert audio.subscribe.call_count == 2
                    await stream.remove_provider(stream.outputs()[HLS_PROVIDER])
                    await asyncio.wait_for(unsubscribed.wait(), 3)
                    audio.unsubscribe.assert_called_once_with(
                        audio.subscribe.call_args_list[0].args[0]
                    )
                    assert not caller.reader.at_eof()
                sender.cancel()
            with av.open(BytesIO(segment), mode="r") as media:
                assert media.streams.video[0].name == "h264"
                assert next(media.decode(video=0)).width == 64
            with av.open(BytesIO(segment), mode="r") as media:
                assert media.streams.audio[0].name == "aac"
                audible = any(
                    abs(sample) > 0.001
                    for frame in media.decode(audio=0)
                    for sample in memoryview(frame.planes[0]).cast("f")[: frame.samples]
                )
                assert audible is send_audio
            open_session.assert_awaited_once()
        finally:
            await entity.async_will_remove_from_hass()
    assert audio.unsubscribe.call_count == 2
