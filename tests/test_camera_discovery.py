"""Attached cameras with partial model data or a new physical identity."""

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientSession
from homeassistant.components.camera.helper import get_camera_from_entity_id
from homeassistant.components.camera.prefs import (
    DynamicStreamSettings,
    get_dynamic_camera_stream_settings,
)
from homeassistant.components.stream import HLS_PROVIDER
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myq._vendor.myqcloud import MyQCamera, MyQDevices
from custom_components.myq.camera import MyQCameraEntity
from custom_components.myq.const import DOMAIN
from custom_components.myq.keypad_preview import KeypadPreview
from custom_components.myq.runtime import MyQRuntimeData

from .rtsp import RtspViewers
from .tend import IDR, PPS, SPS
from .test_camera import DOOR, IMAGE, _add_entry


@pytest.fixture
def client(socket_enabled: None) -> Iterator[MagicMock]:
    del socket_enabled
    with patch("custom_components.myq.MyQClient") as factory:
        mock = factory.return_value
        mock.async_read_opener_setting = AsyncMock(return_value=None)
        mock.async_access_token = AsyncMock(return_value="token")
        mock.async_prepare_keypad = AsyncMock(return_value="account:camera")
        yield mock


@pytest.mark.parametrize("hass_storage", [{}])
@pytest.mark.parametrize("replacement", [False, True])
async def test_attached_keypad_owns_preview_until_entry_removal(
    hass: HomeAssistant,
    tmp_path: Path,
    replacement: bool,
    client: MagicMock,
    open_session: AsyncMock,
) -> None:
    hass.config.config_dir = str(tmp_path)
    entry = _add_entry(hass)
    keypad = MyQCamera("TC-0007-20000001", True, "vkp-camera")
    initial = DOOR.camera if replacement else MyQCamera(keypad.serial_number)
    assert initial is not None
    client.async_get_devices = AsyncMock(return_value=MyQDevices((replace(DOOR, camera=initial),)))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("camera", DOMAIN, "door-1_camera")
    assert entity_id is not None
    previous = get_camera_from_entity_id(hass, entity_id)
    old_url = await previous.stream_source()
    assert old_url
    runtime = cast(MyQRuntimeData, entry.runtime_data)
    client.async_get_devices.return_value = MyQDevices((replace(DOOR, camera=keypad),))
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    camera = get_camera_from_entity_id(hass, entity_id)
    url = await camera.stream_source()
    assert url
    assert client.async_get_devices.await_count == 2
    partial = replace(keypad, device_model=None)
    client.async_get_devices.return_value = MyQDevices((replace(DOOR, camera=partial),))
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert camera.model == keypad.device_model
    assert await camera.async_camera_image() is None
    client.async_get_camera_image.assert_not_called()
    async with ClientSession() as http, asyncio.timeout(3):
        with patch.object(KeypadPreview, "_decode", return_value=IMAGE):
            async with http.get(url) as response:
                assert response.status == 200
                open_session.call_args.args[2](SPS + PPS + IDR)
                assert await camera.async_camera_image() == IMAGE
    client.async_prepare_keypad.assert_awaited_once_with(keypad)
    assert runtime.coordinator.keypad_diagnostics.snapshot_time(keypad.serial_number) is not None
    if replacement:
        assert url != old_url
        assert runtime.coordinator.keypad_diagnostics.snapshot_time(initial.serial_number) is None
    else:
        assert url == old_url
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    preview = tmp_path / ".storage" / f"myq.{keypad.serial_number}.preview"
    assert preview.is_file()
    if replacement:
        other = MockConfigEntry(
            domain=DOMAIN,
            unique_id="shared@example.com",
            data={"preview_serials": [keypad.serial_number]},
        )
        other.add_to_hass(hass)
        await hass.config_entries.async_remove(other.entry_id)
        assert preview.is_file()
    await hass.config_entries.async_remove(entry.entry_id)
    assert not preview.exists()


async def test_replacing_active_attached_camera_retires_both_sources(
    hass: HomeAssistant, open_session: AsyncMock, client: MagicMock
) -> None:
    entry = _add_entry(hass)
    registry = er.async_get(hass)
    client.async_get_devices = AsyncMock(return_value=MyQDevices((DOOR,)))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    video_id = registry.async_get_entity_id("camera", DOMAIN, "door-1_camera")
    audio_id = registry.async_get_entity_id("camera", DOMAIN, "door-1_camera_with_audio")
    assert video_id and audio_id
    registry.async_update_entity(audio_id, disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    runtime = cast(MyQRuntimeData, entry.runtime_data)
    video = get_camera_from_entity_id(hass, video_id)
    audio = get_camera_from_entity_id(hass, audio_id)
    old_video, old_audio = await video.stream_source(), await audio.stream_source()
    assert old_video and old_audio
    keypad = MyQCamera("TC-0007-20000002", True, "vkp-camera")
    try:
        async with asyncio.timeout(5), RtspViewers() as rtsp:
            assert (await rtsp.play(old_audio)).status == 200
            old_session = open_session.return_value
            client.async_get_devices.return_value = MyQDevices((replace(DOOR, camera=keypad),))
            await runtime.coordinator.async_refresh()
            runtime.coordinator.async_update_listeners()
            await hass.async_block_till_done()
            old_session.close.assert_awaited_once()
            assert await video.stream_source() is None
            assert await audio.stream_source() is None
            new_video = get_camera_from_entity_id(hass, video_id)
            new_audio = get_camera_from_entity_id(hass, audio_id)
            assert new_video.model == new_audio.model == keypad.device_model
            new_video_url = await new_video.stream_source()
            assert new_video_url and new_video_url != old_video
            new_url = await new_audio.stream_source()
            assert new_url and new_url != old_audio
            open_session.return_value = MagicMock(
                ended=False, media_path="unknown", close=AsyncMock()
            )
            assert (await rtsp.play(new_url)).status == 200
            client.async_prepare_keypad.assert_awaited_once_with(keypad)
            assert open_session.await_count == 2
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_replacing_preloaded_attached_camera_restarts_preload(
    hass: HomeAssistant, client: MagicMock
) -> None:
    entry = _add_entry(hass)
    registry = er.async_get(hass)
    client.async_get_devices = AsyncMock(return_value=MyQDevices((DOOR,)))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    camera_id = registry.async_get_entity_id("camera", DOMAIN, "door-1_camera")
    assert camera_id is not None
    camera = get_camera_from_entity_id(hass, camera_id)
    settings = await get_dynamic_camera_stream_settings(hass, camera_id)
    settings.preload_stream = True
    camera.stream = MagicMock(
        dynamic_stream_settings=DynamicStreamSettings(preload_stream=True),
        outputs=MagicMock(return_value={}),
        stop=AsyncMock(),
    )
    replacement_stream = MagicMock(
        hass=hass,
        dynamic_stream_settings=DynamicStreamSettings(preload_stream=True),
        add_provider=MagicMock(),
        start=AsyncMock(),
        stop=AsyncMock(),
    )

    async def start_stream(entity: MyQCameraEntity) -> MagicMock:
        entity.stream = replacement_stream
        return replacement_stream

    keypad = MyQCamera("TC-0007-20000002", True, "vkp-camera")
    client.async_get_devices.return_value = MyQDevices((replace(DOOR, camera=keypad),))
    with patch.object(MyQCameraEntity, "_start_stream", start_stream):
        await cast(MyQRuntimeData, entry.runtime_data).coordinator.async_refresh()
        await hass.async_block_till_done()

    replacement_stream.add_provider.assert_called_once_with(HLS_PROVIDER)
    replacement_stream.start.assert_awaited_once()
    assert replacement_stream.dynamic_stream_settings.preload_stream is True
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_preload_survives_missing_attached_camera(
    hass: HomeAssistant, client: MagicMock
) -> None:
    entry = _add_entry(hass)
    registry = er.async_get(hass)
    client.async_get_devices = AsyncMock(return_value=MyQDevices((DOOR,)))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    camera_id = registry.async_get_entity_id("camera", DOMAIN, "door-1_camera")
    assert camera_id is not None
    camera = get_camera_from_entity_id(hass, camera_id)
    settings = await get_dynamic_camera_stream_settings(hass, camera_id)
    settings.preload_stream = True
    camera.stream = MagicMock(
        dynamic_stream_settings=DynamicStreamSettings(preload_stream=True),
        outputs=MagicMock(return_value={}),
        stop=AsyncMock(),
    )
    replacement_streams = [
        MagicMock(
            hass=hass,
            dynamic_stream_settings=DynamicStreamSettings(preload_stream=True),
            add_provider=MagicMock(),
            start=AsyncMock(),
            stop=AsyncMock(),
        ),
        MagicMock(
            hass=hass,
            dynamic_stream_settings=DynamicStreamSettings(preload_stream=True),
            add_provider=MagicMock(),
            start=AsyncMock(),
            stop=AsyncMock(),
        ),
    ]
    created_streams: list[MagicMock] = []

    async def start_stream(entity: MyQCameraEntity) -> MagicMock | None:
        if not entity.available:
            return None
        stream = replacement_streams.pop(0)
        created_streams.append(stream)
        entity.stream = stream
        return stream

    first_keypad = MyQCamera("TC-0007-20000002", False, "vkp-camera")
    client.async_get_devices.return_value = MyQDevices((replace(DOOR, camera=first_keypad),))
    with patch.object(MyQCameraEntity, "_start_stream", start_stream):
        runtime = cast(MyQRuntimeData, entry.runtime_data)
        await runtime.coordinator.async_refresh()
        await hass.async_block_till_done()
        client.async_get_devices.return_value = MyQDevices((replace(DOOR, camera=None),))
        await runtime.coordinator.async_refresh()
        await hass.async_block_till_done()
        second_keypad = MyQCamera("TC-0007-20000003", True, "vkp-camera")
        client.async_get_devices.return_value = MyQDevices((replace(DOOR, camera=second_keypad),))
        await runtime.coordinator.async_refresh()
        await hass.async_block_till_done()

    assert len(created_streams) == 1
    for stream in created_streams:
        stream.add_provider.assert_called_once_with(HLS_PROVIDER)
        stream.start.assert_awaited_once()
    assert len(replacement_streams) == 1
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_audio_preload_survives_snapshot_camera_replacement(
    hass: HomeAssistant, client: MagicMock
) -> None:
    entry = _add_entry(hass)
    registry = er.async_get(hass)
    client.async_get_devices = AsyncMock(return_value=MyQDevices((DOOR,)))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    audio_id = registry.async_get_entity_id("camera", DOMAIN, "door-1_camera_with_audio")
    assert audio_id is not None
    registry.async_update_entity(audio_id, disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    video_id = registry.async_get_entity_id("camera", DOMAIN, "door-1_camera")
    assert video_id is not None
    for entity_id in (video_id, audio_id):
        settings = await get_dynamic_camera_stream_settings(hass, entity_id)
        settings.preload_stream = True
    video = get_camera_from_entity_id(hass, video_id)
    audio = get_camera_from_entity_id(hass, audio_id)
    for entity in (video, audio):
        entity.stream = MagicMock(
            dynamic_stream_settings=DynamicStreamSettings(preload_stream=True),
            outputs=MagicMock(return_value={}),
            stop=AsyncMock(),
        )
    replacement_streams = [
        MagicMock(
            hass=hass,
            dynamic_stream_settings=DynamicStreamSettings(preload_stream=True),
            add_provider=MagicMock(),
            start=AsyncMock(),
            stop=AsyncMock(),
        )
        for _ in range(2)
    ]
    created_streams: list[MagicMock] = []

    async def start_stream(entity: MyQCameraEntity) -> MagicMock | None:
        if not entity._media.supports_stream or not entity.available:
            return None
        stream = replacement_streams.pop(0)
        created_streams.append(stream)
        entity.stream = stream
        return stream

    snapshot = MyQCamera("GW-0007-20000002", True, "snapshot-camera")
    client.async_get_devices.return_value = MyQDevices((replace(DOOR, camera=snapshot),))
    with patch.object(MyQCameraEntity, "_start_stream", start_stream):
        runtime = cast(MyQRuntimeData, entry.runtime_data)
        await runtime.coordinator.async_refresh()
        await hass.async_block_till_done()
        restored = MyQCamera("TC-0007-20000003", True, "vkp-camera")
        client.async_get_devices.return_value = MyQDevices((replace(DOOR, camera=restored),))
        await runtime.coordinator.async_refresh()
        await hass.async_block_till_done()

    assert len(created_streams) == 2
    for stream in created_streams:
        stream.add_provider.assert_called_once_with(HLS_PROVIDER)
        stream.start.assert_awaited_once()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_removing_attached_camera_closes_live_sources(
    hass: HomeAssistant, open_session: AsyncMock, client: MagicMock
) -> None:
    entry = _add_entry(hass)
    registry = er.async_get(hass)
    client.async_get_devices = AsyncMock(return_value=MyQDevices((DOOR,)))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    video_id = registry.async_get_entity_id("camera", DOMAIN, "door-1_camera")
    audio_id = registry.async_get_entity_id("camera", DOMAIN, "door-1_camera_with_audio")
    assert video_id and audio_id
    registry.async_update_entity(audio_id, disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    runtime = cast(MyQRuntimeData, entry.runtime_data)
    video = get_camera_from_entity_id(hass, video_id)
    audio = get_camera_from_entity_id(hass, audio_id)
    old_audio = await audio.stream_source()
    assert old_audio
    try:
        async with asyncio.timeout(5), RtspViewers() as rtsp:
            assert (await rtsp.play(old_audio)).status == 200
            old_session = open_session.return_value
            client.async_get_devices.return_value = MyQDevices((replace(DOOR, camera=None),))
            await runtime.coordinator.async_refresh()
            await hass.async_block_till_done()
            old_session.close.assert_awaited_once()
            assert await video.stream_source() is None
            assert await audio.stream_source() is None
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_replacement_preload_retries_when_camera_comes_online(
    hass: HomeAssistant, client: MagicMock
) -> None:
    entry = _add_entry(hass)
    registry = er.async_get(hass)
    client.async_get_devices = AsyncMock(return_value=MyQDevices((DOOR,)))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    camera_id = registry.async_get_entity_id("camera", DOMAIN, "door-1_camera")
    assert camera_id is not None
    camera = get_camera_from_entity_id(hass, camera_id)
    settings = await get_dynamic_camera_stream_settings(hass, camera_id)
    settings.preload_stream = True
    camera.stream = MagicMock(
        dynamic_stream_settings=DynamicStreamSettings(preload_stream=True),
        outputs=MagicMock(return_value={}),
        stop=AsyncMock(),
    )
    replacement_stream = MagicMock(
        hass=hass,
        dynamic_stream_settings=DynamicStreamSettings(preload_stream=True),
        add_provider=MagicMock(),
        start=AsyncMock(),
        stop=AsyncMock(),
    )

    async def start_stream(entity: MyQCameraEntity) -> MagicMock | None:
        if not entity.available:
            return None
        entity.stream = replacement_stream
        return replacement_stream

    offline = MyQCamera("TC-0007-20000002", False, "vkp-camera")
    client.async_get_devices.return_value = MyQDevices((replace(DOOR, camera=offline),))
    with patch.object(MyQCameraEntity, "_start_stream", start_stream):
        await cast(MyQRuntimeData, entry.runtime_data).coordinator.async_refresh()
        await hass.async_block_till_done()
        assert replacement_stream.start.await_count == 0

        client.async_get_devices.return_value = MyQDevices(
            (replace(DOOR, camera=replace(offline, online=True)),)
        )
        await cast(MyQRuntimeData, entry.runtime_data).coordinator.async_refresh()
        await hass.async_block_till_done()

    replacement_stream.add_provider.assert_called_once_with(HLS_PROVIDER)
    replacement_stream.start.assert_awaited_once()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_replacement_preload_honors_disabled_preference(
    hass: HomeAssistant, client: MagicMock
) -> None:
    entry = _add_entry(hass)
    registry = er.async_get(hass)
    client.async_get_devices = AsyncMock(return_value=MyQDevices((DOOR,)))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    camera_id = registry.async_get_entity_id("camera", DOMAIN, "door-1_camera")
    assert camera_id is not None
    camera = get_camera_from_entity_id(hass, camera_id)
    settings = await get_dynamic_camera_stream_settings(hass, camera_id)
    settings.preload_stream = False
    camera.stream = MagicMock(
        dynamic_stream_settings=DynamicStreamSettings(preload_stream=True),
        outputs=MagicMock(return_value={}),
        stop=AsyncMock(),
    )
    replacement_stream = MagicMock(
        hass=hass,
        dynamic_stream_settings=DynamicStreamSettings(),
        add_provider=MagicMock(),
        start=AsyncMock(),
        stop=AsyncMock(),
    )

    start_stream = AsyncMock(return_value=replacement_stream)

    keypad = MyQCamera("TC-0007-20000002", True, "vkp-camera")
    client.async_get_devices.return_value = MyQDevices((replace(DOOR, camera=keypad),))
    with patch.object(MyQCameraEntity, "_start_stream", start_stream):
        await cast(MyQRuntimeData, entry.runtime_data).coordinator.async_refresh()
        await hass.async_block_till_done()

    start_stream.assert_not_awaited()
    replacement_stream.add_provider.assert_not_called()
    replacement_stream.start.assert_not_awaited()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_attached_camera_discovery_survives_disabled_views(
    hass: HomeAssistant, client: MagicMock
) -> None:
    entry = _add_entry(hass)
    registry = er.async_get(hass)
    client.async_get_devices = AsyncMock(return_value=MyQDevices((DOOR,)))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    video_id = registry.async_get_entity_id("camera", DOMAIN, "door-1_camera")
    audio_id = registry.async_get_entity_id("camera", DOMAIN, "door-1_camera_with_audio")
    assert video_id and audio_id
    registry.async_update_entity(video_id, disabled_by=er.RegistryEntryDisabler.USER)
    registry.async_update_entity(audio_id, disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    runtime = cast(MyQRuntimeData, entry.runtime_data)

    snapshot_camera = MyQCamera("GW-0007-20000002", True, "Snapshot camera")
    client.async_get_devices.return_value = MyQDevices((replace(DOOR, camera=snapshot_camera),))
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()

    restored_camera = MyQCamera("TC-0007-20000003", True, "Video Keypad")
    client.async_get_devices.return_value = MyQDevices((replace(DOOR, camera=restored_camera),))
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()

    audio = get_camera_from_entity_id(hass, audio_id)
    assert audio.available
    assert audio.model == restored_camera.device_model
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize("reload_in_gap", [False, True])
async def test_attached_camera_listener_survives_temporary_disappearance(
    hass: HomeAssistant, client: MagicMock, reload_in_gap: bool
) -> None:
    entry = _add_entry(hass)
    registry = er.async_get(hass)
    client.async_get_devices = AsyncMock(return_value=MyQDevices((DOOR,)))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    video_id = registry.async_get_entity_id("camera", DOMAIN, "door-1_camera")
    assert video_id is not None
    for entity in registry.entities.get_entries_for_config_entry_id(entry.entry_id):
        if entity.entity_id != video_id:
            registry.async_update_entity(
                entity.entity_id, disabled_by=er.RegistryEntryDisabler.USER
            )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    runtime = cast(MyQRuntimeData, entry.runtime_data)

    client.async_get_devices.return_value = MyQDevices((replace(DOOR, camera=None),))
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    if reload_in_gap:
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        runtime = cast(MyQRuntimeData, entry.runtime_data)
    assert runtime.coordinator._listeners
    renamed_id = "camera.renamed_camera"
    registry.async_update_entity(video_id, new_entity_id=renamed_id)
    await hass.async_block_till_done()
    registry.async_update_entity(renamed_id, disabled_by=er.RegistryEntryDisabler.USER)
    await hass.async_block_till_done()
    assert not runtime.coordinator._listeners
    registry.async_update_entity(renamed_id, disabled_by=None)
    await hass.async_block_till_done()
    assert runtime.coordinator._listeners

    restored_camera = MyQCamera("TC-0007-20000003", True, "Video Keypad")
    client.async_get_devices.return_value = MyQDevices((replace(DOOR, camera=restored_camera),))
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()

    assert get_camera_from_entity_id(hass, renamed_id).available
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_audio_view_keeps_discovery_when_snapshot_camera_replaces_video(
    hass: HomeAssistant, client: MagicMock
) -> None:
    entry = _add_entry(hass)
    registry = er.async_get(hass)
    client.async_get_devices = AsyncMock(return_value=MyQDevices((DOOR,)))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    video_id = registry.async_get_entity_id("camera", DOMAIN, "door-1_camera")
    audio_id = registry.async_get_entity_id("camera", DOMAIN, "door-1_camera_with_audio")
    assert video_id and audio_id
    for entity in registry.entities.get_entries_for_config_entry_id(entry.entry_id):
        if entity.entity_id != audio_id:
            registry.async_update_entity(
                entity.entity_id, disabled_by=er.RegistryEntryDisabler.USER
            )
    registry.async_update_entity(audio_id, disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    runtime = cast(MyQRuntimeData, entry.runtime_data)

    snapshot_camera = MyQCamera("GW-0007-20000002", True, "Snapshot camera")
    client.async_get_devices.return_value = MyQDevices((replace(DOOR, camera=snapshot_camera),))
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert runtime.coordinator._listeners

    restored_camera = MyQCamera("TC-0007-20000003", True, "Video Keypad")
    client.async_get_devices.return_value = MyQDevices((replace(DOOR, camera=restored_camera),))
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()

    assert get_camera_from_entity_id(hass, audio_id).available
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_replacement_uses_inventory_received_during_teardown(
    hass: HomeAssistant, client: MagicMock
) -> None:
    entry = _add_entry(hass)
    client.async_get_devices = AsyncMock(return_value=MyQDevices((DOOR,)))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    camera_id = er.async_get(hass).async_get_entity_id("camera", DOMAIN, "door-1_camera")
    assert camera_id is not None
    previous = get_camera_from_entity_id(hass, camera_id)
    coordinator = cast(MyQRuntimeData, entry.runtime_data).coordinator
    removing, resume = asyncio.Event(), asyncio.Event()
    latest = MyQCamera("TC-0007-20000003", True, "Latest camera")
    remove = previous.async_will_remove_from_hass

    async def wait_then_remove() -> None:
        removing.set()
        await resume.wait()
        await remove()

    with patch.object(previous, "async_will_remove_from_hass", wait_then_remove):
        try:
            client.async_get_devices.return_value = MyQDevices((replace(DOOR, camera=None),))
            await coordinator.async_refresh()
            await asyncio.wait_for(removing.wait(), 2)
            client.async_get_devices.return_value = MyQDevices((replace(DOOR, camera=latest),))
            await coordinator.async_refresh()
        finally:
            resume.set()
            await hass.async_block_till_done()

    camera = get_camera_from_entity_id(hass, camera_id)
    assert camera.available and camera.model == latest.device_model
    assert client.async_get_devices.await_count == 3
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
