"""Live TC camera playback across the Home Assistant, myQ and Tend interfaces."""

import asyncio
from collections.abc import AsyncGenerator, Generator
from dataclasses import replace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientSession
from homeassistant.components.camera import Camera
from homeassistant.core import HomeAssistant

from custom_components.myq._vendor.myqcloud import (
    MyQApiError,
    MyQAuth,
    MyQAuthenticationError,
    MyQCamera,
    MyQClient,
    MyQRateLimitError,
)
from custom_components.myq._vendor.myqcloud.exceptions import MyQWakeTimeoutError
from custom_components.myq._vendor.tendcam import TendSession, TendStreamError
from custom_components.myq.camera import MyQCameraEntity
from custom_components.myq.keypad_preview import KeypadPreview
from custom_components.myq.keypad_state import KeypadState

from .http import FakeResponse, FakeSession

KEYPAD = MyQCamera("TC-0007-20000001", True, "vkp-camera")
SPS = b"\x00\x00\x00\x01\x67s"
PPS = b"\x00\x00\x00\x01\x68p"
IDR = b"\x00\x00\x00\x01\x65i"
PFRAME = b"\x00\x00\x00\x01\x61p"


@pytest.fixture
def open_session() -> Generator[AsyncMock]:
    with patch.object(TendSession, "open", new_callable=AsyncMock) as opened:
        opened.return_value = MagicMock(ended=False, media_path="unknown", close=AsyncMock())
        yield opened


@pytest.fixture
def coordinator(hass: HomeAssistant) -> MagicMock:
    coordinator = MagicMock(hass=hass, cameras={KEYPAD.serial_number: KEYPAD}, config_entry=None)
    coordinator.client.async_prepare_keypad = AsyncMock(return_value="account:camera")
    coordinator.client.async_access_token = AsyncMock(return_value="token")
    return coordinator


@pytest.fixture
async def entity(coordinator: MagicMock, socket_enabled: None) -> AsyncGenerator[MyQCameraEntity]:
    del socket_enabled
    camera = MyQCameraEntity(coordinator, KEYPAD)
    try:
        yield camera
    finally:
        await camera.async_will_remove_from_hass()


async def test_keypad_viewers_share_video_previews_and_diagnostics(
    entity: MyQCameraEntity, coordinator: MagicMock, open_session: AsyncMock
) -> None:
    state = KeypadState()
    one_viewer = asyncio.Event()

    def observe(serial: str, event: str, value: str | float | int | None) -> None:
        assert serial == KEYPAD.serial_number
        state.stream_event(event, value)
        if event == "consumers" and value == 1:
            one_viewer.set()

    coordinator.keypad_diagnostics.async_stream_event.side_effect = observe
    url = await entity.stream_source()
    assert url is not None and url.startswith("http://127.0.0.1:") and url.endswith(".h264")
    coordinator.client.async_prepare_keypad.assert_not_called()
    coordinator.client.async_access_token.assert_not_called()
    assert replace(state).phase == "idle" and state.active_consumers == 0
    async with ClientSession() as client:
        first, second = await asyncio.gather(client.get(url), client.get(url))
        assert first.content_type == second.content_type == "video/h264"
        assert replace(state).phase == "connecting" and state.active_consumers == 2
        open_session.assert_awaited_once()
        coordinator.client.async_prepare_keypad.assert_awaited_once_with(KEYPAD)
        coordinator.client.async_access_token.assert_awaited_once()
        assert open_session.await_args is not None
        on_frame = open_session.await_args.args[2]
        on_frame(PFRAME)
        assert replace(state).first_frame_seconds is None
        open_session.return_value.media_path = "lan"
        with patch.object(KeypadPreview, "received") as received:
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
    with patch.object(Camera, "async_create_stream", new_callable=AsyncMock):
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
    session = FakeSession(
        request_responses=[
            FakeResponse("", status=503, body="unavailable"),
            FakeResponse("", body="{}"),
            FakeResponse(
                "",
                body='{"id":"20000001","alias":"account:camera","status":{"pwr":{"sleepMode":"FP"}}}',
            ),
        ]
    )
    auth = MagicMock(spec=MyQAuth)
    auth.async_access_token = AsyncMock(return_value="synthetic-token")
    coordinator.client = MyQClient(cast(ClientSession, session), auth)
    await entity.stream_source()
    stream = entity._live_stream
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
    stream = entity._live_stream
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
