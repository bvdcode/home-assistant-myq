"""Home Assistant playback, preload and retry behavior for TC cameras."""

import asyncio
from collections.abc import AsyncGenerator
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.camera import Camera
from homeassistant.components.camera.prefs import DynamicStreamSettings
from homeassistant.components.stream import HLS_PROVIDER, Stream
from homeassistant.components.stream.const import OUTPUT_STARTUP_TIMEOUT, RECORDER_PROVIDER
from homeassistant.components.stream.core import STREAM_SETTINGS_NON_LL_HLS
from homeassistant.components.stream.recorder import RecorderOutput
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.myq._vendor.myqcloud import MyQAuthenticationError, MyQCamera
from custom_components.myq._vendor.tendcam import (
    TendCameraTarget,
    TendLiveStream,
    TendSourceError,
    TendStreamError,
)
from custom_components.myq.camera import MyQCameraEntity
from custom_components.myq.camera_media import CameraMedia, _stream_supplier
from tests.rtsp import RtspViewers
from tests.tend import IDR, PPS, SPS, TEND_CONFIG

TARGET = TendCameraTarget(destination="account:camera")


def _audio_entity(model: str | None = None) -> MyQCameraEntity:
    camera = MyQCamera("TC-0001-12345678", True, model)
    coordinator = MagicMock(cameras={camera.serial_number: camera})
    return MyQCameraEntity(CameraMedia(coordinator, camera), audio=True)


@pytest.fixture
async def live(socket_enabled: None, open_session: AsyncMock) -> AsyncGenerator[TendLiveStream]:
    del socket_enabled, open_session
    stream = TendLiveStream(
        AsyncMock(return_value=TendCameraTarget(opener_serial="door-1")),
        AsyncMock(return_value="token"),
        config=TEND_CONFIG,
    )
    try:
        yield stream
    finally:
        await asyncio.wait_for(stream.close(), 2)


@pytest.mark.parametrize("idle_seconds", [20, 60])
@pytest.mark.parametrize("retrying", [False, True])
async def test_preloaded_session_survives_hls_retry_delay(
    live: TendLiveStream, open_session: AsyncMock, idle_seconds: int, retrying: bool
) -> None:
    entity = _audio_entity("TC")
    entity._media.live = live
    live._idle_seconds = idle_seconds
    wake = AsyncMock(return_value=TendCameraTarget(destination="alias:camera"))
    live._target_supplier = wake
    settings = DynamicStreamSettings(preload_stream=True)
    stream = MagicMock(dynamic_stream_settings=settings, available=True)
    entity.stream = stream
    assert await entity.async_create_stream() is stream
    assert live._opening is not None
    await live._opening.task
    stream.available = not retrying
    stream.outputs.return_value = {} if retrying else {"hls": MagicMock()}

    for _ in range(70 // idle_seconds):
        live._on_frame(SPS + PPS + IDR)
        await live._close_if_idle()
        open_session.return_value.close.assert_not_awaited()
        assert live._idle_timer is not None

    stream.available = True
    async with RtspViewers() as clients:
        reader = await clients.play(await live.source_url(audio=True))
        live._on_frame(SPS + PPS + IDR)
        assert await reader.video(3) == [SPS[4:], PPS[4:], IDR[4:]]
    async with asyncio.timeout(1):
        await asyncio.gather(*live._rtsp._clients)
    wake.assert_awaited_once()
    open_session.assert_awaited_once()
    settings.preload_stream = False
    stream.outputs.return_value = {}
    await live._close_if_idle()
    open_session.return_value.close.assert_awaited_once()


@pytest.mark.parametrize("model", ["vkp-camera", None])
async def test_ha_playback_prepares_camera_before_opening_rtsp_source(
    live: TendLiveStream, open_session: AsyncMock, model: str | None
) -> None:
    entity = _audio_entity(model)
    entity._media.live = live
    url = await live.source_url(audio=True)
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_prepare() -> TendCameraTarget:
        entered.set()
        await release.wait()
        return TendCameraTarget(destination="test:camera")

    live._target_supplier = slow_prepare
    stream = MagicMock(dynamic_stream_settings=DynamicStreamSettings(preload_stream=False))
    with patch.object(Camera, "async_create_stream", return_value=stream):
        playback = asyncio.create_task(entity.async_create_stream())
        await asyncio.wait_for(entered.wait(), 1)
        assert not playback.done()
        release.set()
        await playback
    async with RtspViewers() as clients:
        response = await clients.play(url)
        assert response.status == 200
    open_session.assert_awaited_once()


@pytest.mark.parametrize("preload", [False, True])
async def test_hls_startup_failure_allows_preload_retries_only(
    hass: HomeAssistant, live: TendLiveStream, open_session: AsyncMock, preload: bool
) -> None:
    entity = _audio_entity()
    entity.hass = hass
    entity._media.live = live
    stream = MagicMock(dynamic_stream_settings=DynamicStreamSettings(preload_stream=preload))
    url = await live.source_url(audio=True)
    open_session.side_effect = [TendStreamError("Unavailable"), open_session.return_value]
    with (
        patch.object(Camera, "async_create_stream", return_value=stream),
        patch("custom_components.myq._vendor.tendcam.stream.monotonic", return_value=100) as clock,
    ):
        if not preload:
            with pytest.raises(HomeAssistantError) as raised:
                await entity.async_create_stream()
            assert raised.value.translation_domain == "myq"
            assert raised.value.translation_key == "camera_stream_failed"
            assert isinstance(raised.value.__cause__, TendStreamError)
            return

        assert await entity.async_create_stream() is stream
        assert live._opening is not None
        with pytest.raises(TendStreamError, match="Unavailable"):
            await live._opening.task
        async with RtspViewers() as clients:
            retry = await clients.play(url)
            assert retry.status == 503 and retry.sequence == 1
            open_session.assert_awaited_once()
            clock.return_value += 30
            assert (await clients.play(url)).status == 200
            assert open_session.await_count == 2


@pytest.mark.parametrize("enabled", [False, True])
async def test_new_rtsp_reader_uses_current_preload_preference(
    live: TendLiveStream, open_session: AsyncMock, enabled: bool
) -> None:
    entity = _audio_entity("vkp-camera")
    entity._media.live = live
    settings = DynamicStreamSettings(preload_stream=not enabled)
    entity.stream = MagicMock(dynamic_stream_settings=settings)
    entity.stream.outputs.return_value = {}
    await entity.async_create_stream()
    if live._opening is not None:
        await live._opening.task
    settings.preload_stream = enabled
    await live._close_if_idle()

    started, release = asyncio.Event(), asyncio.Event()

    async def wake() -> TendCameraTarget:
        started.set()
        await release.wait()
        return TendCameraTarget(destination="alias:camera")

    live._target_supplier = wake
    reader = asyncio.create_task(live._subscribe())
    await asyncio.wait_for(started.wait(), 1)
    reader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reader
    opening = live._opening
    release.set()
    if enabled:
        assert opening is not None
        await asyncio.wait_for(opening.task, 1)
        assert open_session.await_count == 2
    else:
        assert opening is None and live._target_task is None
        open_session.assert_awaited_once()


@pytest.mark.parametrize("prepare_on_disconnect", [False, True])
@pytest.mark.parametrize("retry_delay", [20, 70])
async def test_active_hls_outlives_repeated_rtsp_timeouts_without_preload(
    hass: HomeAssistant, open_session: AsyncMock, prepare_on_disconnect: bool, retry_delay: int
) -> None:
    entity = _audio_entity("TC")
    stream = Stream(
        hass,
        "rtsp://127.0.0.1/test",
        {},
        STREAM_SETTINGS_NON_LL_HLS,
        DynamicStreamSettings(preload_stream=False),
    )
    entity.stream = stream
    wake = AsyncMock(return_value=TARGET)
    live = TendLiveStream(
        wake,
        AsyncMock(return_value="token"),
        config=TEND_CONFIG,
        idle_seconds=20,
        prepare_on_disconnect=prepare_on_disconnect,
    )
    entity._media.live = live
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed() -> TendCameraTarget:
        started.set()
        await release.wait()
        return TARGET

    try:
        with patch(
            "custom_components.myq._vendor.tendcam.stream.monotonic", return_value=100
        ) as clock:
            assert await entity.async_create_stream() is stream
            provider = stream.add_provider(HLS_PROVIDER)
            for delay in (10, retry_delay):
                viewer = await live._subscribe()
                live._on_frame(b"\0\0\1\x67s\0\0\1\x68p\0\0\1\x65i")
                assert viewer.ready
                if delay == retry_delay:
                    wake.side_effect = delayed
                open_session.return_value.ended = True
                live._on_frame(b"")
                live._unsubscribe(viewer)
                open_session.return_value = MagicMock(ended=False, close=AsyncMock())
                clock.return_value += delay
                if delay >= 20:
                    await live._close_if_idle()

            reader = asyncio.create_task(live._subscribe())
            await asyncio.wait_for(started.wait(), 1)
            await asyncio.sleep(0)
            reader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reader
            assert live._opening is not None
            release.set()
            await asyncio.wait_for(live._opening.task, 1)
            await live._close_if_idle()
            viewer = await live._subscribe()
            assert wake.await_count == open_session.await_count == 3
            live._unsubscribe(viewer)
            await stream.remove_provider(provider)
            await live._close_if_idle()
            assert live._session is None
    finally:
        release.set()
        await live.close()
        await stream.stop()


async def test_token_failure_preserves_the_cloud_error_category() -> None:
    report = MagicMock()
    token = AsyncMock(side_effect=MyQAuthenticationError("private"))
    stream = TendLiveStream(
        AsyncMock(return_value=TARGET),
        _stream_supplier(token),
        config=TEND_CONFIG,
        on_diagnostic=report,
    )
    try:
        with pytest.raises(TendSourceError, match=r"^MyQAuthenticationError$"):
            await stream.prepare_for_playback()
        report.assert_called_with("error", "MyQAuthenticationError")
    finally:
        await stream.close()


async def test_stream_supplier_wraps_timeout_as_tend_source_error() -> None:
    supply = AsyncMock(side_effect=TimeoutError)

    with pytest.raises(TendSourceError, match=r"^TimeoutError$"):
        await _stream_supplier(supply)()

    supply.assert_awaited_once_with()


@pytest.mark.parametrize(
    ("preload", "hls", "recording", "recovers"),
    [
        (False, True, False, False),
        (True, True, False, False),
        (False, True, True, True),
        (False, False, True, False),
        (False, False, True, True),
        (True, True, True, False),
        (True, True, True, True),
    ],
)
async def test_stalled_outputs_expire_without_shortening_recordings(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    live: TendLiveStream,
    open_session: AsyncMock,
    preload: bool,
    hls: bool,
    recording: bool,
    recovers: bool,
) -> None:
    entity = _audio_entity("vkp-camera")
    entity._media.live = live
    stream = Stream(
        hass,
        "rtsp://127.0.0.1/test",
        {},
        STREAM_SETTINGS_NON_LL_HLS,
        DynamicStreamSettings(preload_stream=preload),
    )
    entity.stream = stream
    with patch.object(entity, "async_write_ha_state"):
        try:
            assert await entity.async_create_stream() is stream
            if live._opening is not None:
                await live._opening.task
            if hls:
                stream.add_provider(HLS_PROVIDER)
            if recording:
                recorder = stream.add_provider(RECORDER_PROVIDER, timeout=OUTPUT_STARTUP_TIMEOUT)
                assert isinstance(recorder, RecorderOutput)
            stream._async_update_state(True)
            for _ in range(2):
                live._on_frame(SPS + PPS + IDR)
                freezer.tick(timedelta(seconds=OUTPUT_STARTUP_TIMEOUT // 2 - 1))
                async_fire_time_changed(hass)
                await hass.async_block_till_done()
                assert (HLS_PROVIDER in stream.outputs()) is hls
                assert (RECORDER_PROVIDER in stream.outputs()) is recording
                stream._async_update_state(False)
                stream._async_update_state(True)
            live._on_frame(SPS + PPS + IDR)
            if recovers:
                stream.outputs()[RECORDER_PROVIDER]._async_put(MagicMock())
            freezer.tick(timedelta(seconds=3))
            async_fire_time_changed(hass)
            await hass.async_block_till_done()
            assert (RECORDER_PROVIDER in stream.outputs()) is recovers
            assert (HLS_PROVIDER in stream.outputs()) is preload
            await live._close_if_idle()
            if recovers or preload:
                open_session.return_value.close.assert_not_awaited()
            else:
                open_session.return_value.close.assert_awaited_once()
            if recovers:
                await stream.remove_provider(stream.outputs()[RECORDER_PROVIDER])
                await live._close_if_idle()
                if not preload:
                    open_session.return_value.close.assert_awaited_once()
        finally:
            await stream.stop()
