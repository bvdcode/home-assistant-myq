"""Exercise Video Keypad pushes through the Home Assistant event platform."""

from dataclasses import replace
from datetime import timedelta
from time import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myq._vendor.myqcloud import MyQCamera, MyQDevices
from custom_components.myq._vendor.myqcloud.push_receiver import MyQPushReceiver
from custom_components.myq.const import DOMAIN

from .push import IDENTITY, make_message
from .test_init import DOOR, _entry

KEYPAD = MyQCamera(
    "TC-0007-20000001", True, "vkp-camera", "Entrance", account_ids=frozenset({DOOR.account_id})
)
CALL_SOURCE = {
    "type": "call_received",
    "serial_number": KEYPAD.serial_number,
    "accountId": DOOR.account_id,
}
CALL = {**CALL_SOURCE, "callEventId": "call-1"}


async def _setup_devices(
    hass: HomeAssistant, entry: MockConfigEntry, inventory: MyQDevices
) -> MagicMock:
    entry.add_to_hass(hass)
    client = MagicMock()
    client.async_get_devices = AsyncMock(return_value=inventory)
    client.async_read_opener_setting = AsyncMock(return_value=None)
    with patch("custom_components.myq.MyQClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return client


@pytest.mark.parametrize("attached", [False, True])
async def test_doorbell_rings_only_for_its_keypad(
    hass: HomeAssistant,
    mock_push_subscription: MagicMock,
    freezer: FrozenDateTimeFactory,
    attached: bool,
) -> None:
    entry = _entry(disable_polling=True)
    other = replace(KEYPAD, serial_number="TC-0007-20000002", name="Side")
    doors = (replace(DOOR, camera=KEYPAD),) if attached else ()
    client = await _setup_devices(hass, entry, MyQDevices(doors, (KEYPAD, other)))

    mock_push_subscription.assert_called_once()
    receiver = MyQPushReceiver(IDENTITY, mock_push_subscription.call_args.args[-1])
    registry = er.async_get(hass)
    serial = DOOR.serial_number if attached else KEYPAD.serial_number
    camera_id = registry.async_get_entity_id("camera", DOMAIN, f"{serial}_camera")
    event_id = registry.async_get_entity_id(
        "event", DOMAIN, f"{KEYPAD.serial_number}_keypad_doorbell"
    )
    other_id = registry.async_get_entity_id(
        "event", DOMAIN, f"{other.serial_number}_keypad_doorbell"
    )
    assert camera_id and event_id and other_id
    camera = registry.async_get(camera_id)
    doorbell = registry.async_get(event_id)
    assert camera and doorbell and camera.device_id == doorbell.device_id
    assert hass.states.is_state(event_id, STATE_UNKNOWN)

    sent = int(time() * 1000)
    for fields, when in [
        (CALL, sent - 60_000),
        ({**CALL, "accountId": "another-account"}, sent),
        ({**CALL, "serial_number": DOOR.serial_number}, sent),
        ({"type": "camera_motion_detected", "serial_number": KEYPAD.serial_number}, sent),
    ]:
        receiver._handle_data_message(make_message(fields, when))
    await hass.async_block_till_done()
    assert hass.states.is_state(event_id, STATE_UNKNOWN)

    receiver._handle_data_message(make_message(CALL, sent))
    await hass.async_block_till_done()
    first = hass.states.get(event_id)
    assert first and first.state != STATE_UNKNOWN
    assert first.attributes["device_class"] == "doorbell"
    assert first.attributes["event_type"] == "ring"
    assert first.attributes["event_types"] == ["ring"]
    assert hass.states.is_state(other_id, STATE_UNKNOWN)

    freezer.tick(timedelta(seconds=1))
    receiver._handle_data_message(make_message(CALL, sent))
    receiver._handle_data_message(
        make_message({**CALL, "notificationType": "VoIPCallReceived"}, sent + 500)
    )
    await hass.async_block_till_done()
    assert hass.states.is_state(event_id, first.state)
    receiver._handle_data_message(make_message({**CALL, "callEventId": "call-2"}, sent + 1000))
    await hass.async_block_till_done()
    assert not hass.states.is_state(event_id, first.state)
    assert hass.states.is_state(other_id, STATE_UNKNOWN)
    if attached:
        assert entry.runtime_data.coordinator.data[DOOR.serial_number].door_state == "closed"
    client.async_get_devices.assert_awaited_once()
    client.async_get_keypad_power.assert_not_called()
    client.async_prepare_keypad.assert_not_called()
    client.async_get_camera_image.assert_not_called()

    client.async_get_devices.return_value = MyQDevices(cameras=(other,))
    await entry.runtime_data.coordinator.async_refresh()
    assert hass.states.is_state(event_id, STATE_UNAVAILABLE)
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("second", "offset_ms", "should_ring"),
    [
        pytest.param(
            {"accountId": "shared-account", "callEventId": "call-2"},
            1000,
            True,
            id="shared-keypad-attached-to-opener",
        ),
        pytest.param({"callEventId": "call-2"}, -10_000, True, id="out-of-order-calls"),
        pytest.param({"eventId": "notification-2"}, 0, True, id="same-time-different-ids"),
        pytest.param({"eventId": "notification-1"}, 1000, False, id="retry-with-only-event-id"),
        pytest.param({"callEventId": "call-1"}, 1000, False, id="retry-with-only-call-id"),
        pytest.param({"eventId": "call-1"}, 1000, True, id="ids-have-separate-namespaces"),
        pytest.param({"eventId": "notification-2"}, -60_000, False, id="expired-call"),
        pytest.param({}, 0, False, id="repeat-without-ids"),
        pytest.param({}, 1000, True, id="new-call-without-ids"),
    ],
)
async def test_shared_keypad_call_delivery(
    hass: HomeAssistant,
    mock_push_subscription: MagicMock,
    freezer: FrozenDateTimeFactory,
    second: dict[str, str],
    offset_ms: int,
    should_ring: bool,
) -> None:
    entry = _entry(disable_polling=True)
    shared = replace(KEYPAD, account_ids=KEYPAD.account_ids | {"shared-account"})
    inventory = MyQDevices(doors=(replace(DOOR, camera=KEYPAD),), cameras=(shared,))
    client = await _setup_devices(hass, entry, inventory)

    receiver = MyQPushReceiver(IDENTITY, mock_push_subscription.call_args.args[-1])
    entity_id = er.async_get(hass).async_get_entity_id(
        "event", DOMAIN, f"{KEYPAD.serial_number}_keypad_doorbell"
    )
    assert entity_id
    sent = int(time() * 1000)
    receiver._handle_data_message(make_message({**CALL, "eventId": "notification-1"}, sent))
    await hass.async_block_till_done()
    first = hass.states.get(entity_id)
    assert first and first.attributes["event_type"] == "ring"
    freezer.tick(timedelta(seconds=1))
    receiver._handle_data_message(make_message({**CALL_SOURCE, **second}, sent + offset_ms))
    await hass.async_block_till_done()
    current = hass.states.get(entity_id)
    assert current and current.attributes["event_type"] == "ring"
    assert (current.state != first.state) is should_ring
    client.async_get_devices.assert_awaited_once()
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_regular_camera_has_no_doorbell_or_push_subscription(
    hass: HomeAssistant, mock_push_subscription: MagicMock
) -> None:
    entry = _entry()
    await _setup_devices(hass, entry, MyQDevices(cameras=(MyQCamera("camera-1"),)))
    assert not hass.states.async_entity_ids("event")
    mock_push_subscription.assert_not_called()
    assert await hass.config_entries.async_unload(entry.entry_id)
