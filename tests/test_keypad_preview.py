"""Passive keypad previews, persistence, and cleanup without cloud requests."""

import asyncio
import base64
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.myq._vendor.myqcloud import MyQCamera
from custom_components.myq.camera import MyQCameraEntity
from custom_components.myq.camera_media import CameraMedia
from custom_components.myq.keypad_preview import KeypadPreview

SPS = b"\0\0\0\1\x67synthetic-sps"
PPS = b"\0\0\0\1\x68synthetic-pps"
IDR = b"\0\0\0\1\x65synthetic-idr"
JPEG = b"\xff\xd8synthetic-jpeg"
KEYPAD = MyQCamera("TC-0007-20000001", True, "vkp-camera")


async def test_keypad_preview_requests_do_not_authorize_poll_or_start_live(
    hass: HomeAssistant,
) -> None:
    coordinator = MagicMock(hass=hass)
    coordinator.cameras = {KEYPAD.serial_number: KEYPAD}
    coordinator.client.async_get_camera_image = AsyncMock()
    coordinator.client.async_access_token = AsyncMock()
    camera = MyQCameraEntity(CameraMedia(coordinator, KEYPAD))
    for _ in range(3):
        assert await camera.async_camera_image() is None
    assert camera._media.live is None
    coordinator.client.async_get_camera_image.assert_not_awaited()
    coordinator.client.async_access_token.assert_not_awaited()


async def test_preview_survives_reload_and_shares_local_conversion(hass: HomeAssistant) -> None:
    first = KeypadPreview(hass, KEYPAD.serial_number)
    process = MagicMock(returncode=0, communicate=AsyncMock(return_value=(JPEG, b"")))
    with (
        patch("custom_components.myq.keypad_preview.async_setup_component", return_value=True),
        patch("custom_components.myq.keypad_preview.get_ffmpeg_manager") as manager,
        patch("asyncio.create_subprocess_exec", return_value=process) as spawn,
    ):
        manager.return_value.binary = "ffmpeg"
        first.received(SPS + PPS + IDR)
        results = await asyncio.gather(first.image(), first.image())
        assert tuple(results) == (JPEG, JPEG)
        spawn.assert_awaited_once()
        process.communicate.assert_awaited_once_with(SPS + PPS + IDR)
        captured_at = first.captured_at
        assert captured_at is not None
        process.returncode = 1
        first.received(IDR + b"invalid")
        await first.close()
        assert first.captured_at == captured_at
        assert await first.image() == JPEG
        restored = KeypadPreview(hass, KEYPAD.serial_number)
        await restored.load()
        assert restored.captured_at == captured_at and await restored.image() == JPEG
        assert spawn.await_count == 2


@pytest.mark.parametrize(
    "stored",
    [
        {"frame": "!", "at": 1.0},
        {"frame": base64.b64encode(IDR).decode(), "at": float("nan")},
        {"frame": base64.b64encode(IDR).decode(), "at": float("inf")},
        {"frame": base64.b64encode(IDR).decode(), "at": True},
        {"frame": "x" * 4_000_001, "at": 1.0},
    ],
)
async def test_bad_persisted_preview_does_not_start_decoder(
    hass: HomeAssistant, stored: dict[str, str | float]
) -> None:
    preview = KeypadPreview(hass, KEYPAD.serial_number)
    with patch.object(preview._store, "async_load", return_value=stored):
        await preview.load()
    with patch("asyncio.create_subprocess_exec") as spawn:
        assert await preview.image() is None
        spawn.assert_not_awaited()


async def test_cancelled_conversion_reaps_decoder(hass: HomeAssistant) -> None:
    preview = KeypadPreview(hass, KEYPAD.serial_number)
    process = MagicMock(
        returncode=None, communicate=AsyncMock(side_effect=asyncio.CancelledError), wait=AsyncMock()
    )
    with (
        patch("custom_components.myq.keypad_preview.async_setup_component", return_value=True),
        patch("custom_components.myq.keypad_preview.get_ffmpeg_manager"),
        patch("asyncio.create_subprocess_exec", return_value=process),
        pytest.raises(asyncio.CancelledError),
    ):
        preview.received(SPS + PPS + IDR)
        await preview.image()
    process.kill.assert_called_once()
    process.wait.assert_awaited_once()


async def test_final_pending_snapshot_updates_the_sensor_on_detach(hass: HomeAssistant) -> None:
    coordinator = MagicMock(hass=hass, cameras={KEYPAD.serial_number: KEYPAD})
    media = CameraMedia(coordinator, KEYPAD)
    listener = MagicMock()
    await media.attach(audio=False, update=listener)
    preview = media.preview
    assert preview is not None
    publish = coordinator.keypad_diagnostics.async_set_snapshot_time
    with patch.object(preview, "_decode", return_value=JPEG):
        preview.received(SPS + PPS + IDR)
        assert await preview.image() == JPEG
        publish.reset_mock()
        listener.reset_mock()
        preview.received(SPS + PPS + IDR + b"second")
        await media.detach(audio=False)

    restored = KeypadPreview(hass, KEYPAD.serial_number)
    await restored.load()
    assert restored.captured_at is not None
    publish.assert_called_once_with(KEYPAD.serial_number, restored.captured_at)
    listener.assert_not_called()


async def test_late_keypad_views_restore_one_local_preview(hass: HomeAssistant) -> None:
    unknown = MyQCamera(KEYPAD.serial_number)
    coordinator = MagicMock(hass=hass, cameras={unknown.serial_number: unknown})
    media = CameraMedia(coordinator, unknown)
    await media.attach(audio=False, update=MagicMock())
    await media.attach(audio=True, update=MagicMock())
    coordinator.cameras[unknown.serial_number] = KEYPAD
    stored = {"jpeg": base64.b64encode(JPEG).decode(), "at": 1.0}
    try:
        with patch(
            "custom_components.myq.keypad_preview.Store.async_load", return_value=stored
        ) as load:
            images = await asyncio.gather(media.image(audio=False), media.image(audio=True))
            assert tuple(images) == (JPEG, JPEG)
            load.assert_awaited_once()
            coordinator.client.async_get_camera_image.assert_not_called()
            coordinator.client.async_prepare_keypad.assert_not_called()
    finally:
        await media.detach(audio=True)
        await media.detach(audio=False)
