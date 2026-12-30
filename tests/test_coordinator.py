import asyncio
from collections.abc import AsyncGenerator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Literal, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientConnectionError, ClientSession
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from myqcloud import (
    GarageDoor,
    MyQApiError,
    MyQAuthenticationError,
    MyQCamera,
    MyQClient,
    MyQDeviceHistoryEvent,
    MyQDevices,
)
from myqcloud.exceptions import MyQForbiddenError
from myqcloud.push_receiver import DoorPushEvent
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myq.const import (
    COMMAND_UPDATE_INITIAL_INTERVAL,
    COMMAND_UPDATE_INTERVAL,
    COMMAND_UPDATE_MIN_DURATION,
    COMMAND_UPDATE_TIMEOUT,
    DEFAULT_UPDATE_INTERVAL,
    EVENT_DEVICE_HISTORY,
)
from custom_components.myq.coordinator import MyQDataUpdateCoordinator

from .http import FakeResponse, FakeSession

DOOR = GarageDoor("account-1", "door-1", "Garage", None, "closed", True)


async def test_coordinator_indexes_every_door(hass: HomeAssistant) -> None:
    client = MagicMock()
    client.async_get_devices = AsyncMock(return_value=MyQDevices((DOOR,)))
    client.async_get_device_history = AsyncMock(return_value=())
    coordinator = MyQDataUpdateCoordinator(hass, MockConfigEntry(), client)

    assert await coordinator._async_update_data() == {"door-1": DOOR}


async def test_coordinator_requests_reauthentication(hass: HomeAssistant) -> None:
    client = MagicMock()
    client.async_get_devices = AsyncMock(side_effect=MyQAuthenticationError)
    coordinator = MyQDataUpdateCoordinator(hass, MockConfigEntry(), client)

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_coordinator_translates_network_failure(hass: HomeAssistant) -> None:
    client = MagicMock()
    client.async_get_devices = AsyncMock(side_effect=ClientConnectionError)
    coordinator = MyQDataUpdateCoordinator(hass, MockConfigEntry(), client)

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


@pytest.fixture
async def command_updates(
    hass: HomeAssistant,
) -> AsyncGenerator[tuple[MyQDataUpdateCoordinator, MagicMock]]:
    client = MagicMock()
    client.async_get_devices = AsyncMock(return_value=MyQDevices((DOOR,)))
    client.async_get_device_history = AsyncMock(return_value=())
    coordinator = MyQDataUpdateCoordinator(hass, MockConfigEntry(), client)
    coordinator.data = {DOOR.serial_number: DOOR}
    yield coordinator, client
    await coordinator.async_shutdown()


async def test_external_push_updates_state_without_polling(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
) -> None:
    coordinator, client = command_updates
    coordinator.async_apply_door_push(DoorPushEvent("door-1", "other-account", "open", 2))
    assert coordinator.data["door-1"].door_state == "closed"
    coordinator.async_apply_door_push(DoorPushEvent("door-1", "account-1", "open", 2))
    assert coordinator.data["door-1"].door_state == "open"
    coordinator.async_apply_door_push(DoorPushEvent("door-1", "account-1", "closed", 1))
    assert coordinator.data["door-1"].door_state == "open"
    coordinator.async_apply_door_push(DoorPushEvent("door-1", "account-1", "closed", 3))
    assert coordinator.data["door-1"].door_state == "closed"
    coordinator.async_apply_door_push(
        DoorPushEvent("camera-1", "account-1", "open", 4, ("camera-1", "door-1"))
    )
    assert coordinator.data["door-1"].door_state == "open"
    assert coordinator.update_interval == DEFAULT_UPDATE_INTERVAL
    client.async_get_devices.assert_not_awaited()


async def test_push_refreshes_latest_device_history(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
) -> None:
    coordinator, client = command_updates
    older = MyQDeviceHistoryEvent(
        "event-1",
        datetime(2026, 12, 20, 1, 25, tzinfo=UTC),
        "Door",
        "Opened",
        "Garage",
        "garagedoor",
        "door-1",
        "Old actor",
        "myQ app",
        "user-1",
    )
    latest = replace(
        older,
        event_id="event-2",
        event_timestamp=datetime(2026, 12, 20, 1, 26, tzinfo=UTC),
        device_event="Closed",
        actor_name="Wall button",
    )
    client.async_get_device_history.return_value = (latest, older)

    coordinator.async_apply_door_push(DoorPushEvent("door-1", "account-1", "open", 2))
    await coordinator.hass.async_block_till_done()

    assert coordinator.door_history.latest_event("door-1") == latest


async def test_history_refresh_fires_each_new_history_event(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
) -> None:
    coordinator, client = command_updates
    older = MyQDeviceHistoryEvent(
        "event-1",
        datetime(2026, 12, 20, 1, 25, tzinfo=UTC),
        "Door",
        "Opened",
        "Garage",
        "garagedoor",
        "door-1",
        "Old actor",
        "remote",
        None,
    )
    first_new = replace(
        older,
        event_id="event-2",
        event_timestamp=datetime(2026, 12, 20, 1, 26, tzinfo=UTC),
        device_event="Closed",
        actor_name="Wall button",
        actor_source="wall_button",
    )
    second_new = replace(
        first_new,
        event_id="event-3",
        event_timestamp=datetime(2026, 12, 20, 1, 27, tzinfo=UTC),
        device_event="Opened",
        actor_name="Vadim",
        actor_source="myQ App",
    )
    client.async_get_device_history.return_value = (older,)
    coordinator.async_apply_door_push(
        DoorPushEvent("door-1", "account-1", "open", older.event_timestamp.timestamp())
    )
    await coordinator.hass.async_block_till_done()
    assert coordinator.door_history.latest_event("door-1") == older
    client.async_get_device_history.return_value = (second_new, first_new, older)
    received: list[dict[str, object]] = []

    @callback
    def record(event: Event[dict[str, object]]) -> None:
        received.append(event.data)

    remove_listener = coordinator.hass.bus.async_listen(EVENT_DEVICE_HISTORY, record)
    coordinator.async_apply_door_push(
        DoorPushEvent("door-1", "account-1", "closed", first_new.event_timestamp.timestamp())
    )
    await coordinator.hass.async_block_till_done()
    remove_listener()

    assert [event["event_id"] for event in received] == ["event-2", "event-3"]
    assert received[0]["action"] == "closed"
    assert received[0]["actor_name"] == "Wall button"
    assert received[1]["action"] == "opened"
    assert received[1]["actor_source"] == "myQ App"
    assert coordinator.door_history.latest_event("door-1") == second_new
    assert coordinator.door_history.last_activation_source("door-1") == "myq_app"


async def test_history_source_overrides_inventory_activation_source(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
) -> None:
    coordinator, client = command_updates
    history_event = MyQDeviceHistoryEvent(
        "event-1",
        datetime(2026, 12, 20, 1, 25, tzinfo=UTC),
        "Door",
        "Closed",
        "Garage",
        "garagedoor",
        "door-1",
        "Wall button",
        "wall_button",
        None,
    )
    client.async_get_device_history.return_value = (history_event,)
    coordinator.async_apply_door_push(
        DoorPushEvent("door-1", "account-1", "closed", history_event.event_timestamp.timestamp())
    )
    await coordinator.hass.async_block_till_done()

    assert coordinator.door_history.last_activation_source("door-1") == "wall_button"


@pytest.mark.parametrize(
    ("second_account", "event_account", "expected_open"),
    [
        ("account-2", "account-2", {"door-2"}),
        ("account-1", "account-1", set()),
        ("account-2", None, set()),
    ],
)
async def test_push_requires_a_single_matching_door(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
    second_account: str,
    event_account: str | None,
    expected_open: set[str],
) -> None:
    coordinator, client = command_updates
    coordinator.data["door-2"] = replace(DOOR, account_id=second_account, serial_number="door-2")
    coordinator.async_apply_door_push(
        DoorPushEvent("door-1", event_account, "open", 2, ("door-1", "door-2"))
    )

    assert {serial for serial, door in coordinator.data.items() if door.is_open} == expected_open
    client.async_get_devices.assert_not_awaited()


@pytest.mark.parametrize(
    ("second_account", "expected_state"),
    [("account-1", "closed"), ("account-2", "open")],
)
async def test_poll_rechecks_push_candidates_after_discovery(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
    second_account: str,
    expected_state: str,
) -> None:
    coordinator, client = command_updates
    second_door = replace(DOOR, serial_number="door-2", account_id=second_account)
    published: list[str | None] = []
    unsubscribe = coordinator.async_add_listener(
        lambda: published.append(coordinator.data["door-1"].door_state)
    )

    async def discover_doors() -> MyQDevices:
        coordinator.async_apply_door_push(
            DoorPushEvent("door-1", "account-1", "open", 102, ("door-1", "door-2"))
        )
        return MyQDevices((DOOR, second_door), requested_at_by_account={"account-1": 101})

    client.async_get_devices.side_effect = discover_doors
    await coordinator.async_refresh()
    unsubscribe()

    assert published == [expected_state]
    assert coordinator.data["door-1"].door_state == expected_state
    assert coordinator.data["door-2"].door_state == "closed"
    client.async_get_devices.assert_awaited_once()


async def test_failed_poll_keeps_the_latest_keypad_push(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
) -> None:
    coordinator, client = command_updates
    candidates = ("keypad-1", "door-1")

    async def fail_after_push() -> MyQDevices:
        coordinator.async_apply_door_push(
            DoorPushEvent("keypad-1", "account-1", "open", 102, candidates)
        )
        raise ClientConnectionError

    client.async_get_devices.side_effect = fail_after_push
    await coordinator.async_refresh()

    assert not coordinator.last_update_success
    assert coordinator.door_position_available("door-1")
    assert coordinator.data["door-1"].door_state == "open"
    coordinator.async_apply_door_push(
        DoorPushEvent("keypad-1", "account-1", "closed", 103, candidates)
    )
    assert coordinator.data["door-1"].door_state == "closed"
    client.async_get_devices.assert_awaited_once()


async def test_failed_inventory_push_still_refreshes_history(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
) -> None:
    coordinator, client = command_updates
    history_event = MyQDeviceHistoryEvent(
        "event-1",
        datetime(2026, 12, 20, 1, 25, tzinfo=UTC),
        "Door",
        "Opened",
        "Garage",
        "garagedoor",
        "door-1",
        "Wall button",
        "myQ app",
        "user-1",
    )

    async def fail_after_push() -> MyQDevices:
        coordinator.async_apply_door_push(DoorPushEvent("door-1", "account-1", "open", 102))
        raise ClientConnectionError

    client.async_get_devices.side_effect = fail_after_push
    client.async_get_device_history.return_value = (history_event,)

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    await coordinator.hass.async_block_till_done()

    client.async_get_device_history.assert_awaited_once_with("account-1", {"door-1"})
    assert coordinator.door_history.latest_event("door-1") == history_event


async def test_failed_history_refresh_is_retried_on_next_inventory(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
) -> None:
    coordinator, client = command_updates
    history_event = MyQDeviceHistoryEvent(
        "event-1",
        datetime(2026, 12, 20, 1, 25, tzinfo=UTC),
        "Door",
        "Opened",
        "Garage",
        "garagedoor",
        "door-1",
        "Wall button",
        "myQ app",
        "user-1",
    )
    client.async_get_device_history.side_effect = MyQApiError("history unavailable")

    with patch("custom_components.myq.door_history_updater.monotonic", return_value=0):
        coordinator.async_apply_door_push(
            DoorPushEvent("door-1", "account-1", "open", history_event.event_timestamp.timestamp())
        )
        await coordinator.hass.async_block_till_done()

    assert coordinator.door_history._pending_serials == {"door-1"}
    assert coordinator.door_history._refresh_task is None

    client.async_get_devices.return_value = MyQDevices((replace(DOOR, door_state="open"),))
    client.async_get_device_history.side_effect = None
    client.async_get_device_history.return_value = (history_event,)
    with patch(
        "custom_components.myq.door_history_updater.monotonic",
        return_value=DEFAULT_UPDATE_INTERVAL.total_seconds(),
    ):
        await coordinator._async_update_data()
        await coordinator.hass.async_block_till_done()

    assert coordinator.door_history.latest_event("door-1") == history_event


async def test_history_refresh_keeps_success_when_another_account_fails(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
) -> None:
    coordinator, client = command_updates
    second_door = replace(DOOR, account_id="account-2", serial_number="door-2")
    coordinator.data[second_door.serial_number] = second_door
    history_event = MyQDeviceHistoryEvent(
        "event-1",
        datetime(2026, 12, 20, 1, 25, tzinfo=UTC),
        "Door",
        "Opened",
        "Garage",
        "garagedoor",
        "door-1",
        "Wall button",
        "myQ app",
        "user-1",
    )

    async def get_history(account_id: str, serials: set[str]) -> tuple[MyQDeviceHistoryEvent, ...]:
        if account_id == "account-2":
            raise MyQForbiddenError("history forbidden")
        assert serials == {"door-1"}
        return (history_event,)

    client.async_get_device_history.side_effect = get_history
    pushed_at = history_event.event_timestamp.timestamp()
    coordinator.async_apply_door_push(DoorPushEvent("door-1", "account-1", "open", pushed_at))
    coordinator.async_apply_door_push(DoorPushEvent("door-2", "account-2", "open", pushed_at))
    await coordinator.hass.async_block_till_done()

    assert coordinator.door_history.latest_event("door-1") == history_event
    assert coordinator.door_history.latest_event("door-2") is None
    assert coordinator.door_history._pending_serials == set()


async def test_forbidden_history_refresh_is_not_retried(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
) -> None:
    coordinator, client = command_updates
    client.async_get_device_history.side_effect = MyQForbiddenError("history forbidden")

    coordinator.async_apply_door_push(DoorPushEvent("door-1", "account-1", "closed", 2))
    await coordinator.hass.async_block_till_done()
    await coordinator._async_update_data()
    await coordinator.hass.async_block_till_done()

    client.async_get_device_history.assert_awaited_once_with("account-1", {"door-1"})
    assert coordinator.door_history._pending_serials == set()


async def test_history_refresh_does_not_replace_newer_cached_event(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
) -> None:
    coordinator, client = command_updates
    newer_event = MyQDeviceHistoryEvent(
        "event-new",
        datetime(2026, 12, 20, 1, 26, tzinfo=UTC),
        "Door",
        "Closed",
        "Garage",
        "garagedoor",
        "door-1",
        "Wall button",
        "myQ app",
        "user-1",
    )
    older_event = replace(
        newer_event,
        event_id="event-old",
        event_timestamp=datetime(2026, 12, 20, 1, 25, tzinfo=UTC),
        device_event="Opened",
        actor_name="Old actor",
    )
    client.async_get_device_history.side_effect = [(newer_event,), (older_event,)]

    coordinator.async_apply_door_push(DoorPushEvent("door-1", "account-1", "open", 2))
    await coordinator.hass.async_block_till_done()
    coordinator.async_apply_door_push(DoorPushEvent("door-1", "account-1", "closed", 3))
    await coordinator.hass.async_block_till_done()

    assert coordinator.door_history.latest_event("door-1") == newer_event


async def test_failed_poll_only_confirms_doors_with_new_pushes(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
) -> None:
    coordinator, client = command_updates
    coordinator.data["door-2"] = replace(DOOR, serial_number="door-2")
    coordinator.async_apply_door_push(DoorPushEvent("door-1", "account-1", "open", 100))
    coordinator.async_apply_door_push(DoorPushEvent("door-2", "account-1", "open", 100))

    async def fail_after_push() -> MyQDevices:
        coordinator.async_apply_door_push(DoorPushEvent("door-1", "account-1", "closed", 101))
        raise ClientConnectionError

    client.async_get_devices.side_effect = fail_after_push
    await coordinator.async_refresh()

    assert coordinator.door_position_available("door-1")
    assert coordinator.data["door-1"].door_state == "closed"
    assert not coordinator.door_position_available("door-2")
    client.async_get_devices.assert_awaited_once()


@pytest.mark.parametrize(
    ("during_account_discovery", "expected_state"), [(True, "closed"), (False, "open")]
)
async def test_poll_orders_push_against_the_device_request(
    hass: HomeAssistant, during_account_discovery: bool, expected_state: str
) -> None:
    class PushResponse(FakeResponse):
        async def read(self) -> bytes:
            event_time = 100 if during_account_discovery else 102
            coordinator.async_apply_door_push(
                DoorPushEvent("door-1", "account-1", "open", event_time)
            )
            return await super().read()

    accounts_response = PushResponse if during_account_discovery else FakeResponse
    devices_response = FakeResponse if during_account_discovery else PushResponse
    session = FakeSession(
        request_responses=[
            accounts_response("", body='{"accounts":[{"id":"account-1"}]}'),
            devices_response(
                "",
                body='{"items":[{"device_family":"garagedoor","serial_number":"door-1",'
                '"state":{"door_state":"closed","online":true}}]}',
            ),
            FakeResponse("", body='{"device_history":[]}'),
        ]
    )
    auth = MagicMock()
    auth.async_access_token = AsyncMock(return_value="access")
    client = MyQClient(cast(ClientSession, session), auth)
    coordinator = MyQDataUpdateCoordinator(hass, MockConfigEntry(), client)
    coordinator.data = {DOOR.serial_number: DOOR}

    with patch("myqcloud.client.time", return_value=101):
        await coordinator.async_refresh()
    await hass.async_block_till_done()
    coordinator.async_apply_door_push(DoorPushEvent("door-1", "account-1", "open", 100))
    assert coordinator.data["door-1"].door_state == expected_state
    assert len(session.calls) == 3
    await coordinator.async_shutdown()


@pytest.mark.parametrize(
    ("initial", "moving", "target"),
    [("closed", "opening", "open"), ("open", "closing", "closed")],
)
async def test_command_polling_waits_for_confirmed_state(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
    initial: str,
    moving: str,
    target: Literal["open", "closed"],
) -> None:
    coordinator, client = command_updates
    client.async_get_devices.return_value = MyQDevices((replace(DOOR, door_state=initial),))
    with patch("custom_components.myq.coordinator.monotonic", return_value=0) as clock:
        coordinator.async_schedule_command_updates("door-1", target)
        assert coordinator.update_interval == COMMAND_UPDATE_INITIAL_INTERVAL
        client.async_get_devices.assert_not_awaited()

        await coordinator.async_refresh()
        assert coordinator.data["door-1"].door_state == initial

        client.async_get_devices.return_value = MyQDevices((replace(DOOR, door_state=moving),))
        await coordinator.async_refresh()
        assert coordinator.data["door-1"].door_state == moving

        client.async_get_devices.return_value = MyQDevices((replace(DOOR, door_state=target),))
        await coordinator.async_refresh()
        assert coordinator.data["door-1"].door_state == target
        assert coordinator.update_interval != DEFAULT_UPDATE_INTERVAL

        clock.return_value = COMMAND_UPDATE_MIN_DURATION.total_seconds()
        await coordinator.async_refresh()
    assert coordinator.update_interval == DEFAULT_UPDATE_INTERVAL


async def test_command_polling_gradually_increases_intervals(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
) -> None:
    coordinator, client = command_updates
    coordinator.async_schedule_command_updates("door-1", "open")
    client.async_get_devices.assert_not_awaited()
    for expected in (1, 2, 3, 4, 5, 5, 5):
        assert coordinator.update_interval == timedelta(seconds=expected)
        await coordinator.async_refresh()
    assert coordinator.update_interval == COMMAND_UPDATE_INTERVAL


@pytest.mark.parametrize(
    ("initial", "target", "motion"),
    [
        ("closed", "open", "opening"),
        ("open", "closed", "closing"),
        ("closed", "closed", None),
        ("open", "open", None),
        ("unknown", "open", None),
        ("opening", "closed", None),
    ],
)
async def test_unchanged_status_keeps_provisional_motion_until_status_changes(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
    initial: str,
    target: Literal["open", "closed"],
    motion: str | None,
) -> None:
    coordinator, client = command_updates
    door = replace(DOOR, door_state=initial)
    coordinator.data = {door.serial_number: door}
    client.async_get_devices.return_value = MyQDevices((door,))
    listener = MagicMock()
    unsubscribe = coordinator.async_add_listener(listener)

    coordinator.async_schedule_command_updates(door.serial_number, target)
    assert coordinator.command_motion(door.serial_number) == motion
    assert coordinator.data[door.serial_number] is door
    client.async_get_devices.assert_not_awaited()
    listener.assert_called_once()

    for poll in range(4):
        await coordinator.async_refresh()
        assert coordinator.command_motion(door.serial_number) == motion
        assert coordinator.data[door.serial_number] is door
        assert listener.call_count == poll + 2

    client.async_get_devices.return_value = MyQDevices((replace(door, door_state="moving"),))
    await coordinator.async_refresh()
    assert coordinator.command_motion(door.serial_number) is None

    client.async_get_devices.return_value = MyQDevices((door,))
    await coordinator.async_refresh()
    assert coordinator.command_motion(door.serial_number) is None
    assert coordinator.data[door.serial_number] is door
    unsubscribe()


@pytest.mark.parametrize(
    ("initial", "target", "reported"),
    [
        ("closed", "open", "opening"),
        ("closed", "open", "open"),
        ("open", "closed", "closing"),
        ("open", "closed", "closed"),
    ],
)
async def test_first_changed_status_immediately_replaces_provisional_motion(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
    initial: str,
    target: Literal["open", "closed"],
    reported: str,
) -> None:
    coordinator, client = command_updates
    coordinator.data = {DOOR.serial_number: replace(DOOR, door_state=initial)}
    coordinator.async_schedule_command_updates(DOOR.serial_number, target)
    client.async_get_devices.return_value = MyQDevices((replace(DOOR, door_state=reported),))

    await coordinator.async_refresh()
    assert coordinator.command_motion(DOOR.serial_number) is None
    assert coordinator.data[DOOR.serial_number].door_state == reported


async def test_unchanged_state_stops_fast_polling_at_deadline(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
) -> None:
    coordinator, _ = command_updates
    with patch("custom_components.myq.coordinator.monotonic", return_value=0) as clock:
        coordinator.async_schedule_command_updates("door-1", "open")
        clock.return_value = COMMAND_UPDATE_TIMEOUT.total_seconds()
        await coordinator.async_refresh()
    assert coordinator.update_interval == DEFAULT_UPDATE_INTERVAL
    assert coordinator.data["door-1"].door_state == "closed"
    assert coordinator.command_motion("door-1") is None


@pytest.mark.parametrize("doors", [(), (replace(DOOR, online=False),)])
async def test_missing_or_offline_door_stops_fast_polling(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
    doors: tuple[GarageDoor, ...],
) -> None:
    coordinator, client = command_updates
    coordinator.async_schedule_command_updates("door-1", "open")
    client.async_get_devices.return_value = MyQDevices(doors)
    await coordinator.async_refresh()
    assert coordinator.update_interval == DEFAULT_UPDATE_INTERVAL
    assert coordinator.command_motion("door-1") is None


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ClientConnectionError, UpdateFailed),
        (MyQApiError, UpdateFailed),
        (TimeoutError, UpdateFailed),
        (MyQAuthenticationError, ConfigEntryAuthFailed),
    ],
)
async def test_poll_failure_stops_fast_polling(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
    error: type[Exception],
    expected: type[Exception],
) -> None:
    coordinator, client = command_updates
    coordinator.async_schedule_command_updates("door-1", "open")
    client.async_get_devices.side_effect = error
    with pytest.raises(expected):
        await coordinator._async_update_data()
    assert coordinator.update_interval == DEFAULT_UPDATE_INTERVAL
    assert coordinator.command_motion("door-1") is None


@pytest.mark.parametrize("previous_window", [COMMAND_UPDATE_MIN_DURATION, COMMAND_UPDATE_TIMEOUT])
async def test_new_command_replaces_previous_target_and_deadline(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
    previous_window: timedelta,
) -> None:
    coordinator, client = command_updates
    with patch("custom_components.myq.coordinator.monotonic", return_value=0) as clock:
        coordinator.async_schedule_command_updates("door-1", "open")
        for _ in range(4):
            await coordinator.async_refresh()
        assert coordinator.update_interval == COMMAND_UPDATE_INTERVAL
        clock.return_value = previous_window.total_seconds() - 1
        client.async_get_devices.return_value = MyQDevices((replace(DOOR, door_state="opening"),))
        coordinator.async_schedule_command_updates("door-1", "closed")
        assert coordinator.update_interval == COMMAND_UPDATE_INITIAL_INTERVAL
        clock.return_value = previous_window.total_seconds()
        client.async_get_devices.return_value = MyQDevices((replace(DOOR, door_state="open"),))
        await coordinator.async_refresh()
        assert coordinator.update_interval == timedelta(seconds=2)
        client.async_get_devices.return_value = MyQDevices((replace(DOOR, door_state="closing"),))
        await coordinator.async_refresh()
        assert coordinator.data["door-1"].is_closing
        assert coordinator.update_interval == timedelta(seconds=3)
        client.async_get_devices.return_value = MyQDevices((DOOR,))
        await coordinator.async_refresh()
        assert coordinator.update_interval != DEFAULT_UPDATE_INTERVAL
        clock.return_value = (
            previous_window.total_seconds() - 1 + COMMAND_UPDATE_MIN_DURATION.total_seconds()
        )
        await coordinator.async_refresh()
    assert coordinator.update_interval == DEFAULT_UPDATE_INTERVAL


async def test_each_door_keeps_its_own_command_target(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
) -> None:
    coordinator, client = command_updates
    other = replace(DOOR, serial_number="door-2", door_state="open")
    client.async_get_devices.return_value = MyQDevices((DOOR, other))
    with patch("custom_components.myq.coordinator.monotonic", return_value=0) as clock:
        coordinator.async_schedule_command_updates("door-1", "open")
        coordinator.async_schedule_command_updates("door-2", "closed")
        client.async_get_devices.return_value = MyQDevices(
            (
                replace(DOOR, door_state="open"),
                replace(other, door_state="closing"),
            )
        )
        clock.return_value = COMMAND_UPDATE_MIN_DURATION.total_seconds()
        await coordinator.async_refresh()
        assert coordinator.update_interval == timedelta(seconds=2)
        client.async_get_devices.return_value = MyQDevices(
            (
                replace(DOOR, door_state="open"),
                replace(other, door_state="closed"),
            )
        )
        await coordinator.async_refresh()
    assert coordinator.update_interval == DEFAULT_UPDATE_INTERVAL


@pytest.mark.parametrize("fails", [False, True])
async def test_old_refresh_cannot_complete_new_command(
    command_updates: tuple[MyQDataUpdateCoordinator, MagicMock],
    fails: bool,
) -> None:
    coordinator, client = command_updates
    requested = asyncio.Event()
    release = asyncio.Event()

    async def delayed_read() -> MyQDevices:
        requested.set()
        await release.wait()
        if fails:
            raise ClientConnectionError("Old request failed")
        return MyQDevices((replace(DOOR, door_state="open"),))

    with patch("custom_components.myq.coordinator.monotonic", return_value=0) as clock:
        coordinator.async_schedule_command_updates("door-1", "closed")
        client.async_get_devices.side_effect = delayed_read
        old_refresh = asyncio.create_task(coordinator.async_refresh())
        await requested.wait()
        clock.return_value = COMMAND_UPDATE_MIN_DURATION.total_seconds()
        coordinator.async_schedule_command_updates("door-1", "open")
        release.set()
        await old_refresh
        assert coordinator.update_interval == COMMAND_UPDATE_INITIAL_INTERVAL
        assert coordinator.command_motion("door-1") == "opening"

        client.async_get_devices.side_effect = None
        client.async_get_devices.return_value = MyQDevices((replace(DOOR, door_state="opening"),))
        await coordinator.async_refresh()
        assert coordinator.data["door-1"].is_opening
        assert coordinator.update_interval == timedelta(seconds=2)
        assert coordinator.command_motion("door-1") is None

        clock.return_value += COMMAND_UPDATE_MIN_DURATION.total_seconds()
        client.async_get_devices.return_value = MyQDevices((replace(DOOR, door_state="open"),))
        await coordinator.async_refresh()
    assert coordinator.update_interval == DEFAULT_UPDATE_INTERVAL


async def test_camera_inventory_updates_without_door_changes(hass: HomeAssistant) -> None:
    camera = MyQCamera("TC-0007-20000001", True)
    client = MagicMock()
    client.async_get_devices = AsyncMock(return_value=MyQDevices(cameras=(camera,)))
    coordinator = MyQDataUpdateCoordinator(hass, MockConfigEntry(), client)
    listener = MagicMock()
    unsubscribe = coordinator.async_add_listener(listener)
    try:
        await coordinator.async_refresh()
        assert coordinator.data == {}
        assert coordinator.cameras == {camera.serial_number: camera}
        client.async_get_devices.return_value = MyQDevices(cameras=(replace(camera, online=False),))
        await coordinator.async_refresh()
        assert coordinator.cameras[camera.serial_number].online is False
        assert listener.call_count == 2
        client.async_get_devices.side_effect = ClientConnectionError
        await coordinator.async_refresh()
        assert coordinator.last_update_success is False
        assert coordinator.cameras[camera.serial_number].online is False
    finally:
        unsubscribe()
        await coordinator.async_shutdown()


@pytest.mark.parametrize("attached", [False, True])
async def test_partial_inventory_keeps_only_confirmed_camera_models(
    hass: HomeAssistant, attached: bool
) -> None:
    keypad = MyQCamera("TC-0007-20000001", True, "vkp-camera")
    other = MyQCamera("TC-0007-20000002", True)
    entry = MockConfigEntry(domain="myq")
    entry.add_to_hass(hass)
    client = MagicMock()
    client.async_get_devices = AsyncMock()
    coordinator = MyQDataUpdateCoordinator(hass, entry, client)

    async def discover(camera: MyQCamera) -> MyQCamera | None:
        inventory = (
            MyQDevices(doors=(replace(DOOR, camera=camera),))
            if attached
            else MyQDevices(cameras=(camera,))
        )
        client.async_get_devices.return_value = inventory
        await coordinator.async_refresh()
        if attached:
            return coordinator.data[DOOR.serial_number].camera
        return coordinator.cameras[camera.serial_number]

    try:
        assert await discover(keypad) == keypad
        partial = replace(keypad, device_model=None, online=False, name="Side")
        assert await discover(partial) == replace(partial, device_model=keypad.device_model)
        assert keypad.serial_number in coordinator.keypad_devices
        assert await discover(other) == other
        assert other.serial_number not in coordinator.keypad_devices
        corrected = replace(keypad, device_model="Integrated camera")
        assert await discover(corrected) == corrected
        assert keypad.serial_number not in coordinator.keypad_devices
        assert client.async_get_devices.await_count == 4
    finally:
        await coordinator.async_shutdown()
