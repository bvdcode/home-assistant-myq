"""Power changes for lights reported by Tend video devices."""

import logging
from typing import cast

from .exceptions import MyQApiError, MyQUnsupportedDeviceError

_LOGGER = logging.getLogger(__name__)


def _reported_values(entries: object, key: str) -> list[str | None] | None:
    if not isinstance(entries, list):
        return None
    values: list[str | None] = []
    for entry in entries:
        value = entry.get(key) if isinstance(entry, dict) else None
        values.append(value if isinstance(value, str) else None)
    return values


def _worklight_setting(device: dict[str, object]) -> tuple[list[dict[str, object]], int, str]:
    capabilities = device.get("capabilities")
    light_types = capabilities.get("lightList") if isinstance(capabilities, dict) else None
    settings = device.get("settings")
    lights = settings.get("lightList") if isinstance(settings, dict) else None
    if _LOGGER.isEnabledFor(logging.DEBUG):
        _LOGGER.debug(
            "Camera light types=%r, switch states=%r (in camera order)",
            _reported_values(light_types, "type"),
            _reported_values(lights, "switchState"),
        )
    if not isinstance(light_types, list):
        raise MyQUnsupportedDeviceError("Camera does not report a work light")
    worklights = [
        index
        for index, light in enumerate(light_types)
        if isinstance(light, dict) and light.get("type") == "worklight"
    ]
    if not worklights:
        raise MyQUnsupportedDeviceError("Camera does not report a work light")

    if (
        len(worklights) != 1
        or not isinstance(lights, list)
        or len(lights) != len(light_types)
        or any(not isinstance(light, dict) for light in lights)
    ):
        raise MyQApiError("Camera reported inconsistent work light settings")

    index = worklights[0]
    settings_list = cast(list[dict[str, object]], lights)
    state = settings_list[index].get("switchState")
    if not isinstance(state, str) or state.lower() not in {"on", "off", "program"}:
        raise MyQApiError("Camera reported an invalid work light switch state")
    return settings_list, index, state


def worklight_is_on(device: dict[str, object]) -> bool:
    """Return whether the work light switch is set to on."""
    _, _, state = _worklight_setting(device)
    return state.lower() == "on"


def worklight_power_update(device: dict[str, object], *, on: bool) -> dict[str, object] | None:
    """Change the work light's switch state using the advertised light order."""
    lights, index, state = _worklight_setting(device)
    target = "on" if on else "off"
    if state.lower() == target:
        return None
    switch_state = target.upper() if state.isupper() else target
    updates = lights.copy()
    updates[index] = {**updates[index], "switchState": switch_state}
    return {"lightList": updates}
