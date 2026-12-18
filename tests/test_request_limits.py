"""Coordinator polling backs off on errors and honors the server retry delay."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientConnectionError
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myq._vendor.myqcloud import MyQDevices, MyQRateLimitError
from custom_components.myq.coordinator import MyQDataUpdateCoordinator


async def test_poll_failures_back_off_and_success_resets_the_delay(hass: HomeAssistant) -> None:
    client = MagicMock()
    client.async_get_devices = AsyncMock(side_effect=ClientConnectionError)
    coordinator = MyQDataUpdateCoordinator(hass, MockConfigEntry(), client)
    try:
        for expected in (240, 480, 900, 900):
            with pytest.raises(UpdateFailed) as failure:
                await coordinator._async_update_data()
            assert failure.value.retry_after == expected

        client.async_get_devices.side_effect = None
        client.async_get_devices.return_value = MyQDevices()
        assert await coordinator._async_update_data() == {}

        client.async_get_devices.side_effect = ClientConnectionError
        with pytest.raises(UpdateFailed) as recovered:
            await coordinator._async_update_data()
        assert recovered.value.retry_after == 240

        client.async_get_devices.side_effect = MyQRateLimitError(3600)
        with pytest.raises(UpdateFailed) as server_delay:
            await coordinator._async_update_data()
        assert server_delay.value.retry_after == 3600
    finally:
        await coordinator.async_shutdown()
