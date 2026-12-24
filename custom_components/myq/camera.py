"""Snapshots and live video from attached and standalone MyQ cameras."""

import asyncio
import logging
from collections.abc import Callable

from homeassistant.components import camera as ha_camera
from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.camera.const import CAMERA_STREAM_SOURCE_TIMEOUT
from homeassistant.components.camera.prefs import (
    DynamicStreamSettings,
    get_dynamic_camera_stream_settings,
)
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.components.stream import HLS_PROVIDER, Stream, create_stream
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.translation import async_get_translations
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.setup import async_setup_component
from homeassistant.util.async_ import create_eager_task
from myqcloud import GarageDoor
from tendcam import TendStreamError

from .camera_hls import HlsAudioSource
from .camera_media import SNAPSHOT_FRAME_INTERVAL, CameraMedia
from .camera_startup import StreamStartup
from .const import DOMAIN
from .coordinator import MyQDataUpdateCoordinator
from .entity import myq_device_info
from .runtime import MyQConfigEntry

_LOGGER = logging.getLogger(__name__)
_VIDEO = "camera"
_AUDIO = "camera_with_audio"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MyQConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Keep attached cameras on their doors and add standalone camera devices."""
    coordinator = entry.runtime_data.coordinator
    registry = er.async_get(hass)
    entities: list[MyQCameraEntity] = []
    for door in coordinator.data.values():
        if door.camera is not None or registry.async_get_entity_id(
            _VIDEO, DOMAIN, f"{door.serial_number}_{_VIDEO}"
        ):
            attachment = _AttachedCameraViews(entry, door, registry, async_add_entities)
            entities.extend(attachment.views)
    for camera in coordinator.cameras.values():
        entities.extend(_camera_views(CameraMedia(coordinator, camera)))
    async_add_entities(entities)


class _AttachedCameraViews:
    """Replace both views together and keep discovery tied to enabled registry entries."""

    def __init__(
        self,
        entry: MyQConfigEntry,
        door: GarageDoor,
        registry: er.EntityRegistry,
        add_entities: AddConfigEntryEntitiesCallback,
    ) -> None:
        self._entry = entry
        self._opener_serial = door.serial_number
        self._coordinator = entry.runtime_data.coordinator
        self._registry = registry
        self._add_entities = add_entities
        self._replacement: asyncio.Task[None] | None = None
        self._stop_polling: Callable[[], None] | None = None
        self._camera_serial = door.camera.serial_number if door.camera is not None else None
        self.views = self._views_for(door)
        entry.async_on_unload(self._coordinator.async_add_inventory_listener(self._check_camera))
        entry.async_on_unload(self._unsubscribe_polling)
        entry.async_on_unload(
            self._coordinator.hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_updated
            )
        )
        self._sync_polling()

    def _views_for(
        self, door: GarageDoor | None, *, restore_preload: bool = False
    ) -> list[MyQCameraEntity]:
        if door is None or door.camera is None:
            return []
        return _camera_views(
            CameraMedia(self._coordinator, door.camera, door=door), restore_preload=restore_preload
        )

    @callback
    def _check_camera(self) -> None:
        if self._entry.state is not ConfigEntryState.LOADED:
            return
        if self._replacement is not None and not self._replacement.done():
            return
        door = self._coordinator.data.get(self._opener_serial)
        serial = door.camera.serial_number if door and door.camera else None
        if serial != self._camera_serial:
            self._replacement = self._entry.async_create_task(
                self._coordinator.hass, self._replace_camera(), "Replace MyQ camera"
            )

    async def _replace_camera(self) -> None:
        await asyncio.gather(*(view.async_remove() for view in self.views if view.hass is not None))
        if self._entry.state is not ConfigEntryState.LOADED:
            return
        door = self._coordinator.data.get(self._opener_serial)
        self._camera_serial = door.camera.serial_number if door and door.camera else None
        self.views = self._views_for(door, restore_preload=True)
        if self.views:
            self._add_entities(self.views)

    @callback
    def _registry_updated(self, event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        if event.data["entity_id"].startswith(f"{_VIDEO}."):
            self._sync_polling()

    @callback
    def _sync_polling(self) -> None:
        for kind in (_VIDEO, _AUDIO):
            entity_id = self._registry.async_get_entity_id(
                _VIDEO, DOMAIN, f"{self._opener_serial}_{kind}"
            )
            if (
                entity_id is not None
                and (registered := self._registry.async_get(entity_id)) is not None
                and registered.config_entry_id == self._entry.entry_id
                and not registered.disabled
            ):
                if self._stop_polling is None:
                    self._stop_polling = self._coordinator.async_add_listener(lambda: None)
                return
        self._unsubscribe_polling()

    @callback
    def _unsubscribe_polling(self) -> None:
        if self._stop_polling is not None:
            self._stop_polling()
            self._stop_polling = None


def _camera_views(media: CameraMedia, *, restore_preload: bool = False) -> list[MyQCameraEntity]:
    views = [MyQCameraEntity(media, restore_preload=restore_preload)]
    if media.supports_stream:
        views.append(MyQCameraEntity(media, audio=True, restore_preload=restore_preload))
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
        self._restore_preload = restore_preload and media.supports_stream
        self._pending_starts: set[asyncio.Task[Stream | None]] = set()
        self._startup = StreamStartup()
        self._hls_audio: HlsAudioSource | None = None
        self._hls_lock = asyncio.Lock()
        device = media.device
        self._attr_translation_key = _AUDIO if audio else _VIDEO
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
            stream = await self._playback_stream()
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

    async def _playback_stream(self) -> Stream | None:
        if not self._audio:
            return await super().async_create_stream()
        async with self._hls_lock:
            if self.stream is not None:
                return self.stream
            async with asyncio.timeout(CAMERA_STREAM_SOURCE_TIMEOUT):
                source = await self.stream_source()
            if source is None:
                return None
            settings = await get_dynamic_camera_stream_settings(self.hass, self.entity_id)
            if not await async_setup_component(self.hass, "ffmpeg", {}):
                if settings.preload_stream:
                    _LOGGER.warning(
                        "Skipping preload for %s because FFmpeg is unavailable", self.entity_id
                    )
                    return None
                raise TendStreamError("FFmpeg is unavailable")
            audio = HlsAudioSource(get_ffmpeg_manager(self.hass).binary, source)
            try:
                self.stream = create_stream(
                    self.hass,
                    await audio.start(),
                    options={},
                    dynamic_stream_settings=settings,
                    stream_label=self.entity_id,
                )
                self._hls_audio = audio
                return self.stream
            finally:
                if self.stream is None:
                    await audio.close()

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
            if self._hls_audio is not None:
                await self._hls_audio.close()
                self._hls_audio = None
            if self.stream is not None:
                stream = self.stream
                stream.set_update_callback(lambda: None)
                stream.dynamic_stream_settings = DynamicStreamSettings()
                for output in stream.outputs().values():
                    output.cleanup()
                await stream.stop()
                self.stream = None
            await super().async_will_remove_from_hass()
