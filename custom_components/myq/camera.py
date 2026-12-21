"""Snapshots and live video from attached and standalone MyQ cameras."""

import asyncio
import logging

from homeassistant.components import camera as ha_camera
from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.camera.prefs import DynamicStreamSettings
from homeassistant.components.stream import HLS_PROVIDER, Stream
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.translation import async_get_translations
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util.async_ import create_eager_task

from ._vendor.tendcam import TendStreamError
from .camera_media import SNAPSHOT_FRAME_INTERVAL, CameraMedia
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
    sources = [
        CameraMedia(coordinator, door.camera, door=door)
        for door in coordinator.data.values()
        if door.camera is not None
    ]
    sources.extend(CameraMedia(coordinator, camera) for camera in coordinator.cameras.values())
    entities: list[MyQCameraEntity] = []
    for source in sources:
        entities.append(MyQCameraEntity(source))
        if source.supports_stream:
            entities.append(MyQCameraEntity(source, audio=True))
    async_add_entities(entities)


class MyQCameraEntity(CoordinatorEntity[MyQDataUpdateCoordinator], Camera):
    """A video or audio-enabled view of a single MyQ camera."""

    _attr_has_entity_name = True
    _attr_frame_interval = SNAPSHOT_FRAME_INTERVAL

    def __init__(self, media: CameraMedia, *, audio: bool = False) -> None:
        super().__init__(media.coordinator)
        Camera.__init__(self)
        self._media = media
        self._audio = audio
        self._pending_starts: set[asyncio.Task[Stream | None]] = set()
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
            return None if self._media.is_detached(audio=self._audio) else stream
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
                playback_active=lambda: (
                    bool(stream.outputs())
                    or (stream.dynamic_stream_settings.preload_stream and not stream.available)
                ),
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
        """Bound HLS startup even when the worker never produces a first segment."""
        if self._media.is_detached(audio=self._audio):
            return
        stream = self.stream
        if stream is not None and not stream.dynamic_stream_settings.preload_stream:
            hls = stream.outputs().get(HLS_PROVIDER)
            if hls is not None and not hls.idle and hls.last_segment is None:
                hls.idle_timer.start()
        self.async_write_ha_state()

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
        for start in self._pending_starts:
            if not start.cancelling():
                start.cancel()
        try:
            await self._media.detach(audio=self._audio)
        finally:
            if self._pending_starts:
                await asyncio.gather(*self._pending_starts, return_exceptions=True)
            if self.stream is not None:
                self.stream.dynamic_stream_settings = DynamicStreamSettings()
                await self.stream.stop()
                self.stream = None
            await super().async_will_remove_from_hass()
