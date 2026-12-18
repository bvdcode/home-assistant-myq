"""Video Keypad doorbell events delivered by myQ push notifications."""

from collections import deque
from time import time

from homeassistant.components.event import DoorbellEventType, EventDeviceClass, EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from ._vendor.myqcloud import GarageDoor, MyQCamera
from ._vendor.myqcloud.push_receiver import CallPushEvent
from .coordinator import MyQDataUpdateCoordinator
from .entity import myq_device_info
from .runtime import MyQConfigEntry

_CALL_WINDOW_SECONDS = 40
_RECENT_ID_LIMIT = 16


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MyQConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add one doorbell per Video Keypad alongside its camera."""
    coordinator = entry.runtime_data.coordinator
    async_add_entities(
        MyQKeypadDoorbell(coordinator, serial, keypad.host)
        for serial, keypad in coordinator.keypad_devices.items()
    )


class MyQKeypadDoorbell(CoordinatorEntity[MyQDataUpdateCoordinator], EventEntity):
    """Report a visitor pressing the call button on a Video Keypad."""

    _attr_has_entity_name = True
    _attr_device_class = EventDeviceClass.DOORBELL

    def __init__(
        self,
        coordinator: MyQDataUpdateCoordinator,
        serial: str,
        device: MyQCamera | GarageDoor,
    ) -> None:
        super().__init__(coordinator)
        self._serial = serial
        self._attr_event_types = [DoorbellEventType.RING]
        self._attr_unique_id = f"{serial}_keypad_doorbell"
        self._attr_device_info = myq_device_info(
            device.serial_number, name=device.name, model=device.device_model
        )
        self._last_sent = 0.0
        self._call_ids: deque[str] = deque(maxlen=_RECENT_ID_LIMIT)
        self._event_ids: deque[str] = deque(maxlen=_RECENT_ID_LIMIT)

    async def async_added_to_hass(self) -> None:
        """Subscribe for the lifetime of this entity."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self.coordinator.call_signal(self._serial), self._handle_call
            )
        )

    @property
    def available(self) -> bool:
        """Keep push delivery independent of temporary polling errors."""
        return self._serial in self.coordinator.keypad_devices

    async def async_update(self) -> None:
        """Doorbell presses are push-only."""

    def _is_repeat(self, event: CallPushEvent) -> bool:
        if not event.call_id and not event.event_id:
            return event.sent_at <= self._last_sent
        repeated = False
        for value, seen in ((event.call_id, self._call_ids), (event.event_id, self._event_ids)):
            if not value:
                continue
            if value in seen:
                repeated = True
            else:
                seen.append(value)
        return repeated

    @callback
    def _handle_call(self, event: CallPushEvent) -> None:
        if abs(time() - event.sent_at) > _CALL_WINDOW_SECONDS or self._is_repeat(event):
            return
        self._last_sent = max(self._last_sent, event.sent_at)
        self._trigger_event(DoorbellEventType.RING)
        self.async_write_ha_state()
