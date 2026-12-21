"""Camera view teardown during concurrent stream requests."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.camera.prefs import DynamicStreamSettings
from homeassistant.core import HomeAssistant

from custom_components.myq._vendor.myqcloud import MyQCamera
from custom_components.myq.camera import MyQCameraEntity
from custom_components.myq.camera_media import CameraMedia

CAMERA = MyQCamera("TC-0007-12345678", True, "vkp-camera")


@pytest.fixture
def media(hass: HomeAssistant) -> CameraMedia:
    coordinator = MagicMock(hass=hass, cameras={CAMERA.serial_number: CAMERA}, config_entry=None)
    coordinator.client.async_access_token = AsyncMock(return_value="token")
    coordinator.client.async_get_camera_alias = AsyncMock(return_value="account:camera")
    return CameraMedia(coordinator, CAMERA)


@pytest.mark.parametrize("sibling", [False, True])
async def test_late_provider_request_cannot_reopen_removed_source(
    media: CameraMedia, sibling: bool
) -> None:
    closing, release = asyncio.Event(), asyncio.Event()

    async def pause_close(**kwargs: object) -> None:
        closing.set()
        await release.wait()

    await media.attach(audio=True, update=MagicMock())
    if sibling:
        await media.attach(audio=False, update=MagicMock())
    with patch("custom_components.myq.camera_media.TendLiveStream") as factory:
        live = factory.return_value
        live.source_url = AsyncMock(return_value="rtsp://127.0.0.1/test")
        live.close_source = AsyncMock(side_effect=pause_close)
        live.close = AsyncMock(side_effect=pause_close)
        assert await media.source_url(audio=True)
        async with asyncio.timeout(2), asyncio.TaskGroup() as group:
            group.create_task(media.detach(audio=True))
            await closing.wait()
            refresh = group.create_task(media.source_url(audio=True))
            await asyncio.sleep(0)
            release.set()
        assert refresh.result() is None
        assert await media.source_url(audio=True) is None
        factory.assert_called_once()
        live.source_url.assert_awaited_once_with(audio=True)
        if sibling:
            assert await media.source_url(audio=False)
            await media.detach(audio=False)
        assert media.live is None


@pytest.mark.parametrize("audio", [False, True])
@pytest.mark.parametrize("other_viewer", [False, True])
async def test_removal_cancels_only_the_departing_views_playback(
    media: CameraMedia,
    open_session: AsyncMock,
    audio: bool,
    other_viewer: bool,
    socket_enabled: None,
) -> None:
    del socket_enabled
    started, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def wake(camera: MyQCamera) -> str:
        assert camera == CAMERA
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "account:camera"

    client = media.coordinator.client
    prepare = AsyncMock(side_effect=wake)
    token = AsyncMock(return_value="token")
    leaving = MyQCameraEntity(media, audio=audio)
    remaining = MyQCameraEntity(media, audio=not audio)
    with (
        patch.object(client, "async_prepare_keypad", prepare),
        patch.object(client, "async_access_token", token),
    ):
        for view in (leaving, remaining):
            await view.async_added_to_hass()
            assert await view.stream_source()
            view.stream = MagicMock(
                dynamic_stream_settings=DynamicStreamSettings(), stop=AsyncMock()
            )
            view.stream.outputs.return_value = {}
        live = media.live
        assert live is not None
        try:
            async with asyncio.timeout(2), asyncio.TaskGroup() as group:
                playback = group.create_task(leaving.async_create_stream())
                await started.wait()
                if other_viewer:
                    other = group.create_task(live.prepare_for_playback(audio=not audio))
                    await asyncio.sleep(0)
                    assert live._opening is not None and live._opening.waiters == 2
                await leaving.async_will_remove_from_hass()
                assert cancelled.is_set() != other_viewer
                assert await playback is None
                assert await leaving.async_create_stream() is None
                release.set()
                if other_viewer:
                    assert await other
            if other_viewer:
                token.assert_awaited_once()
                open_session.assert_awaited_once()
            else:
                token.assert_not_awaited()
                open_session.assert_not_awaited()
            prepare.assert_awaited_once_with(CAMERA)
        finally:
            release.set()
            await remaining.async_will_remove_from_hass()


async def test_caller_cancellation_propagates_during_view_removal(media: CameraMedia) -> None:
    started, stopping, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def prepare(**kwargs: object) -> bool:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopping.set()
            await release.wait()
        return True

    view = MyQCameraEntity(media)
    view.stream = MagicMock(stop=AsyncMock())
    media.live = MagicMock(prepare_for_playback=prepare, close=AsyncMock())
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        playback = group.create_task(view.async_create_stream())
        await started.wait()
        playback.cancel()
        await stopping.wait()
        removal = group.create_task(view.async_will_remove_from_hass())
        await asyncio.sleep(0)
        release.set()
        await removal
    assert playback.cancelled()


async def test_removal_releases_stream_update_callback(media: CameraMedia) -> None:
    view = MyQCameraEntity(media)
    stream = MagicMock(
        dynamic_stream_settings=DynamicStreamSettings(),
        outputs=MagicMock(return_value={}),
        set_update_callback=MagicMock(),
        stop=AsyncMock(),
    )
    stream.set_update_callback(view._handle_stream_update)
    view.stream = stream

    await view.async_will_remove_from_hass()

    assert stream.set_update_callback.call_count == 2
    callback = stream.set_update_callback.call_args_list[-1].args[0]
    assert getattr(callback, "__self__", None) is not view


@pytest.mark.parametrize("audio", [False, True])
async def test_cancelled_removal_waiting_for_sibling_closes_last_source(
    media: CameraMedia, audio: bool
) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def pause_close(**kwargs: object) -> None:
        started.set()
        await release.wait()

    first = MyQCameraEntity(media, audio=audio)
    last = MyQCameraEntity(media, audio=not audio)
    for view in (first, last):
        await view.async_added_to_hass()
    with patch("custom_components.myq.camera_media.TendLiveStream") as factory:
        live = factory.return_value
        live.close_source = AsyncMock(side_effect=pause_close)
        live.close = AsyncMock()
        live.source_url = AsyncMock(return_value="http://127.0.0.1/view")
        assert await media.source_url(audio=False)
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        group.create_task(first.async_will_remove_from_hass())
        await started.wait()
        removal = group.create_task(last.async_will_remove_from_hass())
        await asyncio.sleep(0)
        assert media.is_detached(audio=not audio)
        removal.cancel()
        await asyncio.sleep(0)
        assert not removal.done()
        removal.cancel()
        release.set()
    assert removal.cancelled()
    live.close_source.assert_awaited_once_with(audio=audio)
    live.close.assert_awaited_once()
    assert media.live is None
    assert not media._listeners
