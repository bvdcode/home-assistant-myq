from collections.abc import Awaitable, Callable
from typing import Literal

from aiohttp import ClientError
from homeassistant.components.cover import (
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoredExtraData, RestoreEntity
from myqcloud import GarageDoor, MyQApiError, MyQError

from .const import DOMAIN
from .coordinator import MyQDataUpdateCoordinator
from .door_history import restored_event
from .entity import MyQEntity
from .runtime import MyQConfigEntry

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MyQConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Register a garage cover for each discovered door."""
    del hass
    coordinator = entry.runtime_data.coordinator
    async_add_entities(MyQGarageDoor(coordinator, door) for door in coordinator.data.values())


class MyQGarageDoor(MyQEntity, CoverEntity, RestoreEntity):
    """Expose door movement with provisional state after an accepted command."""

    _attr_device_class = CoverDeviceClass.GARAGE
    _attr_supported_features = CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE
    _attr_translation_key = "garage_door"

    def __init__(self, coordinator: MyQDataUpdateCoordinator, door: GarageDoor) -> None:
        super().__init__(coordinator, door)
        if door.is_gate:
            self._attr_device_class = CoverDeviceClass.GATE
            self._attr_translation_key = "gate"

    async def async_added_to_hass(self) -> None:
        """Restore history without changing the live door position."""
        await super().async_added_to_hass()
        stored = await self.async_get_last_extra_data()
        if stored is None or (door := self.door) is None:
            return
        if event := restored_event(door, stored.as_dict()):
            self.coordinator.door_history.async_restore(self._serial_number, event)

    @property
    def extra_restore_state_data(self) -> ExtraStoredData | None:
        """Keep the last reported action tied to the same door and account."""
        if (door := self.door) is None or not (attributes := self.extra_state_attributes):
            return None
        return RestoredExtraData(
            {"account_id": door.account_id, "serial_number": self._serial_number, **attributes}
        )

    @property
    def available(self) -> bool:
        """Expose a position confirmed by polling or push."""
        return self.coordinator.door_position_available(self._serial_number)

    @property
    def is_closed(self) -> bool | None:
        """Treat pending movement as open until discovery confirms the position."""
        if self.coordinator.command_motion(self._serial_number) is not None:
            return False
        door = self.door
        if door is None:
            return None
        return door.is_closed

    @property
    def is_opening(self) -> bool:
        """Combine provisional opening commands with the reported door state."""
        motion = self.coordinator.command_motion(self._serial_number)
        if motion is not None:
            return motion == "opening"
        door = self.door
        return door is not None and door.is_opening

    @property
    def is_closing(self) -> bool:
        """Combine provisional closing commands with the reported door state."""
        motion = self.coordinator.command_motion(self._serial_number)
        if motion is not None:
            return motion == "closing"
        door = self.door
        return door is not None and door.is_closing

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        """Expose the latest attributed history event for this door."""
        event = self.coordinator.door_history.latest_event(self._serial_number)
        if event is None:
            return {}
        attributes: dict[str, str] = {"last_action_at": event.event_timestamp.isoformat()}
        if event.actor_name is not None:
            attributes["last_actor"] = event.actor_name
        if event.action is not None:
            attributes["last_action"] = event.action
        if event.actor_source is not None:
            attributes["last_action_source"] = event.actor_source
        return attributes

    async def async_open_cover(self, **kwargs: object) -> None:
        """Request opening and begin bounded follow-up polling."""
        del kwargs
        await self._async_command(self.coordinator.client.async_open_door, "open")

    async def async_close_cover(self, **kwargs: object) -> None:
        """Request closing and begin bounded follow-up polling."""
        del kwargs
        await self._async_command(self.coordinator.client.async_close_door, "closed")

    async def _async_command(
        self,
        command: Callable[[GarageDoor], Awaitable[None]],
        target_state: Literal["open", "closed"],
    ) -> None:
        try:
            door = self._required_door()
            await command(door)
        except (ClientError, MyQError, TimeoutError) as error:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
            ) from error
        self.coordinator.async_schedule_command_updates(door.serial_number, target_state)

    def _required_door(self) -> GarageDoor:
        door = self.door
        if door is None:
            raise MyQApiError("The garage door is unavailable")
        return door
