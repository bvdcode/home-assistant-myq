"""Snapshots and live video from attached and standalone MyQ cameras."""

import asyncio
import time
from collections.abc import Awaitable, Callable

from aiohttp import ClientError
from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.camera.prefs import DynamicStreamSettings
from homeassistant.components.stream import Stream
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util.ssl import client_context

from ._vendor.myqcloud import GarageDoor, MyQApiError, MyQCamera, MyQError, MyQRateLimitError
from ._vendor.myqcloud.const import TEND_PARTNER_ID
from ._vendor.tendcam import TendCameraTarget, TendConfig, TendLiveStream, TendSourceError
from .const import CONF_CAMERA_LAN_ONLY, DOMAIN
from .coordinator import MyQDataUpdateCoordinator
from .entity import myq_device_info
from .keypad_preview import KeypadPreview
from .runtime import MyQConfigEntry

SNAPSHOT_FRAME_INTERVAL = 30.0
_KEYPAD_IDLE_SECONDS = 20
_CAMERA_ALIAS_TIMEOUT = 5


def _stream_supplier[T](supply: Callable[[], Awaitable[T]]) -> Callable[[], Awaitable[T]]:
    """Pass cloud retry delays to the stream without exposing response bodies."""

    async def fetch() -> T:
        try:
            return await supply()
        except MyQError as error:
            delay = error.retry_after if isinstance(error, MyQRateLimitError) else None
            raise TendSourceError(error, retry_after=delay) from None

    return fetch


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
            entities.append(MyQCameraEntity(coordinator, door.camera, door=door))
    entities.extend(MyQCameraEntity(coordinator, camera) for camera in coordinator.cameras.values())
    async_add_entities(entities)


class MyQCameraEntity(CoordinatorEntity[MyQDataUpdateCoordinator], Camera):
    """One camera identified independently of its optional garage-door device."""

    _attr_has_entity_name = True
    _attr_frame_interval = SNAPSHOT_FRAME_INTERVAL
    _attr_translation_key = "camera"

    def __init__(
        self,
        coordinator: MyQDataUpdateCoordinator,
        camera: MyQCamera,
        *,
        door: GarageDoor | None = None,
    ) -> None:
        super().__init__(coordinator)
        Camera.__init__(self)
        self._camera_serial = camera.serial_number
        self._opener_serial: str | None = None
        if door is not None:
            self._opener_serial = door.serial_number
            self._attr_unique_id = f"{door.serial_number}_camera"
            self._attr_device_info = myq_device_info(
                door.serial_number, name=door.name, model=door.device_model
            )
        else:
            self._attr_unique_id = f"{camera.serial_number}_camera"
            self._attr_device_info = myq_device_info(
                camera.serial_number, name=camera.name, model=camera.device_model
            )
        self._preview = (
            KeypadPreview(coordinator.hass, camera.serial_number, self._preview_updated)
            if camera.is_video_keypad
            else None
        )
        self._capture_lock = asyncio.Lock()
        self._image: bytes | None = None
        self._captured_at = 0.0
        self._live_stream: TendLiveStream | None = None
        self._was_available: bool = self.available
        if camera.serial_prefix == "TC":
            self._attr_supported_features = CameraEntityFeature.STREAM
            self.stream_options = {"use_wallclock_as_timestamps": True}

    async def async_added_to_hass(self) -> None:
        """Restore a passive preview before publishing its capture time."""
        await super().async_added_to_hass()
        if self._preview is not None:
            await self._preview.load()
            self.coordinator.keypad_diagnostics.async_set_snapshot_time(
                self._camera_serial, self._preview.captured_at
            )

    def _received_snapshot(self, frame: bytes) -> None:
        if self._preview is not None:
            self._preview.received(frame)

    def _preview_updated(self) -> None:
        if self._preview is not None:
            self.coordinator.keypad_diagnostics.async_set_snapshot_time(
                self._camera_serial, self._preview.captured_at
            )
            if self.hass and self.entity_id:
                self.async_write_ha_state()

    @property
    def camera(self) -> MyQCamera | None:
        """Return the current camera metadata from discovery."""
        if self._opener_serial is None:
            return self.coordinator.cameras.get(self._camera_serial)
        door = self.coordinator.data.get(self._opener_serial)
        return door.camera if door is not None else None

    @property
    def model(self) -> str | None:
        """Read the model from the current camera discovery result."""
        return self.camera.device_model if self.camera is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, str | None] | None:
        """Expose the non-identifying serial prefix used to select video support."""
        camera = self.camera
        if camera is None or camera.serial_prefix is None:
            return None
        attributes: dict[str, str | None] = {"camera_serial_prefix": camera.serial_prefix}
        if self._preview is not None:
            at = self._preview.captured_at
            attributes["preview_updated"] = at.isoformat() if at is not None else None
        return attributes

    @property
    def available(self) -> bool:
        """Require both the camera and its owning opener to remain available."""
        camera = self.camera
        if not super().available or camera is None or camera.online is False:
            return False
        if self._opener_serial is not None:
            door = self.coordinator.data.get(self._opener_serial)
            return door is not None and door.online is not False
        return True

    @callback
    def _handle_coordinator_update(self) -> None:
        """Refresh stream providers when the camera becomes available."""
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
        camera = self.camera
        if camera is None:
            return None
        if self._preview is not None:
            return await self._preview.image()
        async with self._capture_lock:
            if (
                self._image is not None
                and time.monotonic() - self._captured_at < SNAPSHOT_FRAME_INTERVAL
            ):
                return self._image
            try:
                self._image = await self.coordinator.client.async_get_camera_image(camera)
            except (ClientError, MyQError, TimeoutError) as error:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="camera_image_failed"
                ) from error
            self._captured_at = time.monotonic()
            return self._image

    async def async_create_stream(self) -> Stream | None:
        """Prepare battery camera playback before starting its stream reader."""
        stream = await super().async_create_stream()
        camera = self.camera
        if stream and camera and camera.is_video_keypad and self._live_stream:
            await self._live_stream.prepare_for_playback()
        return stream

    async def stream_source(self) -> str | None:
        """Provide a local H.264 source for TC cameras."""
        camera = self.camera
        if not self.available or camera is None or camera.serial_prefix != "TC":
            return None
        if self._live_stream is None:
            self._live_stream = TendLiveStream(
                _stream_supplier(self._async_stream_target),
                _stream_supplier(self.coordinator.client.async_access_token),
                config=TendConfig(partner_id=TEND_PARTNER_ID, ssl_context=client_context()),
                idle_seconds=_KEYPAD_IDLE_SECONDS if self._preview is not None else None,
                on_snapshot=self._received_snapshot if self._preview is not None else None,
                fallback_target_supplier=(
                    _stream_supplier(self._async_camera_target)
                    if self._opener_serial is not None
                    else None
                ),
                lan_only=bool(
                    self.coordinator.config_entry.options.get(CONF_CAMERA_LAN_ONLY, False)
                )
                if self.coordinator.config_entry
                else False,
                on_diagnostic=self._runtime_diagnostic if camera.is_video_keypad else None,
                prepare_on_disconnect=camera.is_video_keypad,
            )
        return await self._live_stream.source_url()

    def _runtime_diagnostic(self, event: str, value: str | int | float | None) -> None:
        self.coordinator.keypad_diagnostics.async_stream_event(self._camera_serial, event, value)

    async def _async_stream_target(self) -> TendCameraTarget:
        camera = self.camera
        if camera is None:
            raise MyQApiError("Camera is no longer available")
        alias = None
        if camera.is_video_keypad:
            alias = await self.coordinator.client.async_prepare_keypad(camera)
        if self._opener_serial is not None:
            return TendCameraTarget(opener_serial=self._opener_serial)
        if alias is not None:
            return TendCameraTarget(destination=alias)
        return await self._async_camera_target()

    async def _async_camera_target(self) -> TendCameraTarget:
        """Resolve the current camera's exact destination within a bounded wait."""
        camera = self.camera
        if camera is None:
            raise MyQApiError("Camera is no longer available")
        async with asyncio.timeout(_CAMERA_ALIAS_TIMEOUT):
            destination = await self.coordinator.client.async_get_camera_alias(camera)
        return TendCameraTarget(destination=destination)

    async def async_will_remove_from_hass(self) -> None:
        """Close the source before waiting for the stream reader to stop."""
        try:
            if self._live_stream is not None:
                await self._live_stream.close()
        finally:
            try:
                if self._preview is not None:
                    await self._preview.close()
            finally:
                self._live_stream = None
                if self.stream is not None:
                    self.stream.dynamic_stream_settings = DynamicStreamSettings()
                    await self.stream.stop()
                    self.stream = None
                await super().async_will_remove_from_hass()
