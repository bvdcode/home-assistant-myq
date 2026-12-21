"""Keypad diagnostics read only local cache; entity updates never wake or poll it."""

from collections.abc import Callable
from datetime import UTC, datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTime
from homeassistant.helpers.typing import StateType

from ._vendor.myqcloud import MyQCamera
from .coordinator import MyQDataUpdateCoordinator
from .keypad_entity import MyQKeypadEntity
from .keypad_state import KeypadState

KEYPAD_SENSORS = (
    "battery",
    "power_state",
    "transport",
    "power_sample_time",
    "session_state",
    "session_errors",
    "startup_time",
    "active_consumers",
    "credential_renewals",
)


ENUM_OPTIONS = {
    "power_state": ["fp", "lpds"],
    "session_state": ["idle", "connecting", "streaming", "error"],
    "transport": ["idle", "lan", "p2p", "cloud_relay"],
}

type KeypadValueReader = Callable[[KeypadState], StateType | datetime | None]

KEYPAD_VALUE_READERS: dict[str, KeypadValueReader] = {
    "battery": lambda state: state.power.battery_percent if state.power else None,
    "power_state": lambda state: (
        state.power.sleep_mode.lower()
        if state.power is not None and state.power.sleep_mode is not None
        else None
    ),
    "power_sample_time": lambda state: (
        datetime.fromtimestamp(state.power.sampled_at, UTC) if state.power else None
    ),
    "transport": lambda state: None if state.transport == "unknown" else state.transport,
    "session_state": lambda state: state.phase,
    "session_errors": lambda state: state.session_errors,
    "startup_time": lambda state: state.first_frame_seconds,
    "active_consumers": lambda state: state.active_consumers,
    "credential_renewals": lambda state: state.credential_renewals,
}


class MyQKeypadSensor(MyQKeypadEntity, SensorEntity):
    """Expose cached power readings and local session diagnostics."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: MyQDataUpdateCoordinator, keypad: MyQCamera, key: str) -> None:
        super().__init__(coordinator, keypad, key)
        self.key = key
        self._attr_entity_registry_enabled_default = key not in {
            "session_errors",
            "startup_time",
            "active_consumers",
            "credential_renewals",
        }
        if key == "battery":
            self._attr_device_class = SensorDeviceClass.BATTERY
            self._attr_native_unit_of_measurement = PERCENTAGE
            self._attr_state_class = SensorStateClass.MEASUREMENT
        elif key == "power_sample_time":
            self._attr_device_class = SensorDeviceClass.TIMESTAMP
        elif key in ENUM_OPTIONS:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = ENUM_OPTIONS[key]
        elif key == "startup_time":
            self._attr_device_class = SensorDeviceClass.DURATION
            self._attr_native_unit_of_measurement = UnitOfTime.SECONDS

    @property
    def available(self) -> bool:
        """Require a fresh sample for battery and reported power readings."""
        if self.key in {"battery", "power_state"}:
            power = self.keypad_state.power
            return super().available and power is not None and power.fresh
        return super().available

    @property
    def native_value(self) -> StateType | datetime:
        """Read the selected measurement from the shared keypad cache."""
        reader = KEYPAD_VALUE_READERS.get(self.key)
        if reader is None:
            return None
        return reader(self.keypad_state)

    @property
    def extra_state_attributes(self) -> dict[str, str | float | None] | None:
        """Describe the last transport path or recorded session failure."""
        if self.key == "transport":
            return {"last_transport": self.keypad_state.last_transport}
        if self.key == "session_errors":
            state = self.keypad_state
            return {"last_failure": state.last_failure, "failure_at": state.failure_at}
        return None
