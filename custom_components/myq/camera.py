"""Snapshots and live video from attached and standalone MyQ cameras."""

import asyncio
import logging

from homeassistant.components import camera as ha_camera
from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.camera.prefs import (
    DynamicStreamSettings,
    get_dynamic_camera_stream_settings,
)
from homeassistant.components.stream import HLS_PROVIDER, Stream
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.translation import async_get_translations
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util.async_ import create_eager_task

from ._vendor.myqcloud import GarageDoor
from ._vendor.tendcam import TendStreamError
from .camera_media import SNAPSHOT_FRAME_INTERVAL, CameraMedia
from .camera_startup import StreamStartup
from .const import DOMAIN
from .coordinator import MyQDataUpdateCoordinator
from .entity import myq_device_info
from .runtime import MyQConfigEntry

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MyQConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Keep attached cameras on their doors and add standalone camera devices."""
    del hass
    coordinator = entry.runtime_data.coordinator
    entities: list[MyQCameraEntity] = []
    for door in coordinator.data.values():
        if door.camera is not None:
            entities.extend(_attached_views(entry, door, async_add_entities))
    for camera in coordinator.cameras.values():
        entities.extend(_camera_views(CameraMedia(coordinator, camera)))
    async_add_entities(entities)


def _attached_views(
    entry: MyQConfigEntry,
    door: GarageDoor,
    add_entities: AddConfigEntryEntitiesCallback,
    *,
    preload: tuple[bool, ...] = (),
) -> list[MyQCameraEntity]:
    """Retire both views together when the opener reports a different physical camera."""
    assert door.camera is not None
    coordinator = entry.runtime_data.coordinator
    camera_serial: str | None = door.camera.serial_number
    replacing = False
    views: list[MyQCameraEntity] = []
    pending_preload = (
        bool(preload[0]) if preload else False,
        bool(preload[1]) if len(preload) > 1 else False,
    )

    async def replace_camera() -> None:
        nonlocal camera_serial, pending_preload, replacing, views
        if views:
            current_preload = tuple(view.is_preloading for view in views)
            pending_preload = (
                current_preload[0],
                current_preload[1] if len(current_preload) > 1 else pending_preload[1],
            )
        try:
            await asyncio.gather(*(view.async_remove() for view in views if view.hass is not None))
            if entry.state is not ConfigEntryState.LOADED:
                return
            latest = coordinator.data.get(door.serial_number)
            if latest is None or latest.camera is None:
                camera_serial = None
                views = []
                return
            camera_serial = latest.camera.serial_number
            views = _camera_views(
                CameraMedia(coordinator, latest.camera, door=latest), preload=pending_preload
            )
            add_entities(views)
        finally:
            replacing = False

    @callback
    def check_attachment() -> None:
        nonlocal replacing
        current = coordinator.data.get(door.serial_number)
        current_serial = current.camera.serial_number if current and current.camera else None
        if replacing or current_serial == camera_serial:
            return
        replacing = True
        entry.async_create_task(coordinator.hass, replace_camera())

    views = _camera_views(
        CameraMedia(coordinator, door.camera, door=door),
        preload=preload,
    )
    entry.async_on_unload(coordinator.async_add_listener(check_attachment))
    return views


def _camera_views(
    media: CameraMedia,
    *,
    preload: tuple[bool, ...] = (),
) -> list[MyQCameraEntity]:
    views = [
        MyQCameraEntity(
            media,
            restore_preload=bool(preload[0]) if preload else False,
        )
    ]
    if media.supports_stream:
        views.append(
            MyQCameraEntity(
                media,
                audio=True,
                restore_preload=bool(preload[1]) if len(preload) > 1 else False,
            )
        )
    return views


class MyQCameraEntity(CoordinatorEntity[MyQDataUpdateCoordinator], Camera):
    """A video or audio-enabled view of a single MyQ camera."""

    _attr_has_entity_name = True
    _attr_frame_interval = SNAPSHOT_FRAME_INTERVAL

    def __init__(
        self,
        media: CameraMedia,
        *,
        audio: bool = False,
        restore_preload: bool = False,
    ) -> None:
        super().__init__(media.coordinator)
        Camera.__init__(self)
        self._media = media
        self._audio = audio
        self._restore_preload = restore_preload
        self._pending_starts: set[asyncio.Task[Stream | None]] = set()
        self._startup = StreamStartup()
        device = media.device
        self._attr_translation_key = "camera_with_audio" if audio else "camera"
        self._attr_unique_id = f"{device.serial_number}_{self._attr_translation_key}"
        self._attr_entity_registry_enabled_default = not audio
        self._attr_device_info = myq_device_info(
            device.serial_number, name=device.name, model=device.device_model
        )
        self._was_available: bool = self.available
        if media.supports_stream:
            self._attr_supported_features = CameraEntityFeature.STREAM
            self.stream_options = {"use_wallclock_as_timestamps": True}
            if audio and hasattr(ha_camera, "CameraEntityCapabilities"):
                self._attr_camera_entity_capabilities = ha_camera.CameraEntityCapabilities(
                    two_way_audio=True
                )

    async def async_added_to_hass(self) -> None:
        """Subscribe to updates for this view."""
        await super().async_added_to_hass()
        reattaching = self._media.is_detached(audio=self._audio)
        await self._media.attach(audio=self._audio, update=self.async_write_ha_state)
        if reattaching:
            await self.async_refresh_providers(write_state=False)
        if self._restore_preload:
            await self._preload_stream()

    async def _preload_stream(self) -> None:
        """Restart a preloaded stream after replacing the camera entity."""
        settings = await get_dynamic_camera_stream_settings(self.hass, self.entity_id)
        if not settings.preload_stream:
            self._restore_preload = False
            return
        stream = await self.async_create_stream()
        if stream is None:
            return
        if not stream.dynamic_stream_settings.preload_stream:
            self._restore_preload = False
            return
        self._restore_preload = False
        stream.add_provider(HLS_PROVIDER)
        await stream.start()

    @property
    def is_preloading(self) -> bool:
        """Return whether this view currently keeps a stream preloaded."""
        return self._restore_preload or (
            self.stream is not None and self.stream.dynamic_stream_settings.preload_stream
        )

    @property
    def model(self) -> str | None:
        """Read the model from the current camera discovery result."""
        camera = self._media.camera
        return camera.device_model if camera is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, str | None] | None:
        """Expose the non-identifying serial prefix used to select video support."""
        camera = self._media.camera
        if camera is None or camera.serial_prefix is None:
            return None
        attributes: dict[str, str | None] = {"camera_serial_prefix": camera.serial_prefix}
        if (preview := self._media.preview) is not None:
            at = preview.captured_at
            attributes["preview_updated"] = at.isoformat() if at is not None else None
        return attributes

    @property
    def available(self) -> bool:
        """Require both the camera and its owning opener to remain available."""
        return super().available and self._media.available

    @callback
    def _handle_coordinator_update(self) -> None:
        """Refresh stream providers when the camera becomes available."""
        self._media.refresh_camera()
        super()._handle_coordinator_update()
        available = self.available
        became_available = available and not self._was_available
        self._was_available = available
        if became_available and (entry := self.coordinator.config_entry) is not None:
            entry.async_create_task(self.hass, self.async_refresh_providers())
            if self._restore_preload:
                entry.async_create_task(self.hass, self._preload_stream())

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Capture one JPEG, sharing the result with concurrent callers."""
        del width, height
        image = await self._media.image(audio=self._audio)
        return None if self._media.is_detached(audio=self._audio) else image

    async def async_create_stream(self) -> Stream | None:
        """Let this view cancel its startup without cancelling the caller's preload loop."""
        if self._media.is_detached(audio=self._audio):
            return None
        start = asyncio.create_task(self._start_stream())
        self._pending_starts.add(start)
        try:
            stream = await start
            if stream is None or self._media.is_detached(audio=self._audio):
                return None
            # A running worker does not signal when the caller adds a new recorder.
            stream.hass.loop.call_soon(self._check_playback, stream)
            return stream
        except asyncio.CancelledError:
            caller = asyncio.current_task()
            if (
                caller is None
                or caller.cancelling()
                or not self._media.is_detached(audio=self._audio)
            ):
                raise
            return None
        finally:
            self._pending_starts.discard(start)

    async def _start_stream(self) -> Stream | None:
        try:
            stream = await super().async_create_stream()
            if stream is None or self._media.live is None:
                return stream
            stream.set_update_callback(self._handle_stream_update)
            can_play = await self._media.live.prepare_for_playback(
                audio=self._audio,
                preload_enabled=lambda: stream.dynamic_stream_settings.preload_stream,
                playback_active=lambda: self._check_playback(stream),
            )
        except (TendStreamError, OSError) as error:
            _LOGGER.debug("MyQ camera stream startup failed: %s", type(error).__name__)
            messages = await async_get_translations(
                self.hass, self.hass.config.language, "exceptions", {DOMAIN}
            )
            raise HomeAssistantError(
                messages[f"component.{DOMAIN}.exceptions.camera_stream_failed.message"],
                translation_domain=DOMAIN,
                translation_key="camera_stream_failed",
            ) from error
        return stream if can_play else None

    @callback
    def _handle_stream_update(self) -> None:
        """Check for newly registered outputs when the stream worker starts or retries."""
        if self._media.is_detached(audio=self._audio):
            return
        if self.stream is not None:
            self._check_playback(self.stream)
        self.async_write_ha_state()

    def _check_playback(self, stream: Stream) -> bool:
        if stream is not self.stream or self._media.is_detached(audio=self._audio):
            return False
        return self._startup.check(stream)

    async def stream_source(self) -> str | None:
        """Keep video on HTTP and use RTSP for the optional audio view."""
        if not self.available:
            return None
        return await self._media.source_url(audio=self._audio)

    async def async_will_remove_from_hass(self) -> None:
        """Stop this view without interrupting other viewers of the same camera."""
        cleanup = create_eager_task(self._remove_view())
        cancellation = None
        while not cleanup.done():
            try:
                await asyncio.wait((cleanup,))
            except asyncio.CancelledError as error:
                cancellation = error
        cleanup.result()
        if cancellation is not None:
            raise cancellation

    async def _remove_view(self) -> None:
        self._startup.cancel()
        for start in self._pending_starts:
            if not start.cancelling():
                start.cancel()
        try:
            await self._media.detach(audio=self._audio)
        finally:
            if self._pending_starts:
                await asyncio.gather(*self._pending_starts, return_exceptions=True)
            if self.stream is not None:
                stream = self.stream
                stream.set_update_callback(lambda: None)
                stream.dynamic_stream_settings = DynamicStreamSettings()
                for output in stream.outputs().values():
                    output.cleanup()
                await stream.stop()
                self.stream = None
            await super().async_will_remove_from_hass()
