import asyncio
from dataclasses import replace
from typing import cast
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientConnectionError
from homeassistant.components.camera import CameraEntityFeature, async_get_image, ws_camera_stream
from homeassistant.components.camera.const import StreamType
from homeassistant.components.camera.helper import get_camera_from_entity_id
from homeassistant.components.camera.prefs import DynamicStreamSettings
from homeassistant.components.camera.webrtc import (
    CameraWebRTCProvider,
    async_register_webrtc_provider,
)
from homeassistant.components.stream import Stream
from homeassistant.components.stream.core import STREAM_SETTINGS_NON_LL_HLS
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.translation import async_get_translations
from homeassistant.setup import async_setup_component
from homeassistant.util.ssl import client_context
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myq._vendor.myqcloud import (
    MFA_METHOD_EMAIL,
    GarageDoor,
    MyQApiError,
    MyQAuthenticationError,
    MyQCamera,
    MyQDevices,
)
from custom_components.myq._vendor.myqcloud.const import TEND_PARTNER_ID
from custom_components.myq._vendor.tendcam import (
    TendConfig,
    TendLiveStream,
    TendSourceError,
    TendStreamError,
)
from custom_components.myq.camera import MyQCameraEntity
from custom_components.myq.camera_media import SNAPSHOT_FRAME_INTERVAL, CameraMedia
from custom_components.myq.const import CONF_EMAIL, CONF_MFA_METHOD, CONF_TOKENS, DOMAIN
from custom_components.myq.runtime import MyQRuntimeData
from tests.tend import TEND_CONFIG

EMAIL = "driver@example.com"
IMAGE = b"\xff\xd8\xff\xe0jpeg"
DOOR = GarageDoor(
    "account-1",
    "door-1",
    "Main garage",
    "Wi-Fi GDO",
    "closed",
    True,
    camera=MyQCamera("TC-0005-10000001", True, "Integrated camera"),
)


async def test_camera_returns_snapshot_for_attached_camera() -> None:
    entity, coordinator = _entity(DOOR)

    assert await entity.async_camera_image(640, 360) == IMAGE

    coordinator.client.async_get_camera_image.assert_awaited_once_with(DOOR.camera)
    assert entity.unique_id == "door-1_camera"
    assert entity.extra_state_attributes == {"camera_serial_prefix": "TC"}
    assert entity.model == "Integrated camera"
    assert entity.supported_features == CameraEntityFeature.STREAM


async def test_live_stream_is_available_only_for_tc_camera() -> None:
    tc_entity, coordinator = _entity(DOOR)
    coordinator.client.async_access_token = AsyncMock(return_value="token")
    with patch("custom_components.myq.camera_media.TendLiveStream") as stream_class:
        stream_class.return_value.source_url = AsyncMock(
            return_value="http://127.0.0.1:1234/test.h264"
        )
        assert await tc_entity.stream_source() == "http://127.0.0.1:1234/test.h264"
        stream_class.assert_called_once_with(
            ANY,
            ANY,
            config=TendConfig(partner_id=TEND_PARTNER_ID, ssl_context=client_context()),
            idle_seconds=None,
            on_snapshot=None,
            lan_only=False,
            fallback_target_supplier=ANY,
            on_diagnostic=None,
            prepare_on_disconnect=False,
        )
        target, token = stream_class.call_args.args
        assert (await target()).opener_serial == "door-1"
        coordinator.client.async_get_camera_alias.assert_not_called()
        assert await token() == "token"
        coordinator.client.async_get_camera_alias = AsyncMock(return_value="account:camera")
        fallback = stream_class.call_args.kwargs["fallback_target_supplier"]
        assert (await fallback()).destination == "account:camera"

    other = replace(DOOR, camera=MyQCamera("GW-0005-10000001", True))
    other_entity, _ = _entity(other)
    assert other_entity.supported_features == 0
    assert await other_entity.stream_source() is None


async def test_live_stream_starts_fresh_after_entity_is_re_added(
    hass: HomeAssistant, socket_enabled: None
) -> None:
    del socket_enabled
    assert await async_setup_component(hass, "camera", {})
    provider = MagicMock(spec=CameraWebRTCProvider)
    provider.async_is_supported.return_value = True
    async_register_webrtc_provider(hass, provider)
    entry = _add_entry(hass)
    client = MagicMock()
    client.async_read_opener_setting = AsyncMock(return_value=None)
    client.async_get_devices = AsyncMock(return_value=MyQDevices((DOOR,)))
    registry = er.async_get(hass)
    with patch("custom_components.myq.MyQClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        try:
            camera_id = registry.async_get_entity_id("camera", DOMAIN, "door-1_camera")
            assert camera_id is not None
            camera = get_camera_from_entity_id(hass, camera_id)
            assert isinstance(camera, MyQCameraEntity)
            first = await camera.stream_source()
            assert first and first.startswith("http://127.0.0.1:")
            previous = camera._media.live
            assert previous is not None
            stream = MagicMock(stop=AsyncMock())
            camera.stream = stream
            provider.async_is_supported.reset_mock()
            with patch.object(previous, "close", wraps=previous.close) as close:
                registry.async_update_entity(camera_id, new_entity_id="camera.renamed")
                await hass.async_block_till_done()
                close.assert_awaited_once()
            stream.stop.assert_awaited_once()
            renamed = get_camera_from_entity_id(hass, "camera.renamed")
            assert renamed is camera
            assert renamed.stream is None
            assert StreamType.WEB_RTC in camera.camera_capabilities.frontend_stream_types
            second = await camera.stream_source()
            assert second and second != first
            provider.async_is_supported.assert_called_once_with(second)
            client.async_access_token.assert_not_called()
        finally:
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()


async def test_removing_preloaded_stream_stops_worker_without_changing_preferences(
    hass: HomeAssistant,
) -> None:
    entity, _ = _entity(DOOR)
    settings = DynamicStreamSettings(preload_stream=True)
    stream = Stream(
        hass,
        "http://127.0.0.1:1234/test.h264",
        {},
        STREAM_SETTINGS_NON_LL_HLS,
        settings,
    )
    with patch.object(stream, "_run_worker", stream._thread_quit.wait):
        await stream.start()
    worker = stream._thread
    assert worker is not None and worker.is_alive()
    entity.stream = stream

    try:
        await entity.async_will_remove_from_hass()

        assert not worker.is_alive()
        assert settings.preload_stream is True
    finally:
        stream._thread_quit.set()
        await hass.async_add_executor_job(worker.join, 1)


async def test_slow_camera_preload_does_not_delay_other_cameras() -> None:
    first, _ = _entity(DOOR)
    second, _ = _entity(replace(DOOR, serial_number="door-2"))
    entered, stopped = asyncio.Event(), asyncio.Event()

    async def token() -> str:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
        return "token"

    first._media.live = TendLiveStream(AsyncMock(), token, config=TEND_CONFIG)
    settings = DynamicStreamSettings(preload_stream=True)
    removed = MagicMock(dynamic_stream_settings=settings, start=AsyncMock(), stop=AsyncMock())
    remaining = MagicMock(dynamic_stream_settings=settings, start=AsyncMock())
    first.stream = removed
    second.stream = remaining

    async def preload() -> None:
        for entity in (first, second):
            stream = await entity.async_create_stream()
            if stream is not None:
                await stream.start()

    try:
        await asyncio.wait_for(preload(), 1)
        await asyncio.wait_for(entered.wait(), 1)
        removed.start.assert_awaited_once()
        remaining.start.assert_awaited_once()
        assert not stopped.is_set()
    finally:
        await asyncio.wait_for(first.async_will_remove_from_hass(), 1)
    assert stopped.is_set()
    removed.stop.assert_awaited_once()


@pytest.mark.parametrize(("language", "failure"), [("en", OSError), ("ru", TendStreamError)])
async def test_live_stream_failure_returns_a_localized_websocket_error(
    hass: HomeAssistant, language: str, failure: type[Exception]
) -> None:
    hass.config.language = language
    entity, _ = _entity(DOOR)
    entity.hass = hass
    entity.stream = MagicMock(dynamic_stream_settings=DynamicStreamSettings())
    entity._media.live = MagicMock(prepare_for_playback=AsyncMock(side_effect=failure("private")))
    connection = MagicMock()
    with patch("homeassistant.components.camera.get_camera_from_entity_id", return_value=entity):
        ws_camera_stream(hass, connection, {"id": 1, "entity_id": "camera.garage", "format": "hls"})
        await hass.async_block_till_done(wait_background_tasks=True)
    connection.async_handle_exception.assert_not_called()
    messages = await async_get_translations(hass, language, "exceptions", {DOMAIN})
    expected = messages[f"component.{DOMAIN}.exceptions.camera_stream_failed.message"]
    connection.send_error.assert_called_once_with(1, "start_stream_failed", expected)


async def test_concurrent_snapshot_requests_share_one_capture() -> None:
    entity, coordinator = _entity(DOOR)
    release = asyncio.Event()

    async def capture(camera: MyQCamera) -> bytes:
        await release.wait()
        return IMAGE

    coordinator.client.async_get_camera_image = AsyncMock(side_effect=capture)
    first = asyncio.create_task(entity.async_camera_image())
    audio = MyQCameraEntity(entity._media, audio=True)
    second = asyncio.create_task(audio.async_camera_image())
    await asyncio.sleep(0)
    release.set()

    assert [await first, await second] == [IMAGE, IMAGE]
    coordinator.client.async_get_camera_image.assert_awaited_once()
    assert await entity.async_camera_image() == IMAGE
    coordinator.client.async_get_camera_image.assert_awaited_once()


@pytest.mark.parametrize("audio", [False, True])
async def test_removed_view_stops_returning_images_during_shared_capture(audio: bool) -> None:
    video, coordinator = _entity(DOOR)
    sound = MyQCameraEntity(video._media, audio=True)
    leaving, remaining = (sound, video) if audio else (video, sound)
    entered, release = asyncio.Event(), asyncio.Event()

    async def capture(camera: MyQCamera) -> bytes:
        entered.set()
        await release.wait()
        return IMAGE

    coordinator.client.async_get_camera_image.side_effect = capture
    for view in (leaving, remaining):
        await view.async_added_to_hass()
    image_callback = leaving.async_camera_image
    try:
        with patch("custom_components.myq.camera_media.SNAPSHOT_FRAME_INTERVAL", 0):
            async with asyncio.timeout(2), asyncio.TaskGroup() as group:
                pending = group.create_task(image_callback())
                await entered.wait()
                queued = group.create_task(image_callback())
                await asyncio.sleep(0)
                await leaving.async_will_remove_from_hass()
                release.set()
            assert pending.result() is None
            assert queued.result() is None
            assert await image_callback() is None
        assert await remaining.async_camera_image() == IMAGE
        coordinator.client.async_get_camera_image.assert_awaited_once()
    finally:
        await remaining.async_will_remove_from_hass()


async def test_snapshot_viewers_share_one_capture_per_frame_interval() -> None:
    entity, coordinator = _entity(DOOR)
    with patch("custom_components.myq.camera_media.time.monotonic", return_value=100) as clock:
        assert await entity.async_camera_image() == IMAGE
        clock.return_value = 100 + SNAPSHOT_FRAME_INTERVAL - 0.1
        assert await entity.async_camera_image() == IMAGE
        coordinator.client.async_get_camera_image.assert_awaited_once()

        clock.return_value = 100 + SNAPSHOT_FRAME_INTERVAL
        coordinator.client.async_get_camera_image.return_value = IMAGE + b"new"
        assert await entity.async_camera_image() == IMAGE + b"new"
        assert coordinator.client.async_get_camera_image.await_count == 2


async def test_expired_snapshot_does_not_hide_a_capture_failure() -> None:
    entity, coordinator = _entity(DOOR)
    with patch("custom_components.myq.camera_media.time.monotonic", return_value=100) as clock:
        assert await entity.async_camera_image() == IMAGE
        clock.return_value = 100 + SNAPSHOT_FRAME_INTERVAL
        coordinator.client.async_get_camera_image.side_effect = MyQApiError("Snapshot unavailable")
        with pytest.raises(HomeAssistantError):
            await entity.async_camera_image()

        coordinator.client.async_get_camera_image.side_effect = None
        coordinator.client.async_get_camera_image.return_value = IMAGE + b"recovered"
        assert await entity.async_camera_image() == IMAGE + b"recovered"
        assert coordinator.client.async_get_camera_image.await_count == 3


@pytest.mark.parametrize("error_type", [MyQApiError, MyQAuthenticationError, ClientConnectionError])
async def test_camera_translates_snapshot_failure(
    error_type: type[MyQApiError | MyQAuthenticationError | ClientConnectionError],
) -> None:
    entity, coordinator = _entity(DOOR)
    error = error_type("Snapshot rejected")
    coordinator.client.async_get_camera_image.side_effect = error

    with pytest.raises(HomeAssistantError) as raised:
        await entity.async_camera_image()

    assert raised.value.__cause__ is error
    assert raised.value.translation_domain == DOMAIN
    assert raised.value.translation_key == "camera_image_failed"


@pytest.mark.parametrize(
    ("door_online", "camera_online", "available"),
    [
        (True, True, True),
        (True, None, True),
        (True, False, False),
        (False, True, False),
    ],
)
def test_camera_availability_follows_door_and_camera(
    door_online: bool,
    camera_online: bool | None,
    available: bool,
) -> None:
    door = replace(DOOR, online=door_online, camera=MyQCamera("TC-0005-10000001", camera_online))
    entity, _ = _entity(door)

    assert entity.available is available


async def test_missing_door_or_camera_has_no_snapshot() -> None:
    entity, coordinator = _entity(DOOR)

    for data in ({}, {"door-1": replace(DOOR, camera=None)}):
        coordinator.data = data
        assert entity.available is False
        assert await entity.async_camera_image() is None

    coordinator.client.async_get_camera_image.assert_not_awaited()


def _add_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=EMAIL,
        title=EMAIL,
        data={
            CONF_EMAIL: EMAIL,
            CONF_MFA_METHOD: MFA_METHOD_EMAIL,
            CONF_TOKENS: {
                "access_token": "access",
                "refresh_token": "refresh",
                "expires_at": 9876543210.0,
            },
        },
    )
    entry.add_to_hass(hass)
    return entry


async def test_setup_adds_camera_only_for_doors_with_cameras(hass: HomeAssistant) -> None:
    entry = _add_entry(hass)
    other_door = replace(DOOR, serial_number="door-2", name="Side garage", camera=None)
    client = MagicMock()
    client.async_read_opener_setting = AsyncMock(return_value=None)
    client.async_get_devices = AsyncMock(return_value=MyQDevices((DOOR, other_door)))
    client.async_get_camera_image = AsyncMock(return_value=IMAGE)

    with patch("custom_components.myq.MyQClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    registry = er.async_get(hass)
    camera_id = registry.async_get_entity_id("camera", DOMAIN, "door-1_camera")
    assert camera_id is not None
    assert registry.async_get_entity_id("camera", DOMAIN, "door-2_camera") is None
    camera_entry = registry.async_get(camera_id)
    assert camera_entry is not None
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, "door-1")})
    assert device is not None
    assert camera_entry.device_id == device.id
    state = hass.states.get(camera_id)
    assert state is not None
    assert state.state == "idle"
    assert state.attributes["friendly_name"] == "Main garage Camera"
    assert state.attributes["camera_serial_prefix"] == "TC"
    assert state.attributes["model_name"] == "Integrated camera"

    image = await async_get_image(hass, camera_id)

    assert image.content == IMAGE
    assert image.content_type == "image/jpeg"
    client.async_get_camera_image.assert_awaited_once_with(DOOR.camera)

    runtime = cast(MyQRuntimeData, entry.runtime_data)
    client.async_get_devices.return_value = MyQDevices(
        (
            replace(DOOR, camera=MyQCamera("TC-0005-10000001", False)),
            other_door,
        )
    )
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()

    state = hass.states.get(camera_id)
    assert state is not None
    assert state.state == STATE_UNAVAILABLE

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize(("camera_online", "opener_online"), [(False, True), (True, False)])
async def test_webrtc_is_restored_when_camera_becomes_available(
    hass: HomeAssistant,
    camera_online: bool,
    opener_online: bool,
) -> None:
    assert await async_setup_component(hass, "camera", {})
    provider = MagicMock(spec=CameraWebRTCProvider)
    provider.async_is_supported.return_value = True
    async_register_webrtc_provider(hass, provider)
    entry = _add_entry(hass)
    assert DOOR.camera is not None
    offline_door = replace(
        DOOR, online=opener_online, camera=replace(DOOR.camera, online=camera_online)
    )
    client = MagicMock()
    client.async_read_opener_setting = AsyncMock(return_value=None)
    client.async_get_devices = AsyncMock(return_value=MyQDevices((offline_door,)))

    with (
        patch("custom_components.myq.MyQClient", return_value=client),
        patch("custom_components.myq.camera_media.TendLiveStream") as stream_class,
    ):
        live = stream_class.return_value
        live.source_url = AsyncMock(return_value="http://127.0.0.1:1234/test.h264")
        live.close = AsyncMock()
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        try:
            camera_id = er.async_get(hass).async_get_entity_id("camera", DOMAIN, "door-1_camera")
            assert camera_id is not None
            camera = get_camera_from_entity_id(hass, camera_id)
            assert hass.states.is_state(camera_id, STATE_UNAVAILABLE)
            assert camera.camera_capabilities.frontend_stream_types == {StreamType.HLS}
            provider.async_is_supported.assert_not_called()

            runtime = cast(MyQRuntimeData, entry.runtime_data)

            def source_url(*, audio: bool) -> str:
                assert not audio
                runtime.coordinator.async_update_listeners()
                return "http://127.0.0.1:1234/test.h264"

            live.source_url.side_effect = source_url
            client.async_get_devices.return_value = MyQDevices((DOOR,))
            await runtime.coordinator.async_refresh()
            await hass.async_block_till_done()

            assert hass.states.is_state(camera_id, "idle")
            assert camera.camera_capabilities.frontend_stream_types == {
                StreamType.HLS,
                StreamType.WEB_RTC,
            }
            provider.async_is_supported.assert_called_once_with("http://127.0.0.1:1234/test.h264")

            await runtime.coordinator.async_refresh()
            await hass.async_block_till_done()
            provider.async_is_supported.assert_called_once()
        finally:
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()


def _entity(door: GarageDoor) -> tuple[MyQCameraEntity, MagicMock]:
    coordinator = MagicMock()
    coordinator.config_entry = None
    coordinator.data = {door.serial_number: door}
    coordinator.client.async_get_camera_image = AsyncMock(return_value=IMAGE)
    coordinator.client.async_get_camera_alias = AsyncMock()
    coordinator.client.async_access_token = AsyncMock()
    assert door.camera is not None
    return MyQCameraEntity(CameraMedia(coordinator, door.camera, door=door)), coordinator


async def test_camera_passes_lan_only_option_to_shared_stream() -> None:
    entity, coordinator = _entity(DOOR)
    coordinator.config_entry = MockConfigEntry(domain=DOMAIN, options={"camera_lan_only": True})
    with patch("custom_components.myq.camera_media.TendLiveStream") as factory:
        factory.return_value.source_url = AsyncMock(return_value="http://127.0.0.1:1234/video.h264")
        await entity.stream_source()
        factory.assert_called_once_with(
            ANY,
            ANY,
            config=TendConfig(partner_id=TEND_PARTNER_ID, ssl_context=client_context()),
            idle_seconds=None,
            on_snapshot=None,
            lan_only=True,
            fallback_target_supplier=ANY,
            on_diagnostic=None,
            prepare_on_disconnect=False,
        )


async def test_stream_credentials_and_alias_errors_expose_only_the_category() -> None:
    entity, coordinator = _entity(DOOR)
    coordinator.client.async_access_token.side_effect = MyQAuthenticationError("private")
    coordinator.client.async_get_camera_alias.side_effect = MyQApiError("private")
    with patch("custom_components.myq.camera_media.TendLiveStream") as factory:
        factory.return_value.source_url = AsyncMock(return_value="http://127.0.0.1/video")
        await entity.stream_source()
        token = factory.call_args.args[1]
        fallback = factory.call_args.kwargs["fallback_target_supplier"]
        with pytest.raises(TendSourceError, match=r"^MyQAuthenticationError$"):
            await token()
        with pytest.raises(TendSourceError, match=r"^MyQApiError$"):
            await fallback()


async def test_camera_alias_lookup_has_a_short_deadline() -> None:
    entity, coordinator = _entity(DOOR)
    cancelled = asyncio.Event()

    async def slow_alias(camera: MyQCamera) -> str:
        try:
            await asyncio.Event().wait()
            return "account:mac1"
        finally:
            cancelled.set()

    coordinator.client.async_get_camera_alias = AsyncMock(side_effect=slow_alias)
    with (
        patch("custom_components.myq.camera_media._CAMERA_ALIAS_TIMEOUT", 0.01),
        pytest.raises(TimeoutError),
    ):
        await asyncio.wait_for(entity._media._async_camera_target(), 1)
    assert cancelled.is_set()
    coordinator.client.async_get_camera_alias.assert_awaited_once_with(DOOR.camera)


def test_only_the_optional_tc_view_declares_two_way_audio() -> None:
    with patch(
        "custom_components.myq.camera.ha_camera.CameraEntityCapabilities", create=True
    ) as capabilities:
        _entity(replace(DOOR, camera=MyQCamera("GW-0005-10000001", True)))
        capabilities.assert_not_called()
        plain, _ = _entity(DOOR)
        capabilities.assert_not_called()
        MyQCameraEntity(plain._media, audio=True)
        capabilities.assert_called_once_with(two_way_audio=True)


async def test_audio_is_enabled_per_device_without_changing_the_original_camera(
    hass: HomeAssistant, socket_enabled: None
) -> None:
    del socket_enabled
    assert await async_setup_component(hass, "camera", {})
    provider = MagicMock(spec=CameraWebRTCProvider)
    provider.async_is_supported.return_value = True
    async_register_webrtc_provider(hass, provider)
    entry = _add_entry(hass)
    registry = er.async_get(hass)
    client = MagicMock()
    client.async_read_opener_setting = AsyncMock(return_value=None)
    client.async_get_camera_image = AsyncMock(return_value=IMAGE)
    standalone = MyQCamera("TC-0007-20000001", True, "vkp-camera", "Keypad")
    older = MyQCamera("GW-0005-10000002", True)
    assert DOOR.camera is not None
    client.async_get_devices = AsyncMock(
        return_value=MyQDevices((DOOR,), (DOOR.camera, standalone, older))
    )

    with patch("custom_components.myq.MyQClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        video_id = registry.async_get_entity_id("camera", DOMAIN, "door-1_camera")
        audio_id = registry.async_get_entity_id("camera", DOMAIN, "door-1_camera_with_audio")
        assert video_id and audio_id
        video_entry, audio_entry = registry.async_get(video_id), registry.async_get(audio_id)
        assert video_entry and audio_entry
        assert video_entry.device_id == audio_entry.device_id
        assert audio_entry.disabled_by == er.RegistryEntryDisabler.INTEGRATION
        assert hass.states.get(audio_id) is None
        assert hass.states.is_state(video_id, "idle")
        assert all(
            call.args[0].startswith("http://127.0.0.1:")
            for call in provider.async_is_supported.call_args_list
        )
        for camera in (DOOR.camera, older):
            assert (
                registry.async_get_entity_id(
                    "camera", DOMAIN, f"{camera.serial_number}_camera_with_audio"
                )
                is None
            )
        keypad_audio = registry.async_get_entity_id(
            "camera", DOMAIN, f"{standalone.serial_number}_camera_with_audio"
        )
        assert keypad_audio
        registry.async_update_entity(audio_id, disabled_by=None)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        try:
            assert registry.async_get_entity_id("camera", DOMAIN, "door-1_camera") == video_id
            assert hass.states.get(keypad_audio) is None
            sound = hass.states.get(audio_id)
            assert sound and sound.attributes["friendly_name"] == "Main garage Camera with audio"
            video = get_camera_from_entity_id(hass, video_id)
            audio = get_camera_from_entity_id(hass, audio_id)
            video_url, audio_url = await asyncio.gather(
                video.stream_source(), audio.stream_source()
            )
            assert video_url and video_url.startswith("http://127.0.0.1:")
            assert audio_url and audio_url.startswith("rtsp://127.0.0.1:")
            client.async_access_token.assert_not_called()
            client.async_prepare_keypad.assert_not_called()
            client.async_get_camera_alias.assert_not_called()
            await asyncio.gather(async_get_image(hass, video_id), async_get_image(hass, audio_id))
            client.async_get_camera_image.assert_awaited_once_with(DOOR.camera)
        finally:
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()


@pytest.mark.parametrize("late_model", [False, True])
async def test_keypad_views_share_one_wake_and_preview_until_the_last_entity_leaves(
    hass: HomeAssistant, socket_enabled: None, late_model: bool
) -> None:
    from aiohttp import ClientSession

    from custom_components.myq._vendor.tendcam import TendSession
    from custom_components.myq.keypad_preview import KeypadPreview
    from tests.rtsp import RtspViewers

    del socket_enabled
    entry = _add_entry(hass)
    keypad = MyQCamera("TC-0007-20000001", True, "vkp-camera", "Keypad")
    client = MagicMock()
    initial = replace(keypad, device_model=None) if late_model else keypad
    client.async_get_devices = AsyncMock(return_value=MyQDevices(cameras=(initial,)))
    client.async_access_token = AsyncMock(return_value="token")
    client.async_prepare_keypad = AsyncMock(return_value="account:camera")
    registry = er.async_get(hass)
    session = MagicMock(ended=False, close=AsyncMock())
    with (
        patch("custom_components.myq.MyQClient", return_value=client),
        patch.object(TendSession, "open", return_value=session) as opened,
        patch.object(KeypadPreview, "_decode", return_value=IMAGE) as decode,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        video_id = registry.async_get_entity_id("camera", DOMAIN, f"{keypad.serial_number}_camera")
        audio_id = registry.async_get_entity_id(
            "camera", DOMAIN, f"{keypad.serial_number}_camera_with_audio"
        )
        assert video_id and audio_id
        registry.async_update_entity(audio_id, disabled_by=None)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        try:
            video = get_camera_from_entity_id(hass, video_id)
            audio = get_camera_from_entity_id(hass, audio_id)
            video_url, audio_url = await asyncio.gather(
                video.stream_source(), audio.stream_source()
            )
            assert video_url and audio_url
            if late_model:
                client.async_get_devices.return_value = MyQDevices(cameras=(keypad,))
                runtime = cast(MyQRuntimeData, entry.runtime_data)
                await runtime.coordinator.async_refresh()
                await hass.async_block_till_done()
                for view in (video, audio):
                    assert view.extra_state_attributes is not None
                    assert "preview_updated" in view.extra_state_attributes
            client.async_prepare_keypad.assert_not_called()
            async with ClientSession() as http, RtspViewers() as rtsp:
                response, viewer = await asyncio.gather(
                    http.get(video_url), rtsp.play(audio_url, tracks=("video", "audio"))
                )
                assert response.status == viewer.status == 200
                opened.assert_awaited_once()
                client.async_prepare_keypad.assert_awaited_once_with(keypad)
                client.async_access_token.assert_awaited_once()
                on_frame = opened.call_args.args[2]
                keyframe = b"\0\0\1\x67s\0\0\1\x68p\0\0\1\x65i"
                on_frame(keyframe)
                assert (
                    await asyncio.wait_for(response.content.readexactly(len(keyframe)), 1)
                    == keyframe
                )
                assert await viewer.video(3) == [b"\x67s", b"\x68p", b"\x65i"]
                assert await video.async_camera_image() == await audio.async_camera_image() == IMAGE
                decode.assert_awaited_once_with(keyframe)
                assert video.extra_state_attributes == audio.extra_state_attributes
                client.async_get_camera_image.assert_not_called()
                await audio.async_remove()
                assert await audio.async_camera_image() is None
                session.audio.unsubscribe.assert_called_once()
                session.close.assert_not_awaited()
                delta = b"\0\0\1\x61p"
                on_frame(delta)
                assert await asyncio.wait_for(response.content.readexactly(len(delta)), 1) == delta
                assert await video.async_camera_image() == IMAGE
                response.close()
        finally:
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
        session.close.assert_awaited_once()
