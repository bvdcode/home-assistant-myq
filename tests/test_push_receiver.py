import logging
from unittest.mock import MagicMock, patch

import pytest
from firebase_messaging.proto.mcs_pb2 import DataMessageStanza
from google.protobuf.message import DecodeError

from custom_components.myq.push_receiver import (
    PUSH_SENDER_ID,
    CallPushEvent,
    DoorPushEvent,
    MyQPushReceiver,
    PushEvent,
    PushReceiverError,
    ReceiverIdentity,
    async_create_identity,
)


async def test_invalid_google_checkin_can_be_retried() -> None:
    with (
        patch(
            "custom_components.myq.push_receiver.FcmRegister.gcm_check_in", side_effect=DecodeError
        ),
        pytest.raises(PushReceiverError, match="invalid response"),
    ):
        await async_create_identity(MagicMock())


IDENTITY = ReceiverIdentity(
    app_id="abcdefghijklabcdefghijklabcdefgh",
    instance_id="YQgNfw6Pm7Y",
    android_id="123",
    security_token="456",
)


def test_push_receiver_routes_only_its_own_garage_events() -> None:
    received: list[PushEvent] = []
    receiver = MyQPushReceiver(IDENTITY, received.append)
    message = DataMessageStanza(category=IDENTITY["app_id"], sent=1796150000000)
    fields = {
        "type": "device",
        "subType": "deviceaction",
        "notificationType": "Open",
        "serial_number": "door-1",
        "accountId": "account-1",
    }
    for key, value in fields.items():
        message.app_data.add(key=key, value=value)

    setattr(message, "from", "another-sender")
    receiver._handle_data_message(message)
    setattr(message, "from", PUSH_SENDER_ID)
    message.category = "another-receiver"
    receiver._handle_data_message(message)
    assert not received

    message.category = IDENTITY["app_id"]
    receiver._handle_data_message(message)
    assert received == [DoorPushEvent("door-1", "account-1", "open", 1796150000, ("door-1",))]


def _make_message(fields: dict[str, str], sent: int = 1796150000000) -> DataMessageStanza:
    message = DataMessageStanza(category=IDENTITY["app_id"], sent=sent)
    setattr(message, "from", PUSH_SENDER_ID)
    for key, value in fields.items():
        message.app_data.add(key=key, value=value)
    return message


@pytest.mark.parametrize(
    "fields",
    [
        {"type": "call_received", "callEventId": "call-1", "eventId": "notification-1"},
        {"notificationType": "VoIPCallReceived", "eventId": "call-1"},
    ],
)
def test_call_uses_the_camera_serial_and_never_moves_the_door(fields: dict[str, str]) -> None:
    received: list[PushEvent] = []
    receiver = MyQPushReceiver(IDENTITY, received.append)
    message = _make_message(
        {
            "serial_number": "keypad-1",
            "associated_serial_number": "door-1",
            "accountId": "account-1",
            "notificationType": "ConsolidatedEvent",
            "title": "Garage Door Opened",
            **fields,
        }
    )
    receiver._handle_data_message(message)
    assert received == [
        CallPushEvent(
            "keypad-1", "account-1", 1796150000, fields.get("callEventId"), fields.get("eventId")
        )
    ]


@pytest.mark.parametrize(
    "fields",
    [
        {"type": "call_received", "associated_serial_number": "door-1"},
        {"type": "camera_motion_detected", "serial_number": "keypad-1"},
        {
            "type": "consolidated_event",
            "device_event": "MotionDetected",
            "serial_number": "keypad-1",
        },
        {"type": "device", "serial_number": "keypad-1", "alert": "Call button pressed"},
    ],
)
def test_call_requires_an_explicit_incoming_call_and_source(fields: dict[str, str]) -> None:
    received: list[PushEvent] = []
    receiver = MyQPushReceiver(IDENTITY, received.append)
    receiver._handle_data_message(_make_message({**fields, "callEventId": "call-1"}))
    assert not received


def test_ignored_consolidated_push_logs_only_event_labels(caplog: pytest.LogCaptureFixture) -> None:
    receiver = MyQPushReceiver(IDENTITY, MagicMock())
    message = _make_message(
        {
            "type": "consolidated_event",
            "notificationType": "ConsolidatedEvent",
            "device_event": "Unrecognized",
            "serial_number": "private-serial",
            "accountId": "private-account",
            "callEventId": "private-call",
            "title": "private-title",
            "alert": "private-notification",
        }
    )
    with caplog.at_level(logging.DEBUG, logger="custom_components.myq.push_receiver"):
        receiver._handle_data_message(message)
    assert "device_event='Unrecognized'" in caplog.text
    assert "call ID present=True" in caplog.text
    assert "private-" not in caplog.text


def test_push_receiver_parses_consolidated_and_hybrid_door_events() -> None:
    received: list[PushEvent] = []
    receiver = MyQPushReceiver(IDENTITY, received.append)

    receiver._handle_data_message(
        _make_message(
            {
                "type": "consolidated_event",
                "device_event": "Closed",
                "serial_number": "camera-1",
                "associated_serial_number": "door-1",
                "accountId": "account-1",
            },
            sent=1796150001000,
        )
    )
    receiver._handle_data_message(
        _make_message(
            {
                "type": "device",
                "subType": "deviceaction",
                "notificationType": "ConsolidatedEvent",
                "device_event": "",
                "title": "Garage Door Opened",
                "serial_number": "camera-1",
                "associated_serial_number": "door-1",
                "accountId": "account-1",
            },
            sent=1796150002000,
        )
    )
    receiver._handle_data_message(
        _make_message(
            {
                "type": "consolidated_event",
                "device_event": "",
                "title": "Motion detected",
                "alert": "Person detected at driveway",
                "serial_number": "camera-1",
                "associated_serial_number": "door-1",
                "accountId": "account-1",
            },
            sent=1796150003000,
        )
    )

    assert received == [
        DoorPushEvent("camera-1", "account-1", "closed", 1796150001, ("camera-1", "door-1")),
        DoorPushEvent("camera-1", "account-1", "open", 1796150002, ("camera-1", "door-1")),
    ]


@pytest.mark.parametrize(
    ("event", "title", "alert", "expected"),
    [
        ("MotionDetected", "Garage Door Opened", "Open the app", None),
        ("Closed", "Garage Door Opened", "", "closed"),
        ("", "Motion detected", "Open the app to view the recording", None),
        ("", "Garage Door Closed", "Open the app for details", "closed"),
        (None, "", "Garage Door Opened.", "open"),
        (None, "", "Garage Door Closed!", "closed"),
        (None, "Garage Door Close!", "Open the app", None),
        (None, "Garage Door Closed?", "", None),
        (None, "Garage Door Opened", "Garage Door Closed", None),
        ("", "Main Garage", "Main Garage just opened", "open"),
        ("", "Main Garage", "Main Garage just closed.", "closed"),
        ("", "Main Garage", "Main Garage just stopped!", "stopped"),
        ("", "Main Garage", "Main Garage opened", "open"),
        ("", "Main  Garage", "Main Garage  just opened", "open"),
        ("", "Main Garage", "Main Garage close!", None),
        ("", "Main Garage", "Main Garage closed?", None),
        ("", "Main Garage", "Open the app to view Main Garage", None),
        ("", "Motion detected", "Someone just opened the door", None),
        ("", "", "Motion detected. Someone just opened.", None),
    ],
)
def test_consolidated_push_requires_an_unambiguous_position(
    event: str | None, title: str, alert: str, expected: str | None
) -> None:
    received: list[PushEvent] = []
    receiver = MyQPushReceiver(IDENTITY, received.append)
    fields = {
        "type": "consolidated_event",
        "serial_number": "door-1",
        "title": title,
        "alert": alert,
    }
    if event is not None:
        fields["device_event"] = event

    receiver._handle_data_message(_make_message(fields))

    assert len(received) == (0 if expected is None else 1)
    if expected is not None:
        assert isinstance(received[0], DoorPushEvent)
        assert received[0].state == expected


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"type": "device", "subType": "deviceaction", "notificationType": "DoorClosed"}, "closed"),
        ({"type": "consolidated_event", "device_event": "Door_Closed"}, "closed"),
        ({"notificationType": "ConsolidatedEvent", "device_event": "Closed"}, "closed"),
        ({"notificationType": "ConsolidatedEvent", "device_event": "Door-Stopped"}, "stopped"),
    ],
)
def test_push_preserves_structured_position_events(fields: dict[str, str], expected: str) -> None:
    received: list[PushEvent] = []
    receiver = MyQPushReceiver(IDENTITY, received.append)
    receiver._handle_data_message(_make_message({**fields, "serial_number": "door-1"}))

    assert len(received) == 1
    assert isinstance(received[0], DoorPushEvent)
    assert received[0].state == expected
