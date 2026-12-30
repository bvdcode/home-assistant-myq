"""Door movement, native Activity filtering and restart behavior."""

import asyncio
from collections.abc import AsyncGenerator
from dataclasses import replace
from datetime import timedelta
from typing import cast
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.logbook import _process_logbook_platform
from homeassistant.components.logbook.helpers import (
    async_determine_event_types,
    event_forwarder_filtered,
)
from homeassistant.components.logbook.models import (
    LazyEventPartialState,
    LogbookConfig,
    async_event_to_row,
)
from homeassistant.components.logbook.processor import EventProcessor
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.integration_platform import async_process_integration_platforms
from homeassistant.util import dt as dt_util
from myqcloud import MyQApiError, MyQDeviceHistoryEvent, MyQDevices
from myqcloud.exceptions import MyQForbiddenError
from myqcloud.push_receiver import DoorPushEvent
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_restore_state_shutdown_restart,
)
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_recorder_block_till_done,
)

from custom_components.myq import logbook
from custom_components.myq.const import DOMAIN, EVENT_DEVICE_HISTORY
from custom_components.myq.coordinator import MyQDataUpdateCoordinator
from custom_components.myq.door_history import restored_event
from custom_components.myq.runtime import MyQRuntimeData

from .test_init import DOOR, _entry


def _opened() -> MyQDeviceHistoryEvent:
    return MyQDeviceHistoryEvent(
        "open-1",
        dt_util.utcnow() - timedelta(seconds=11),
        "Door",
        "Opened",
        DOOR.name,
        "garagedoor",
        DOOR.serial_number,
        "Alex",
        "myq",
        "user-1",
    )


def _push(serial: str = DOOR.serial_number) -> DoorPushEvent:
    return DoorPushEvent(serial, DOOR.account_id, "open", dt_util.utcnow().timestamp())


async def _tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: int) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


@pytest.fixture
async def history(
    hass: HomeAssistant,
) -> AsyncGenerator[tuple[MyQDataUpdateCoordinator, MagicMock]]:
    client = MagicMock()
    client.async_get_device_history = AsyncMock(return_value=())
    coordinator = MyQDataUpdateCoordinator(hass, MockConfigEntry(), client)
    coordinator.data = {DOOR.serial_number: DOOR}
    try:
        yield coordinator, client
    finally:
        await coordinator.async_shutdown()


@pytest.fixture
def events(hass: HomeAssistant) -> list[Event]:
    received: list[Event] = []

    @callback
    def record(event: Event) -> None:
        received.append(event)

    hass.bus.async_listen(EVENT_DEVICE_HISTORY, record)
    return received


async def test_late_history_after_poll_does_not_wait_for_next_movement(
    history: tuple[MyQDataUpdateCoordinator, MagicMock],
    freezer: FrozenDateTimeFactory,
    events: list[Event],
) -> None:
    coordinator, client = history
    await _tick(coordinator.hass, freezer, 30)
    opening = _opened()
    closing = replace(
        opening,
        event_id="close-1",
        device_event="Closed",
        actor_name="Pat",
        event_timestamp=dt_util.utcnow() - timedelta(seconds=22),
    )
    old = replace(opening, event_timestamp=opening.event_timestamp - timedelta(minutes=70))
    coordinator.door_history.async_restore(DOOR.serial_number, old)
    coordinator.data = {DOOR.serial_number: replace(DOOR, door_state="open")}
    client.async_get_devices = AsyncMock(
        side_effect=[MyQDevices((replace(DOOR, door_state="closing"),)), MyQDevices((DOOR,))]
    )
    client.async_get_device_history.side_effect = [(old,), (old,), (closing, old)]

    await coordinator.async_refresh()
    await coordinator.hass.async_block_till_done()
    client.async_get_device_history.assert_not_awaited()
    await coordinator.async_refresh()
    await coordinator.hass.async_block_till_done()
    assert client.async_get_device_history.await_count == 1
    await _tick(coordinator.hass, freezer, 5)
    assert client.async_get_device_history.await_count == 2
    assert not events
    await _tick(coordinator.hass, freezer, 15)
    assert coordinator.door_history.latest_event(DOOR.serial_number) == closing
    assert [event.data["event_id"] for event in events] == ["close-1"]
    assert client.async_get_devices.await_count == 2
    assert client.async_get_device_history.await_count == 3


@pytest.mark.parametrize("stale_action", ["Closed", "Opened"])
async def test_first_push_does_not_replay_an_old_action(
    history: tuple[MyQDataUpdateCoordinator, MagicMock],
    freezer: FrozenDateTimeFactory,
    events: list[Event],
    stale_action: str,
) -> None:
    coordinator, client = history
    fresh = _opened()
    stale = replace(
        fresh,
        device_event=stale_action,
        event_id="old",
        event_timestamp=fresh.event_timestamp - timedelta(hours=1),
    )
    client.async_get_device_history.side_effect = [(stale,), (fresh, stale)]
    coordinator.async_apply_door_push(_push())
    await coordinator.hass.async_block_till_done()
    assert not events
    assert coordinator.door_history.latest_event(DOOR.serial_number) is None
    await _tick(coordinator.hass, freezer, 5)
    await _tick(coordinator.hass, freezer, 60)
    assert [event.data["event_id"] for event in events] == ["open-1"]
    assert client.async_get_device_history.await_count == 2


async def test_restored_attributes_do_not_replay_activity_from_before_restart(
    history: tuple[MyQDataUpdateCoordinator, MagicMock],
    freezer: FrozenDateTimeFactory,
    events: list[Event],
) -> None:
    coordinator, client = history
    start = dt_util.utcnow()
    saved = replace(_opened(), event_id="saved", event_timestamp=start - timedelta(minutes=10))
    before_restart = replace(
        saved,
        event_id="previous",
        device_event="Closed",
        event_timestamp=start - timedelta(minutes=5),
    )
    coordinator.door_history.async_restore(DOOR.serial_number, saved)
    assert coordinator.door_history.latest_event(DOOR.serial_number) == saved
    await _tick(coordinator.hass, freezer, 30)
    client.async_get_device_history.return_value = (_opened(), before_restart, saved)
    coordinator.async_apply_door_push(_push())
    await coordinator.hass.async_block_till_done()
    assert [event.data["event_id"] for event in events] == ["open-1"]
    client.async_get_device_history.assert_awaited_once()


async def test_recent_pre_restart_action_cannot_confirm_a_new_push(
    history: tuple[MyQDataUpdateCoordinator, MagicMock],
    freezer: FrozenDateTimeFactory,
    events: list[Event],
) -> None:
    coordinator, client = history
    previous = replace(_opened(), event_id="previous")
    saved = replace(
        previous, event_id="saved", event_timestamp=dt_util.utcnow() - timedelta(minutes=2)
    )
    coordinator.door_history.async_restore(DOOR.serial_number, saved)
    await _tick(coordinator.hass, freezer, 30)
    client.async_get_device_history.side_effect = [(previous,), (_opened(), previous)]
    coordinator.async_apply_door_push(_push())
    await coordinator.hass.async_block_till_done()
    assert not events
    await _tick(coordinator.hass, freezer, 5)
    assert [event.data["event_id"] for event in events] == ["open-1"]


@pytest.mark.parametrize(
    ("position", "source", "expected"),
    [
        ("closed", "remote", "remote"),
        ("open", "remote", "remote"),
        ("closed", None, None),
        ("open", None, "myq"),
    ],
)
async def test_activation_source_after_restart(
    history: tuple[MyQDataUpdateCoordinator, MagicMock],
    position: str,
    source: str | None,
    expected: str | None,
) -> None:
    coordinator, _ = history
    coordinator.data[DOOR.serial_number] = replace(
        DOOR, door_state=position, last_device_activation_source=source
    )
    saved = _opened()
    coordinator.door_history.async_restore(DOOR.serial_number, saved)
    assert coordinator.door_history.last_activation_source(DOOR.serial_number) == expected
    assert coordinator.door_history.latest_event(DOOR.serial_number) == saved


@pytest.mark.parametrize("together", [False, True])
async def test_late_opening_is_published_once_before_closing(
    history: tuple[MyQDataUpdateCoordinator, MagicMock],
    freezer: FrozenDateTimeFactory,
    events: list[Event],
    together: bool,
) -> None:
    coordinator, client = history
    opened = _opened()
    coordinator.async_apply_door_push(_push())
    await coordinator.hass.async_block_till_done()
    for seconds in (5, 15, 8):
        await _tick(coordinator.hass, freezer, seconds)
    assert not events
    assert client.async_get_device_history.await_count == 3

    closed = replace(
        opened,
        event_id="close-1",
        event_timestamp=dt_util.utcnow() - timedelta(seconds=22),
        device_event="Closed",
    )
    client.async_get_device_history.return_value = (closed, opened) if together else (opened,)
    coordinator.async_apply_door_push(replace(_push(), state="closed"))
    await coordinator.hass.async_block_till_done()
    if not together:
        assert [event.data["event_id"] for event in events] == ["open-1"]
        client.async_get_device_history.return_value = (closed, opened)
        await _tick(coordinator.hass, freezer, 5)
    await _tick(coordinator.hass, freezer, 30)
    assert [event.data["event_id"] for event in events] == ["open-1", "close-1"]
    assert coordinator.door_history.latest_event(DOOR.serial_number) == closed
    assert client.async_get_device_history.await_count == (4 if together else 5)


@pytest.mark.parametrize("delayed", [False, True])
async def test_duplicate_push_shares_the_original_history_check(
    history: tuple[MyQDataUpdateCoordinator, MagicMock],
    freezer: FrozenDateTimeFactory,
    events: list[Event],
    delayed: bool,
) -> None:
    coordinator, client = history
    opened = _opened()
    if not delayed:
        client.async_get_device_history.return_value = (opened,)
    coordinator.async_apply_door_push(_push())
    await coordinator.hass.async_block_till_done()
    await _tick(coordinator.hass, freezer, 1)
    coordinator.async_apply_door_push(_push())
    await coordinator.hass.async_block_till_done()
    client.async_get_device_history.assert_awaited_once()
    client.async_get_device_history.return_value = (opened,)
    await _tick(coordinator.hass, freezer, 4)
    assert [event.data["event_id"] for event in events] == ["open-1"]
    await _tick(coordinator.hass, freezer, 30)
    assert client.async_get_device_history.await_count == (2 if delayed else 1)


async def test_later_same_position_push_can_report_a_new_cycle(
    history: tuple[MyQDataUpdateCoordinator, MagicMock],
    freezer: FrozenDateTimeFactory,
    events: list[Event],
) -> None:
    coordinator, client = history
    first = _opened()
    client.async_get_device_history.return_value = (first,)
    coordinator.async_apply_door_push(_push())
    await coordinator.hass.async_block_till_done()
    await _tick(coordinator.hass, freezer, 120)
    second = replace(_opened(), event_id="open-2")
    client.async_get_device_history.return_value = (second, first)
    coordinator.async_apply_door_push(_push())
    await coordinator.hass.async_block_till_done()
    assert [event.data["event_id"] for event in events] == ["open-1", "open-2"]
    assert client.async_get_device_history.await_count == 2


async def test_empty_history_retries_are_bounded_and_batched_per_account(
    history: tuple[MyQDataUpdateCoordinator, MagicMock],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator, client = history
    coordinator.data["door-2"] = replace(DOOR, serial_number="door-2")
    for serial in tuple(coordinator.data):
        coordinator.async_apply_door_push(_push(serial))
    await coordinator.hass.async_block_till_done()
    for seconds in (5, 15, 120):
        await _tick(coordinator.hass, freezer, seconds)
    assert (
        client.async_get_device_history.await_args_list
        == [call(DOOR.account_id, {"door-1", "door-2"})] * 3
    )


async def test_only_missing_door_is_checked_again(
    history: tuple[MyQDataUpdateCoordinator, MagicMock],
    freezer: FrozenDateTimeFactory,
    events: list[Event],
) -> None:
    coordinator, client = history
    coordinator.data["door-2"] = replace(DOOR, serial_number="door-2")
    second = replace(_opened(), device_serial_number="door-2", event_id="open-2")
    client.async_get_device_history.side_effect = [(_opened(),), (second,)]
    for serial in tuple(coordinator.data):
        coordinator.async_apply_door_push(_push(serial))
    await coordinator.hass.async_block_till_done()
    await _tick(coordinator.hass, freezer, 5)
    await _tick(coordinator.hass, freezer, 20)
    assert client.async_get_device_history.await_args_list == [
        call(DOOR.account_id, {"door-1", "door-2"}),
        call(DOOR.account_id, {"door-2"}),
    ]
    assert [event.data["event_id"] for event in events] == ["open-1", "open-2"]


async def test_superseding_movement_cancels_previous_retry(
    history: tuple[MyQDataUpdateCoordinator, MagicMock],
    freezer: FrozenDateTimeFactory,
    events: list[Event],
) -> None:
    coordinator, client = history
    client.async_get_device_history.side_effect = [(), (replace(_opened(), device_event="Closed"),)]
    coordinator.async_apply_door_push(_push())
    await coordinator.hass.async_block_till_done()
    await _tick(coordinator.hass, freezer, 1)
    coordinator.async_apply_door_push(replace(_push(), state="closed"))
    await coordinator.hass.async_block_till_done()
    await _tick(coordinator.hass, freezer, 30)
    assert client.async_get_device_history.await_count == 2
    assert [event.data["action"] for event in events] == ["closed"]


@pytest.mark.parametrize("stale", [True, False])
async def test_new_movement_while_history_is_in_flight(
    history: tuple[MyQDataUpdateCoordinator, MagicMock],
    freezer: FrozenDateTimeFactory,
    events: list[Event],
    stale: bool,
) -> None:
    coordinator, client = history
    opened = _opened()
    if stale:
        opened = replace(opened, event_timestamp=dt_util.utcnow() - timedelta(hours=1))
    closed = replace(_opened(), device_event="Closed", event_timestamp=dt_util.utcnow())

    async def fetch(account: str, serials: set[str]) -> tuple[MyQDeviceHistoryEvent, ...]:
        if client.async_get_device_history.await_count == 1:
            freezer.tick(timedelta(seconds=10))
            coordinator.async_apply_door_push(replace(_push(), state="closed"))
            return (opened,)
        return (closed, opened)

    client.async_get_device_history.side_effect = fetch
    coordinator.async_apply_door_push(_push())
    await coordinator.hass.async_block_till_done()
    await _tick(coordinator.hass, freezer, 30)
    assert client.async_get_device_history.await_count == 2
    assert coordinator.door_history.latest_event(DOOR.serial_number) == closed
    assert [event.data["action"] for event in events] == (
        ["closed"] if stale else ["opened", "closed"]
    )


@pytest.mark.parametrize("reported", [False, True])
async def test_retry_after_failed_read_publishes_only_the_tracked_movement(
    history: tuple[MyQDataUpdateCoordinator, MagicMock],
    freezer: FrozenDateTimeFactory,
    events: list[Event],
    reported: bool,
) -> None:
    coordinator, client = history
    client.async_get_devices = AsyncMock(
        return_value=MyQDevices((replace(DOOR, door_state="closing"),))
    )
    opened = _opened()
    old = replace(
        opened, event_id="old", event_timestamp=opened.event_timestamp - timedelta(hours=5)
    )

    async def fail_during_poll(account: str, serials: set[str]) -> None:
        await coordinator.async_refresh()
        raise MyQApiError("history unavailable")

    client.async_get_device_history.side_effect = fail_during_poll
    coordinator.async_apply_door_push(_push())
    await coordinator.hass.async_block_till_done()
    client.async_get_device_history.side_effect = None
    client.async_get_device_history.return_value = (opened, old) if reported else (old,)
    freezer.tick(timedelta(minutes=3))
    await coordinator.async_refresh()
    await coordinator.hass.async_block_till_done()

    assert client.async_get_device_history.await_count == 2
    assert [event.data["event_id"] for event in events] == (["open-1"] if reported else [])
    assert coordinator.door_history.latest_event(DOOR.serial_number) == (
        opened if reported else None
    )


async def test_unexpected_history_error_is_reported_without_blocking_shutdown(
    history: tuple[MyQDataUpdateCoordinator, MagicMock],
) -> None:
    coordinator, client = history
    error = ValueError("unexpected history")
    client.async_get_device_history.side_effect = error
    loop = coordinator.hass.loop
    report = MagicMock()
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(report)
    try:
        coordinator.async_apply_door_push(_push())
        await coordinator.hass.async_block_till_done()
    finally:
        loop.set_exception_handler(previous_handler)
    report.assert_called_once()
    assert report.call_args.args[1]["exception"] is error

    with patch.object(coordinator.keypad_diagnostics, "async_shutdown") as shutdown:
        await coordinator.async_shutdown()
    shutdown.assert_awaited_once()


async def test_inventory_finishing_after_shutdown_does_not_read_history(
    history: tuple[MyQDataUpdateCoordinator, MagicMock],
) -> None:
    coordinator, client = history
    requested = asyncio.Event()
    respond = asyncio.Event()

    async def fetch() -> MyQDevices:
        requested.set()
        await respond.wait()
        return MyQDevices((replace(DOOR, door_state="open"),))

    client.async_get_devices = fetch
    refresh = coordinator.hass.async_create_task(coordinator.async_refresh())
    await requested.wait()
    await coordinator.async_shutdown()
    respond.set()
    await refresh
    await coordinator.hass.async_block_till_done()

    client.async_get_device_history.assert_not_awaited()


@pytest.mark.parametrize("forbidden", [False, True])
async def test_unload_or_authorization_failure_stops_retries(
    history: tuple[MyQDataUpdateCoordinator, MagicMock],
    freezer: FrozenDateTimeFactory,
    forbidden: bool,
) -> None:
    coordinator, client = history
    if forbidden:
        client.async_get_device_history.side_effect = MyQForbiddenError("denied")
    coordinator.async_apply_door_push(_push())
    await coordinator.hass.async_block_till_done()
    if not forbidden:
        await coordinator.async_shutdown()
    await _tick(coordinator.hass, freezer, 30)
    client.async_get_device_history.assert_awaited_once()


@pytest.mark.parametrize(
    ("actor", "source", "message"),
    [
        (None, None, "Closed"),
        (None, "wall_button", "Closed via wall button"),
        ("Wall button", "wall_button", "Closed by Wall button"),
    ],
)
def test_activity_only_shows_reported_details(
    actor: str | None, source: str | None, message: str
) -> None:
    event: Event = Event(
        EVENT_DEVICE_HISTORY, {"action": "closed", "actor_name": actor, "actor_source": source}
    )
    description = logbook._describe_history(LazyEventPartialState(async_event_to_row(event), {}))
    assert description["message"] == message


@pytest.fixture
def mock_recorder_before_hass(recorder_db_url: str) -> None:
    """Prepare the in-memory Recorder database before Home Assistant starts."""


async def _assert_activity(
    hass: HomeAssistant, event: Event, entity_id: str, device_id: str
) -> None:
    await async_recorder_block_till_done(hass)
    when = event.time_fired
    for entities, devices in [([entity_id], None), (None, [device_id])]:
        event_types = async_determine_event_types(hass, entities, devices)
        assert EVENT_DEVICE_HISTORY in event_types
        filtered: list[Event] = []
        event_forwarder_filtered(filtered.append, None, entities, devices)(event)
        processor = EventProcessor(hass, event_types, entities, devices, for_live_stream=True)
        entries = processor.humanify(async_event_to_row(e) for e in filtered)
        assert len(entries) == 1
        assert entries[0]["entity_id"] == entity_id
        assert entries[0]["name"] == DOOR.name
        assert entries[0]["message"] == "Opened by Alex via myQ"
        stored = EventProcessor(hass, event_types, entities, devices)
        rows = await hass.async_add_executor_job(
            stored.get_events, when - timedelta(minutes=1), when + timedelta(minutes=1)
        )
        assert [row["message"] for row in rows if row.get("domain") == DOMAIN] == [
            "Opened by Alex via myQ"
        ]


@pytest.mark.usefixtures("recorder_mock")
async def test_activity_and_restart_with_real_cover(
    hass: HomeAssistant,
    events: list[Event],
) -> None:
    hass.data["logbook"] = LogbookConfig({})
    await async_process_integration_platforms(hass, "logbook", _process_logbook_platform)
    entry = _entry()
    entry.add_to_hass(hass)
    client = MagicMock()
    client.async_read_opener_setting = AsyncMock(return_value=None)
    client.async_get_devices = AsyncMock(return_value=MyQDevices((DOOR,)))
    client.async_get_device_history = AsyncMock(return_value=(_opened(),))
    with patch("custom_components.myq.MyQClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        registry = er.async_get(hass)
        entity_id = registry.async_get_entity_id("cover", DOMAIN, DOOR.serial_number)
        assert entity_id
        registered = registry.async_get(entity_id)
        assert registered and registered.device_id
        client.async_get_device_history.assert_not_awaited()
        runtime = cast(MyQRuntimeData, entry.runtime_data)
        runtime.coordinator.async_apply_door_push(_push())
        await hass.async_block_till_done()
        assert len(events) == 1
        await _assert_activity(hass, events[0], entity_id, registered.device_id)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await async_mock_restore_state_shutdown_restart(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        restored = hass.states.get(entity_id)
        assert restored and restored.state == "closed"
        assert restored.attributes["last_actor"] == "Alex"
        assert restored.attributes["last_action"] == "opened"
        assert restored.attributes["last_action_source"] == "myq"
        assert restored.attributes["last_action_at"] == events[0].data["event_timestamp"]
        source_id = registry.async_get_entity_id("sensor", DOMAIN, "door-1_last_activation_source")
        assert source_id and hass.states.is_state(source_id, "myq_app")
        assert len(events) == 1
        client.async_get_device_history.assert_awaited_once()
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("field", ["account_id", "serial_number", "last_action_at", "last_action"])
def test_invalid_or_unrelated_saved_action_is_ignored(field: str) -> None:
    data = {
        "account_id": DOOR.account_id,
        "serial_number": DOOR.serial_number,
        "last_action": "opened",
        "last_action_at": dt_util.utcnow().isoformat(),
    }
    assert restored_event(DOOR, data)
    data[field] = "invalid"
    assert restored_event(DOOR, data) is None
