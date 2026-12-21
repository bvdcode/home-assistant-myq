"""Share camera discovery, snapshots and a live session across camera entities."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import TypedDict

from aiohttp import ClientError
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.ssl import client_context

from ._vendor.myqcloud import GarageDoor, MyQApiError, MyQCamera, MyQError, MyQRateLimitError
from ._vendor.myqcloud.const import TEND_PARTNER_ID
from ._vendor.tendcam import TendCameraTarget, TendConfig, TendLiveStream, TendSourceError
from .const import CONF_CAMERA_LAN_ONLY, DOMAIN
from .coordinator import MyQDataUpdateCoordinator
from .keypad_preview import KeypadPreview

SNAPSHOT_FRAME_INTERVAL = 30.0
_KEYPAD_IDLE_SECONDS = 20
_CAMERA_ALIAS_TIMEOUT = 5


def _stream_supplier[T](supply: Callable[[], Awaitable[T]]) -> Callable[[], Awaitable[T]]:
    """Preserve cloud retry delays without exposing response bodies to the video stream."""

    async def fetch() -> T:
        try:
            return await supply()
        except (ClientError, MyQError, TimeoutError) as error:
            delay = error.retry_after if isinstance(error, MyQRateLimitError) else None
            raise TendSourceError(error, retry_after=delay) from None

    return fetch


class _CameraSettings(TypedDict):
    idle_seconds: int | None
    on_snapshot: Callable[[bytes], None] | None
    on_diagnostic: Callable[[str, str | int | float | None], None] | None
    prepare_on_disconnect: bool


class CameraMedia:
    """One physical camera, independent of the enabled Home Assistant entities."""

    def __init__(
        self,
        coordinator: MyQDataUpdateCoordinator,
        camera: MyQCamera,
        *,
        door: GarageDoor | None = None,
    ) -> None:
        self.coordinator = coordinator
        self.device = door if door is not None else camera
        self.supports_stream = camera.serial_prefix == "TC"
        self._camera_serial = camera.serial_number
        self._opener_serial = door.serial_number if door is not None else None
        self._keypad = camera.is_video_keypad
        self._preview: KeypadPreview | None = None
        self._preview_loaded = False
        self._listeners: dict[bool, Callable[[], None]] = {}
        self._detached: set[bool] = set()
        self._lifecycle = asyncio.Lock()
        self._capture_lock = asyncio.Lock()
        self._image: bytes | None = None
        self._captured_at = 0.0
        self.live: TendLiveStream | None = None

    @property
    def camera(self) -> MyQCamera | None:
        """Return the current camera metadata from discovery."""
        if self._opener_serial is None:
            return self.coordinator.cameras.get(self._camera_serial)
        door = self.coordinator.data.get(self._opener_serial)
        if door is None or door.camera is None or door.camera.serial_number != self._camera_serial:
            return None
        return door.camera

    def refresh_camera(self) -> MyQCamera | None:
        """Apply newly discovered camera capabilities to both playback endpoints."""
        camera = self.camera
        if camera is not None and self._keypad != camera.is_video_keypad:
            self._keypad = camera.is_video_keypad
            if self.live is not None:
                self.live.update_camera_settings(**self._camera_settings())
        return camera

    @property
    def available(self) -> bool:
        """Check the current camera and opener status."""
        camera = self.camera
        if camera is None or camera.online is False:
            return False
        if self._opener_serial is not None:
            door = self.coordinator.data.get(self._opener_serial)
            return door is not None and door.online is not False
        return True

    @property
    def preview(self) -> KeypadPreview | None:
        """Return the shared passive preview for a battery keypad."""
        if not self._keypad:
            return None
        if self._preview is None:
            self._preview = KeypadPreview(
                self.coordinator.hass, self._camera_serial, self._preview_updated
            )
        return self._preview

    def is_detached(self, *, audio: bool) -> bool:
        """Return whether a view has been removed since its last attachment."""
        return audio in self._detached

    async def attach(self, *, audio: bool, update: Callable[[], None]) -> None:
        """Restore the keypad preview once for all enabled views."""
        async with self._lifecycle:
            self._detached.discard(audio)
            self.refresh_camera()
            await self._restore_preview()
            self._listeners[audio] = update

    async def _restore_preview(self) -> None:
        if not self._preview_loaded and (preview := self.preview) is not None:
            if preview.captured_at is None:
                await preview.load()
                self._preview_updated()
            self._preview_loaded = True

    def _preview_updated(self) -> None:
        if self._keypad and self._preview is not None:
            self.coordinator.keypad_diagnostics.async_set_snapshot_time(
                self._camera_serial, self._preview.captured_at
            )
            for update in self._listeners.values():
                update()

    async def detach(self, *, audio: bool) -> None:
        """Close only the departing source until the last entity leaves."""
        self._detached.add(audio)
        async with self._lifecycle:
            self._listeners.pop(audio, None)
            if self._listeners:
                if self.live is not None:
                    await self.live.close_source(audio=audio)
                return
            try:
                if self.live is not None:
                    live, self.live = self.live, None
                    await live.close()
            finally:
                if self._preview is not None:
                    try:
                        await self._preview.close()
                    finally:
                        self._preview = None
                        self._preview_loaded = False

    async def image(self, *, audio: bool) -> bytes | None:
        """Capture at most one JPEG per interval across both views."""
        async with self._capture_lock:
            if self.is_detached(audio=audio):
                return None
            camera = self.refresh_camera()
            if camera is None:
                return None
            if (preview := self.preview) is not None:
                return await self._preview_image(preview, audio=audio)
            if (
                self._image is not None
                and time.monotonic() - self._captured_at < SNAPSHOT_FRAME_INTERVAL
            ):
                return self._image
            try:
                image = await self.coordinator.client.async_get_camera_image(camera)
            except (ClientError, MyQError, TimeoutError) as error:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="camera_image_failed"
                ) from error
            if self.camera is None:
                return None
            self._image = image
            self._captured_at = time.monotonic()
            return self._image

    async def _preview_image(self, preview: KeypadPreview, *, audio: bool) -> bytes | None:
        if self._listeners and not self._preview_loaded:
            async with self._lifecycle:
                if self.is_detached(audio=audio):
                    return None
                await self._restore_preview()
        return await preview.image()

    async def source_url(self, *, audio: bool) -> str | None:
        """Bind the local endpoint for the selected camera entity."""
        async with self._lifecycle:
            if self.is_detached(audio=audio):
                return None
            camera = self.refresh_camera()
            if camera is None or camera.serial_prefix != "TC":
                return None
            if self.live is None:
                self.live = self._create_stream()
            return await self.live.source_url(audio=audio)

    def _create_stream(self) -> TendLiveStream:
        entry = self.coordinator.config_entry
        return TendLiveStream(
            _stream_supplier(self._async_stream_target),
            _stream_supplier(self.coordinator.client.async_access_token),
            config=TendConfig(partner_id=TEND_PARTNER_ID, ssl_context=client_context()),
            fallback_target_supplier=(
                _stream_supplier(self._async_camera_target)
                if self._opener_serial is not None
                else None
            ),
            lan_only=bool(entry and entry.options.get(CONF_CAMERA_LAN_ONLY, False)),
            **self._camera_settings(),
        )

    def _camera_settings(self) -> _CameraSettings:
        preview = self.preview
        return _CameraSettings(
            idle_seconds=_KEYPAD_IDLE_SECONDS if self._keypad else None,
            on_snapshot=preview.received if preview else None,
            on_diagnostic=self._runtime_diagnostic if self._keypad else None,
            prepare_on_disconnect=self._keypad,
        )

    def _runtime_diagnostic(self, event: str, value: str | int | float | None) -> None:
        self.coordinator.keypad_diagnostics.async_stream_event(self._camera_serial, event, value)

    async def _async_stream_target(self) -> TendCameraTarget:
        camera = self.refresh_camera()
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
