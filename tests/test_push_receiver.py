from unittest.mock import MagicMock, patch

import pytest
from firebase_messaging.proto.mcs_pb2 import DataMessageStanza
from google.protobuf.message import DecodeError

from custom_components.myq.push_receiver import (
    PUSH_SENDER_ID,
    DoorPushEvent,
    MyQPushReceiver,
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
    received: list[DoorPushEvent] = []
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


def test_push_receiver_parses_consolidated_and_hybrid_door_events() -> None:
    received: list[DoorPushEvent] = []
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
