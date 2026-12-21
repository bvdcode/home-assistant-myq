"""Live TC camera playback across the Home Assistant, myQ and Tend interfaces."""

import asyncio
from collections.abc import AsyncGenerator
from dataclasses import replace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientResponse, ClientSession, web
from homeassistant.components.camera import Camera
from homeassistant.components.camera.prefs import DynamicStreamSettings
from homeassistant.core import HomeAssistant

from custom_components.myq._vendor.myqcloud import (
    GarageDoor,
    MyQApiError,
    MyQAuth,
    MyQAuthenticationError,
    MyQCamera,
    MyQClient,
    MyQRateLimitError,
)
from custom_components.myq._vendor.myqcloud.exceptions import MyQWakeTimeoutError
from custom_components.myq._vendor.tendcam import TendStreamError
from custom_components.myq.camera import MyQCameraEntity
from custom_components.myq.camera_media import CameraMedia
from custom_components.myq.keypad_preview import KeypadPreview
from custom_components.myq.keypad_state import KeypadState
from tests.rtsp import RtspViewers, Viewer
from tests.tend import IDR, PFRAME, PPS, SPS

from .http import FakeResponse, FakeSession

KEYPAD = MyQCamera("TC-0007-20000001", True, "vkp-camera")
POWERED = '{"id":"20000001","alias":"account:camera","status":{"pwr":{"sleepMode":"FP"}}}'


class _PendingResponse(FakeResponse):
    def __init__(self, body: str) -> None:
        super().__init__("", body=body)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def read(self) -> bytes:
        self.entered.set()
        await self.release.wait()
        return await super().read()


def _keypad_session(coordinator: MagicMock, *responses: FakeResponse) -> FakeSession:
    session = FakeSession(request_responses=list(responses))
    auth = MagicMock(spec=MyQAuth)
    auth.async_access_token = AsyncMock(return_value="synthetic-token")
    coordinator.client = MyQClient(cast(ClientSession, session), auth)
    return session


@pytest.fixture
def coordinator(hass: HomeAssistant) -> MagicMock:
    coordinator = MagicMock(hass=hass, cameras={KEYPAD.serial_number: KEYPAD}, config_entry=None)
    coordinator.client.async_prepare_keypad = AsyncMock(return_value="account:camera")
    coordinator.client.async_access_token = AsyncMock(return_value="token")
    return coordinator


@pytest.fixture
async def entity(coordinator: MagicMock, socket_enabled: None) -> AsyncGenerator[MyQCameraEntity]:
    del socket_enabled
    camera = MyQCameraEntity(CameraMedia(coordinator, KEYPAD))
    try:
        yield camera
    finally:
        await camera.async_will_remove_from_hass()


@pytest.mark.parametrize("audio", [False, True])
async def test_keypad_viewers_share_video_previews_and_diagnostics(
    entity: MyQCameraEntity, coordinator: MagicMock, open_session: AsyncMock, audio: bool
) -> None:
    state = KeypadState()
    one_viewer = asyncio.Event()

    def observe(serial: str, event: str, value: str | float | int | None) -> None:
        assert serial == KEYPAD.serial_number
        state.stream_event(event, value)
        if event == "consumers" and value == 1:
            one_viewer.set()

    coordinator.keypad_diagnostics.async_stream_event.side_effect = observe
    view = MyQCameraEntity(entity._media, audio=True) if audio else entity
    with patch.object(KeypadPreview, "received") as received:
        url = await view.stream_source()
    assert url is not None
    coordinator.client.async_prepare_keypad.assert_not_called()
    coordinator.client.async_access_token.assert_not_called()
    assert replace(state).phase == "idle" and state.active_consumers == 0
    async with ClientSession() as http, RtspViewers() as rtsp:
        first: Viewer | ClientResponse
        second: Viewer | ClientResponse
        if audio:
            assert url.startswith("rtsp://127.0.0.1:")
            readers = await asyncio.gather(rtsp.play(url), rtsp.play(url))
            assert all(reader.status == 200 for reader in readers)
            first, second = readers
        else:
            assert url.startswith("http://127.0.0.1:") and url.endswith(".h264")
            responses = await asyncio.gather(http.get(url), http.get(url))
            assert all(response.content_type == "video/h264" for response in responses)
            first, second = responses
        assert replace(state).phase == "connecting" and state.active_consumers == 2
        open_session.assert_awaited_once()
        coordinator.client.async_prepare_keypad.assert_awaited_once_with(KEYPAD)
        coordinator.client.async_access_token.assert_awaited_once()
        assert open_session.await_args is not None
        on_frame = open_session.await_args.args[2]
        on_frame(PFRAME)
        assert replace(state).first_frame_seconds is None
        open_session.return_value.media_path = "lan"
        on_frame(SPS + PPS + IDR)
        received.assert_called_once_with(SPS + PPS + IDR)
        assert replace(state).session_active and replace(state).first_frame_seconds is not None
        assert replace(state).transport == "lan" and state.last_transport == "lan"
        one_viewer.clear()
        first.close()
        await asyncio.wait_for(one_viewer.wait(), 1)
        assert replace(state).active_consumers == 1 and state.session_active
        on_frame(b"")
        on_frame(b"")
        assert replace(state).session_errors == 1 and state.last_failure == "VideoEnded"
        assert replace(state).phase == "error" and not replace(state).session_active
        second.close()


@pytest.mark.parametrize("order", ["rtsp-only", "http-first", "rtsp-first"])
async def test_rtsp_retry_during_keypad_startup_sends_one_wakeup(
    entity: MyQCameraEntity,
    coordinator: MagicMock,
    open_session: AsyncMock,
    order: str,
) -> None:
    powered = _PendingResponse(POWERED)
    session = _keypad_session(coordinator, FakeResponse("", body="{}"), powered)
    view = MyQCameraEntity(entity._media, audio=True)
    url = await view.stream_source()
    assert url is not None and not session.calls
    live = entity._media.live
    assert live is not None
    joined, left = asyncio.Event(), asyncio.Event()
    play = live._http._play

    async def watch_video(request: web.Request) -> web.StreamResponse:
        joined.set()
        try:
            return await play(request)
        finally:
            left.set()

    async with asyncio.timeout(3), RtspViewers() as clients, ClientSession() as http:
        first = asyncio.create_task(clients.play(url))
        await powered.entered.wait()
        video = None
        if order != "rtsp-only":
            live._http._play = watch_video
            video_url = await entity.stream_source()
            assert video_url is not None
            video = asyncio.create_task(http.get(video_url))
            await joined.wait()
            if order == "http-first":
                video.cancel()
                await left.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        await clients.aclose()
        await asyncio.gather(*live._rtsp._clients)
        if video is not None:
            if order == "rtsp-first":
                video.cancel()
                await left.wait()
            with pytest.raises(asyncio.CancelledError):
                await video
        assert [call.method for call in session.calls] == ["POST", "GET"]
        assert "/do/wakeup?" in session.calls[0].url
        open_session.assert_not_awaited()
        powered.release.set()
        assert (await clients.play(url)).status == 200
        assert [call.method for call in session.calls] == ["POST", "GET"]
        open_session.assert_awaited_once()


async def test_disabling_only_active_view_stops_keypad_recovery(
    entity: MyQCameraEntity, coordinator: MagicMock, open_session: AsyncMock
) -> None:
    waking = _PendingResponse("{}")
    session = _keypad_session(
        coordinator,
        FakeResponse("", body="{}"),
        FakeResponse("", body=POWERED),
        waking,
        FakeResponse("", body=POWERED),
    )
    view = MyQCameraEntity(entity._media, audio=True)
    await entity.async_added_to_hass()
    await view.async_added_to_hass()
    url = await view.stream_source()
    live = entity._media.live
    assert url and live is not None
    async with asyncio.timeout(3), RtspViewers() as clients:
        first = await clients.play(url)
        previous = open_session.return_value
        previous.ended = True
        live._on_frame(b"")
        await waking.entered.wait()
        assert await first.reader.read() == b""
        open_session.return_value = MagicMock(ended=False, close=AsyncMock())
        view.stream = MagicMock(dynamic_stream_settings=DynamicStreamSettings(), stop=AsyncMock())
        view.stream.outputs.return_value = {}
        retry = asyncio.Event()
        previous.close.side_effect = retry.set
        playback = asyncio.create_task(view.async_create_stream())
        await retry.wait()
        opening = live._opening
        assert opening is not None
        await view.async_will_remove_from_hass()
        assert await playback is None
        waking.release.set()
        await asyncio.wait((opening.task,))
        assert [call.method for call in session.calls] == ["POST", "GET", "POST"]
        open_session.assert_awaited_once()
        assert await entity.stream_source()


async def test_ha_playback_waits_for_wake_before_opening_http_source(
    entity: MyQCameraEntity, coordinator: MagicMock, open_session: AsyncMock
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_prepare(camera: MyQCamera) -> str:
        assert camera == KEYPAD
        entered.set()
        await release.wait()
        return "test:camera"

    coordinator.client.async_prepare_keypad.side_effect = slow_prepare
    url = await entity.stream_source()
    assert url is not None
    stream = MagicMock(dynamic_stream_settings=DynamicStreamSettings())
    stream.outputs.return_value = {}
    with patch.object(Camera, "async_create_stream", return_value=stream):
        playback = asyncio.create_task(entity.async_create_stream())
        await asyncio.wait_for(entered.wait(), 1)
        assert not playback.done()
        release.set()
        await asyncio.wait_for(playback, 1)
    async with ClientSession() as http, http.get(url) as response:
        assert response.status == 200
    open_session.assert_awaited_once()


async def test_concurrent_viewers_share_failed_wake_and_retry_only_after_delay(
    entity: MyQCameraEntity, coordinator: MagicMock, open_session: AsyncMock
) -> None:
    session = _keypad_session(
        coordinator,
        FakeResponse("", status=503, body="unavailable"),
        FakeResponse("", body="{}"),
        FakeResponse("", body=POWERED),
    )
    await entity.stream_source()
    stream = entity._media.live
    assert stream is not None
    with patch("custom_components.myq._vendor.tendcam.stream.monotonic", return_value=100) as clock:
        results = await asyncio.gather(
            *(stream.prepare_for_playback() for _ in range(3)), return_exceptions=True
        )
        assert all(isinstance(result, TendStreamError) for result in results)
        assert len({str(result) for result in results}) == 1
        assert [call.method for call in session.calls] == ["POST"]
        open_session.assert_not_awaited()
        clock.return_value = 129
        with pytest.raises(TendStreamError):
            await stream.prepare_for_playback()
        assert len(session.calls) == 1
        clock.return_value = 130
        await asyncio.gather(stream.prepare_for_playback(), stream.prepare_for_playback())
        assert [call.method for call in session.calls] == ["POST", "POST", "GET"]
        open_session.assert_awaited_once()


@pytest.mark.parametrize(
    ("failure", "expected", "delay"),
    [
        (MyQApiError("private"), "MyQApiError", 30),
        (MyQAuthenticationError("private"), "MyQAuthenticationError", 30),
        (MyQWakeTimeoutError("private"), "MyQWakeTimeoutError", 30),
        (MyQRateLimitError(90), "retry after 90s", 90),
        (OSError("private"), "OSError", 30),
    ],
)
async def test_keypad_preparation_preserves_error_category_and_retry_delay(
    entity: MyQCameraEntity,
    coordinator: MagicMock,
    open_session: AsyncMock,
    failure: Exception,
    expected: str,
    delay: int,
) -> None:
    prepare = coordinator.client.async_prepare_keypad
    prepare.side_effect = [failure, "account:camera"]
    await entity.stream_source()
    stream = entity._media.live
    assert stream is not None
    with patch("custom_components.myq._vendor.tendcam.stream.monotonic", return_value=100) as clock:
        with pytest.raises(TendStreamError, match=expected) as result:
            await stream.prepare_for_playback()
        assert "private" not in str(result.value)
        clock.return_value = 100 + delay - 1
        with pytest.raises(TendStreamError, match=expected):
            await stream.prepare_for_playback()
        prepare.assert_awaited_once_with(KEYPAD)
        open_session.assert_not_awaited()
        clock.return_value += 1
        await stream.prepare_for_playback()
        assert prepare.await_count == 2
        open_session.assert_awaited_once()


@pytest.mark.parametrize("bind_first", [False, True])
async def test_late_keypad_discovery_shares_wake_on_existing_rtsp_url(
    coordinator: MagicMock, open_session: AsyncMock, socket_enabled: None, bind_first: bool
) -> None:
    del socket_enabled
    unknown = MyQCamera(KEYPAD.serial_number)
    door = GarageDoor("account", "door", "Garage", "GDO", "closed", True, camera=unknown)
    coordinator.data = {door.serial_number: door}
    media = CameraMedia(coordinator, unknown, door=door)
    view = MyQCameraEntity(media, audio=True)
    started, release = asyncio.Event(), asyncio.Event()

    async def wake(camera: MyQCamera) -> str:
        assert camera == KEYPAD
        started.set()
        await release.wait()
        return "account:camera"

    coordinator.client.async_prepare_keypad.side_effect = wake
    try:
        url = await view.stream_source() if bind_first else None
        coordinator.data[door.serial_number] = replace(door, camera=KEYPAD)
        if url is None:
            url = await view.stream_source()
        live = media.live
        assert url is not None and live is not None
        async with asyncio.timeout(3), RtspViewers() as clients:
            first = asyncio.create_task(clients.play(url))
            await started.wait()
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            await clients.aclose()
            await asyncio.gather(*live._rtsp._clients)
            release.set()
            assert (await clients.play(url)).status == 200
            coordinator.client.async_prepare_keypad.assert_awaited_once_with(KEYPAD)
            open_session.assert_awaited_once()
            assert live._idle_timeout == 20
            assert await view.stream_source() == url
            assert media.preview is not None
            coordinator.keypad_diagnostics.async_stream_event.assert_any_call(
                KEYPAD.serial_number, "consumers", 1
            )
            with patch.object(KeypadPreview, "_decode", return_value=b"jpeg"):
                live._on_frame(SPS + PPS + IDR)
                assert await view.async_camera_image() == b"jpeg"
            coordinator.client.async_get_camera_image.assert_not_called()
    finally:
        release.set()
        await view.async_will_remove_from_hass()
