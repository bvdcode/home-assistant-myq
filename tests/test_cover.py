import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from aiohttp import ClientConnectionError
from homeassistant.components.cover import CoverDeviceClass
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from myqcloud import GarageDoor, MyQApiError, MyQAuthenticationError, MyQDeviceHistoryEvent

from custom_components.myq.const import DOMAIN
from custom_components.myq.cover import MyQGarageDoor

from .http import FakeResponse, FakeSession
from .test_init import _entry


@pytest.mark.parametrize(
    ("device_type", "device_class", "translation_key"),
    [
        ("Gate", CoverDeviceClass.GATE, "gate"),
        ("garagedooropener", CoverDeviceClass.GARAGE, "garage_door"),
        (None, CoverDeviceClass.GARAGE, "garage_door"),
    ],
)
async def test_cover_uses_reported_opener_type(
    hass: HomeAssistant,
    device_type: str | None,
    device_class: CoverDeviceClass,
    translation_key: str,
) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    existing = registry.async_get_or_create(
        "cover", DOMAIN, "opener-1", config_entry=entry, translation_key="garage_door"
    )
    item = {
        "device_family": "garagedoor",
        "serial_number": "opener-1",
        "name": "Side gate",
        "state": {"door_state": "closed", "online": True},
    }
    if device_type is not None:
        item["device_type"] = device_type
    session = FakeSession(
        request_responses=[
            FakeResponse("", body='{"accounts":[{"id":"account-1"}]}'),
            FakeResponse("", body=json.dumps({"items": [item]})),
        ]
    )
    with (
        patch("custom_components.myq.async_get_clientsession", return_value=session),
        patch("custom_components.myq.MyQClient.async_read_opener_setting", return_value=None),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    state = hass.states.get(existing.entity_id)
    assert state is not None and state.state == "closed"
    assert state.attributes["device_class"] == device_class
    entity = registry.async_get(existing.entity_id)
    assert entity is not None and entity.translation_key == translation_key
    assert entity.unique_id == "opener-1"
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("state", "closed", "opening", "closing"),
    [
        ("closed", True, False, False),
        ("open", False, False, False),
        ("opening", False, True, False),
        ("closing", False, False, True),
        ("moving", False, False, False),
        ("unknown", None, False, False),
    ],
)
def test_cover_maps_door_state(
    state: str,
    closed: bool | None,
    opening: bool,
    closing: bool,
) -> None:
    entity, _ = _entity(state)

    assert entity.is_closed is closed
    assert entity.is_opening is opening
    assert entity.is_closing is closing


def test_cover_exposes_latest_history_attributes() -> None:
    entity, coordinator = _entity("closed")
    coordinator.door_history.latest_event.return_value = MyQDeviceHistoryEvent(
        "event-1",
        datetime(2026, 12, 20, 1, 25, 37, tzinfo=UTC),
        "Door",
        "Closed",
        "Garage",
        "garagedoor",
        "door-1",
        "Wall button",
        "wall_button",
        None,
    )

    assert entity.extra_state_attributes == {
        "last_actor": "Wall button",
        "last_action": "closed",
        "last_action_at": "2026-12-20T01:25:37+00:00",
        "last_action_source": "wall_button",
    }


@pytest.mark.parametrize(("initial", "motion"), [("closed", "opening"), ("open", "closing")])
def test_cover_shows_provisional_motion_without_changing_confirmed_state(
    initial: str, motion: str
) -> None:
    entity, coordinator = _entity(initial)
    coordinator.command_motion.return_value = motion

    assert entity.is_closed is False
    assert entity.is_opening is (motion == "opening")
    assert entity.is_closing is (motion == "closing")
    assert entity.door is not None and entity.door.door_state == initial


@pytest.mark.parametrize("operation", ["open", "close"])
async def test_cover_commands_client_once_then_schedules_updates(operation: str) -> None:
    entity, coordinator = _entity("closed")
    commands = {"open": entity.async_open_cover, "close": entity.async_close_cover}
    calls = MagicMock()
    calls.attach_mock(coordinator.client.async_open_door, "open")
    calls.attach_mock(coordinator.client.async_close_door, "close")
    calls.attach_mock(coordinator.async_schedule_command_updates, "refresh")

    await commands[operation]()

    expected = {"open": call.open(entity.door), "close": call.close(entity.door)}[operation]
    assert calls.mock_calls == [
        expected,
        call.refresh("door-1", {"open": "open", "close": "closed"}[operation]),
    ]
    assert (
        coordinator.client.async_open_door.await_count
        + coordinator.client.async_close_door.await_count
    ) == 1
    coordinator.async_schedule_command_updates.assert_called_once_with(
        "door-1", {"open": "open", "close": "closed"}[operation]
    )


@pytest.mark.parametrize("operation", ["open", "close"])
@pytest.mark.parametrize(
    "error_type", [MyQApiError, MyQAuthenticationError, ClientConnectionError, TimeoutError]
)
async def test_cover_translates_command_failure_without_retry_or_refresh(
    operation: str,
    error_type: type[MyQApiError | MyQAuthenticationError | ClientConnectionError | TimeoutError],
) -> None:
    entity, coordinator = _entity("closed")
    commands = {"open": entity.async_open_cover, "close": entity.async_close_cover}
    calls = MagicMock()
    calls.attach_mock(coordinator.client.async_open_door, "open")
    calls.attach_mock(coordinator.client.async_close_door, "close")
    error = error_type("Command rejected")
    coordinator.client.async_open_door.side_effect = error
    coordinator.client.async_close_door.side_effect = error

    with pytest.raises(HomeAssistantError) as raised:
        await commands[operation]()

    assert raised.value.__cause__ is error
    assert raised.value.translation_domain == DOMAIN
    assert raised.value.translation_key == "command_failed"
    expected = {"open": call.open(entity.door), "close": call.close(entity.door)}[operation]
    assert calls.mock_calls == [expected]
    coordinator.async_schedule_command_updates.assert_not_called()


@pytest.mark.parametrize("operation", ["open", "close"])
async def test_cancelled_door_command_stays_cancelled(operation: str) -> None:
    entity, coordinator = _entity("closed")
    coordinator.client.async_open_door.side_effect = asyncio.CancelledError
    coordinator.client.async_close_door.side_effect = asyncio.CancelledError
    commands = {"open": entity.async_open_cover, "close": entity.async_close_cover}

    with pytest.raises(asyncio.CancelledError):
        await commands[operation]()

    assert (
        coordinator.client.async_open_door.await_count
        + coordinator.client.async_close_door.await_count
    ) == 1
    coordinator.async_schedule_command_updates.assert_not_called()


async def test_missing_door_has_no_state_and_cannot_receive_commands() -> None:
    entity, coordinator = _entity("closed")
    coordinator.data = {}
    coordinator.door_position_available.return_value = False

    assert entity.available is False
    assert entity.is_closed is None
    assert entity.is_opening is False
    assert entity.is_closing is False
    for command in (entity.async_open_cover, entity.async_close_cover):
        with pytest.raises(HomeAssistantError):
            await command()

    coordinator.client.async_open_door.assert_not_awaited()
    coordinator.client.async_close_door.assert_not_awaited()
    coordinator.async_schedule_command_updates.assert_not_called()


def _entity(state: str) -> tuple[MyQGarageDoor, MagicMock]:
    door = GarageDoor("account-1", "door-1", "Garage", None, state, True)
    coordinator = MagicMock()
    coordinator.data = {door.serial_number: door}
    coordinator.command_motion.return_value = None
    coordinator.door_history.latest_event.return_value = None
    coordinator.client.async_open_door = AsyncMock()
    coordinator.client.async_close_door = AsyncMock()
    coordinator.async_schedule_command_updates = MagicMock()
    return MyQGarageDoor(coordinator, door), coordinator
