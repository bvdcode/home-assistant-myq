"""Power cache, stale data and explicit refresh without background camera calls."""

import asyncio
import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myq._vendor.myqcloud import KeypadPower, MyQCamera
from custom_components.myq.coordinator import MyQDataUpdateCoordinator
from custom_components.myq.keypad_sensor import KEYPAD_SENSORS, MyQKeypadSensor
from custom_components.myq.keypad_state import KeypadState

KEYPAD = MyQCamera("VK-0001-12345678", True, "vkp-camera")


async def test_all_sensor_reads_and_explicit_updates_use_only_local_state() -> None:
    state = KeypadState(power=KeypadPower(time.time(), 65, "LPDS"))
    coordinator = MagicMock(last_update_success=True)
    coordinator.keypads = (KEYPAD,)
    coordinator.keypad_diagnostics.state.return_value = state
    coordinator.async_request_refresh = AsyncMock()
    coordinator.client.async_get_keypad_power = AsyncMock()
    coordinator.client.async_access_token = AsyncMock()
    for key in KEYPAD_SENSORS:
        sensor = MyQKeypadSensor(coordinator, KEYPAD, key)
        assert sensor.available
        _ = sensor.native_value
        await sensor.async_update()
    coordinator.async_request_refresh.assert_not_awaited()
    coordinator.client.async_get_keypad_power.assert_not_awaited()
    coordinator.client.async_access_token.assert_not_awaited()
    state.power = KeypadPower(time.time() - 43201, 65, "LPDS")
    assert not MyQKeypadSensor(coordinator, KEYPAD, "battery").available
    assert MyQKeypadSensor(coordinator, KEYPAD, "power_sample_time").available


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("battery", 65),
        ("power_state", "lpds"),
        ("power_sample_time", datetime.fromtimestamp(123, UTC)),
        ("transport", "p2p"),
        ("session_state", "streaming"),
        ("session_errors", 2),
        ("startup_time", 1.5),
        ("active_consumers", 2),
        ("credential_renewals", 3),
    ],
)
async def test_sensor_values_are_read_from_the_shared_state(key: str, expected: object) -> None:
    state = KeypadState(
        power=KeypadPower(123, 65, "LPDS"),
        phase="streaming",
        transport="p2p",
        session_errors=2,
        first_frame_seconds=1.5,
        active_consumers=2,
        credential_renewals=3,
    )
    coordinator = MagicMock(last_update_success=True)
    coordinator.keypads = (KEYPAD,)
    coordinator.keypad_diagnostics.state.return_value = state

    assert MyQKeypadSensor(coordinator, KEYPAD, key).native_value == expected


async def test_explicit_power_requests_coalesce_and_persist_cache(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain="myq", data={})
    entry.add_to_hass(hass)
    client = MagicMock(keypads=(KEYPAD,))
    client.async_get_keypad_power = AsyncMock(return_value=KeypadPower(time.time(), 71, "LPDS"))
    coordinator = MyQDataUpdateCoordinator(hass, entry, client)
    coordinator.cameras = {KEYPAD.serial_number: KEYPAD}
    coordinator.keypad_diagnostics._store = MagicMock(
        async_load=AsyncMock(return_value={KEYPAD.serial_number: {"untouched": 1}}),
        async_save=AsyncMock(),
    )
    await coordinator.keypad_diagnostics.async_load()
    await asyncio.gather(
        *(
            coordinator.keypad_diagnostics.async_refresh_power(KEYPAD.serial_number)
            for _ in range(3)
        )
    )
    client.async_get_keypad_power.assert_awaited_once_with(KEYPAD)
    saved = coordinator.keypad_diagnostics._store.async_save.await_args.args[0]
    assert saved[KEYPAD.serial_number]["untouched"] == 1
    client.async_get_keypad_power.reset_mock()
    restored = MyQDataUpdateCoordinator(hass, entry, client)
    restored.cameras = {KEYPAD.serial_number: KEYPAD}
    restored.keypad_diagnostics._store = MagicMock(async_load=AsyncMock(return_value=saved))
    await restored.keypad_diagnostics.async_load()
    assert (
        restored.keypad_diagnostics.state(KEYPAD.serial_number).power
        == coordinator.keypad_diagnostics.state(KEYPAD.serial_number).power
    )
    client.async_get_keypad_power.assert_not_awaited()
    await restored.async_shutdown()
    await coordinator.async_shutdown()


async def test_shutdown_cancels_active_refresh_and_rejects_queued_refresh(
    hass: HomeAssistant,
) -> None:
    from custom_components.myq._vendor.myqcloud.exceptions import MyQApiError

    entry = MockConfigEntry(domain="myq", data={})
    entry.add_to_hass(hass)
    entered = asyncio.Event()

    async def slow_read(camera: MyQCamera) -> KeypadPower:
        entered.set()
        await asyncio.Event().wait()
        raise AssertionError

    client = MagicMock()
    client.async_get_keypad_power = AsyncMock(side_effect=slow_read)
    coordinator = MyQDataUpdateCoordinator(hass, entry, client)
    coordinator.cameras = {KEYPAD.serial_number: KEYPAD}
    coordinator.keypad_diagnostics._store = MagicMock(async_save=AsyncMock())
    first = asyncio.create_task(
        coordinator.keypad_diagnostics.async_refresh_power(KEYPAD.serial_number)
    )
    await entered.wait()
    queued = asyncio.create_task(
        coordinator.keypad_diagnostics.async_refresh_power(KEYPAD.serial_number)
    )
    await coordinator.async_shutdown()
    with pytest.raises(asyncio.CancelledError):
        await first
    with pytest.raises(MyQApiError, match="shut down"):
        await queued
    assert not coordinator.keypad_diagnostics._power_expiry
    coordinator.keypad_diagnostics._store.async_save.assert_not_awaited()
    client.async_get_keypad_power.assert_awaited_once()
