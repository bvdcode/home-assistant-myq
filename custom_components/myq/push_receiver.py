"""Receive myQ notifications addressed to this installation."""

import logging
from asyncio import Event
from base64 import urlsafe_b64encode
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from secrets import token_bytes
from typing import Final, Literal, TypedDict

from aiohttp import ClientSession, ClientTimeout
from firebase_messaging import FcmPushClient, FcmPushClientConfig, FcmRegisterConfig
from firebase_messaging.const import GCM_REGISTER_URL
from firebase_messaging.fcmregister import FcmRegister
from firebase_messaging.proto.mcs_pb2 import DataMessageStanza, LoginResponse
from google.protobuf.message import DecodeError, Message

type DoorState = Literal["open", "closed", "stopped"]

_LOGGER = logging.getLogger(__name__)
PUSH_SENDER_ID: Final = "251499575148"
_CHROME_VERSION: Final = "158.0.8127.36"
_REQUEST_TIMEOUT: Final = ClientTimeout(total=15)
_APP_ID_ALPHABET: Final = str.maketrans("0123456789abcdef", "abcdefghijklmnop")
_DOOR_STATES: Final[dict[str, DoorState]] = {
    "open": "open",
    "opened": "open",
    "dooropen": "open",
    "dooropened": "open",
    "door_open": "open",
    "door_opened": "open",
    "close": "closed",
    "closed": "closed",
    "doorclose": "closed",
    "doorclosed": "closed",
    "door_close": "closed",
    "door_closed": "closed",
    "stop": "stopped",
    "stopped": "stopped",
    "doorstop": "stopped",
    "doorstopped": "stopped",
    "door_stop": "stopped",
    "door_stopped": "stopped",
}
_DOOR_POSITION_MESSAGES: Final[dict[str, DoorState]] = {
    "garage door open": "open",
    "garage door opened": "open",
    "garage door closed": "closed",
    "garage door stopped": "stopped",
}
_DOOR_NAMED_ACTIONS: Final[dict[str, DoorState]] = {
    "just opened": "open",
    "just closed": "closed",
    "just stopped": "stopped",
    "opened": "open",
    "closed": "closed",
    "stopped": "stopped",
}


class ReceiverIdentity(TypedDict):
    """Stable identity and credentials of a single push receiver."""

    app_id: str
    instance_id: str
    android_id: str
    security_token: str


@dataclass(frozen=True, slots=True)
class DoorPushEvent:
    """A reported door position and the time its notification was sent."""

    serial_number: str
    account_id: str | None
    state: DoorState
    sent_at: float
    candidate_serials: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CallPushEvent:
    """An incoming video call from a specific camera."""

    serial_number: str
    account_id: str | None
    sent_at: float
    call_id: str | None
    event_id: str | None = None


type PushEvent = DoorPushEvent | CallPushEvent


def _normalize_door_state(value: str | None) -> DoorState | None:
    if not value:
        return None
    return _DOOR_STATES.get(value.strip().lower().replace(" ", "").replace("-", "_"))


def _consolidated_door_state(payload: Mapping[str, str]) -> DoorState | None:
    if device_event := payload.get("device_event", "").strip():
        return _normalize_door_state(device_event)

    raw_title = " ".join(payload.get("title", "").split()).lower()
    title = raw_title.rstrip(".!")
    alert = " ".join(payload.get("alert", "").split()).lower().rstrip(".!")
    positions: set[DoorState] = set()
    for text in (title, alert):
        if state := _DOOR_POSITION_MESSAGES.get(text):
            positions.add(state)
    if (
        raw_title
        and alert.startswith(prefix := f"{raw_title} ")
        and (state := _DOOR_NAMED_ACTIONS.get(alert.removeprefix(prefix)))
    ):
        positions.add(state)
    return positions.pop() if len(positions) == 1 else None


def _parse_push_event(payload: Mapping[str, str], sent_at: float) -> PushEvent | None:
    if (
        payload.get("type") == "call_received"
        or payload.get("notificationType") == "VoIPCallReceived"
    ):
        if not (serial := payload.get("serial_number")):
            return None
        return CallPushEvent(
            serial,
            payload.get("accountId"),
            sent_at,
            call_id=payload.get("callEventId"),
            event_id=payload.get("eventId"),
        )

    candidates = tuple(
        dict.fromkeys(
            serial
            for key in ("serial_number", "associated_serial_number", "MyQDeviceId")
            if (serial := payload.get(key))
        )
    )
    if not candidates:
        return None
    match payload.get("type"), payload.get("subType"), payload.get("notificationType", ""):
        case ("consolidated_event", _, _) | (_, _, "ConsolidatedEvent"):
            state = _consolidated_door_state(payload)
            if state is None:
                _LOGGER.debug(
                    "Ignored consolidated myQ notification: type=%.64r, notificationType=%.64r, "
                    "device_event=%.64r, call ID present=%s",
                    payload.get("type"),
                    payload.get("notificationType"),
                    payload.get("device_event"),
                    bool(payload.get("callEventId")),
                )
        case ("device", "deviceaction", notification_type):
            state = _normalize_door_state(notification_type)
        case _:
            return None
    if state is None:
        return None
    return DoorPushEvent(candidates[0], payload.get("accountId"), state, sent_at, candidates)


class PushReceiverError(Exception):
    """A push receiver could not be registered or connected."""


def _config() -> FcmRegisterConfig:
    return FcmRegisterConfig("", "", "", PUSH_SENDER_ID, chrome_version=_CHROME_VERSION)


async def async_create_identity(session: ClientSession) -> ReceiverIdentity:
    """Check in a fresh receiver and generate its application and instance IDs."""
    try:
        checkin: Mapping[str, object] | None = await FcmRegister(
            _config(), http_client_session=session
        ).gcm_check_in()
    except DecodeError as error:
        raise PushReceiverError("Google check-in returned an invalid response") from error
    if checkin is None:
        raise PushReceiverError("Google check-in failed")
    android_id = checkin.get("androidId")
    security_token = checkin.get("securityToken")
    if not isinstance(android_id, str) or not isinstance(security_token, str):
        raise PushReceiverError("Google check-in returned incomplete credentials")
    instance_id = bytearray(token_bytes(8))
    instance_id[0] = (instance_id[0] & 0x0F) | 0x70
    return ReceiverIdentity(
        app_id=token_bytes(16).hex().translate(_APP_ID_ALPHABET),
        instance_id=urlsafe_b64encode(instance_id).rstrip(b"=").decode("ascii"),
        android_id=android_id,
        security_token=security_token,
    )


async def async_get_push_token(session: ClientSession, identity: ReceiverIdentity) -> str:
    """Register this instance ID with Google for the myQ notification sender."""
    result = await _async_instance_request(session, identity, delete=False)
    if not result.startswith("token=") or not (token := result.removeprefix("token=")):
        raise PushReceiverError("Google did not issue a push token")
    return token


async def async_revoke_push_token(session: ClientSession, identity: ReceiverIdentity) -> None:
    """Revoke the Google registration for an account that was removed."""
    result = await _async_instance_request(session, identity, delete=True)
    if result.startswith("Error="):
        raise PushReceiverError("Google did not revoke the push registration")


async def _async_instance_request(
    session: ClientSession, identity: ReceiverIdentity, *, delete: bool
) -> str:
    data = {
        "app": identity["app_id"],
        "appid": identity["instance_id"],
        "device": identity["android_id"],
        "gmsv": _CHROME_VERSION.split(".", 1)[0],
        "scope": "GCM",
        "sender": PUSH_SENDER_ID,
        "X-scope": "GCM",
    }
    if delete:
        data.update({"delete": "true", "X-delete": "true"})
    async with session.post(
        GCM_REGISTER_URL,
        data=data,
        headers={
            "Authorization": f"AidLogin {identity['android_id']}:{identity['security_token']}",
        },
        timeout=_REQUEST_TIMEOUT,
        allow_redirects=False,
    ) as response:
        if response.status != 200:
            raise PushReceiverError(f"Google registration returned HTTP {response.status}")
        return (await response.text()).strip()


class MyQPushReceiver(FcmPushClient):
    """Handle data messages on the existing Google connection and ACK path."""

    def __init__(self, identity: ReceiverIdentity, on_event: Callable[[PushEvent], None]) -> None:
        super().__init__(
            self._unused_message_callback,
            _config(),
            credentials={
                "gcm": {
                    "android_id": identity["android_id"],
                    "security_token": identity["security_token"],
                },
            },
            config=FcmPushClientConfig(
                server_heartbeat_interval=300,
                client_heartbeat_interval=300,
                heartbeat_ack_timeout=30,
            ),
        )
        self._app_id = identity["app_id"]
        self._on_event = on_event
        self._connected = Event()

    async def async_wait_connected(self) -> None:
        """Wait for Google to acknowledge the listener's login."""
        await self._connected.wait()

    async def _handle_message(self, msg: Message) -> None:
        await super()._handle_message(msg)
        if isinstance(msg, LoginResponse) and self.is_started():
            self._connected.set()

    @staticmethod
    def _unused_message_callback(
        _data: Mapping[str, object], _message_id: str, _context: object
    ) -> None:
        pass

    def _handle_data_message(self, msg: DataMessageStanza) -> None:
        sender: object = getattr(msg, "from")
        if sender != PUSH_SENDER_ID or msg.category != self._app_id or msg.sent <= 0:
            return
        payload = {item.key: item.value for item in msg.app_data}
        if event := _parse_push_event(payload, msg.sent / 1000):
            self._on_event(event)
