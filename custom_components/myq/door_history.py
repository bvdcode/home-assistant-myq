"""Match recent myQ history to completed door movements."""

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from time import time

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from myqcloud import GarageDoor, MyQDeviceHistoryEvent

from .const import COMMAND_UPDATE_TIMEOUT

_RETRY_DELAYS = (5, 15)
_RETRY_WINDOW = sum(_RETRY_DELAYS)
_ACTIONS = {"open": "opened", "closed": "closed", "stopped": "stopped"}


def activation_source(
    door: GarageDoor,
    live: MyQDeviceHistoryEvent | None,
    restored: MyQDeviceHistoryEvent | None,
) -> str | None:
    """Use saved attribution only when discovery lacks a source and confirms the position."""
    source = live.actor_source if live is not None else None
    if source is None:
        if door.last_device_activation_source is not None:
            return door.last_device_activation_source
        if restored and door.door_state and restored.action == _ACTIONS.get(door.door_state):
            source = restored.actor_source
    if source is not None and source.casefold() == "myq app":
        return "myq_app"
    return source


def restored_event(door: GarageDoor, data: Mapping[str, object]) -> MyQDeviceHistoryEvent | None:
    """Read the last action only for the original door and account."""
    timestamp = data.get("last_action_at")
    action = data.get("last_action")
    if (
        data.get("account_id") != door.account_id
        or data.get("serial_number") != door.serial_number
        or not isinstance(timestamp, str)
        or not isinstance(action, str)
        or action not in _ACTIONS.values()
    ):
        return None
    try:
        at = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    if at.tzinfo is None:
        return None
    actor = data.get("last_actor")
    source = data.get("last_action_source")
    return MyQDeviceHistoryEvent(
        event_id=None,
        event_timestamp=at,
        event_type=None,
        device_event=action,
        device_name=door.name,
        device_type=None,
        device_serial_number=door.serial_number,
        actor_name=actor if isinstance(actor, str) else None,
        actor_source=source if isinstance(source, str) else None,
        actor_user_id=None,
    )


@dataclass(slots=True)
class _Movement:
    action: str
    earliest: float
    observed_at: float
    attempts: int = 0
    cancel: Callable[[], None] | None = None

    def matches(self, event: MyQDeviceHistoryEvent) -> bool:
        """A later movement can supersede the position that triggered the read."""
        timestamp = event.event_timestamp.timestamp()
        return timestamp > self.observed_at or (
            event.action == self.action and timestamp >= self.earliest
        )

    def since_first_movement(
        self, events: list[MyQDeviceHistoryEvent]
    ) -> list[MyQDeviceHistoryEvent]:
        """Include the first observed action and all later entries in an ordered batch."""
        for index in range(len(events) - 1, -1, -1):
            event = events[index]
            if event.event_timestamp.timestamp() <= self.observed_at and self.matches(event):
                return events[index:]
        return [event for event in events if event.event_timestamp.timestamp() > self.observed_at]


class HistoryFollowUp:
    """Bound history reads when the position arrives before the corresponding action."""

    def __init__(self, hass: HomeAssistant, refresh: Callable[[Collection[str]], None]) -> None:
        self._hass = hass
        self._refresh = refresh
        self._started_at = time()
        self._movements: dict[str, _Movement] = {}
        self._first_unreported: dict[str, _Movement] = {}

    def is_duplicate(self, serial: str, state: str, sent_at: float) -> bool:
        """Share the current history check across repeated position notifications."""
        previous = self._movements.get(serial)
        return (
            previous is not None
            and previous.action == _ACTIONS.get(state)
            and abs(sent_at - previous.observed_at) <= _RETRY_WINDOW
        )

    def expect(
        self, serial: str, state: str | None, observed_at: float, *, poll_since: float | None = None
    ) -> bool:
        """Allow for myQ timestamping the command before motion completes."""
        self._cancel(serial)
        if not state or not (action := _ACTIONS.get(state)):
            return False
        since = poll_since if poll_since is not None else observed_at
        movement = _Movement(action, since - COMMAND_UPDATE_TIMEOUT.total_seconds(), observed_at)
        self._movements[serial] = movement
        self._first_unreported.setdefault(serial, movement)
        return True

    def _cancel(self, serial: str) -> None:
        movement = self._movements.pop(serial, None)
        if movement and movement.cancel:
            movement.cancel()
            movement.cancel = None

    def discard(self, serial: str) -> None:
        """Forget a removed door or an account that no longer permits history reads."""
        self._cancel(serial)
        self._first_unreported.pop(serial, None)

    def clear(self) -> None:
        """Cancel outstanding checks on unload."""
        for serial in tuple(self._movements):
            self._cancel(serial)
        self._first_unreported.clear()

    def latest(self, serial: str) -> _Movement | None:
        """Identify the movement that initiated a history request."""
        return self._movements.get(serial)

    def select(
        self,
        serial: str,
        movement: _Movement | None,
        events: list[MyQDeviceHistoryEvent],
        *,
        live: MyQDeviceHistoryEvent | None,
        restored: MyQDeviceHistoryEvent | None,
    ) -> list[MyQDeviceHistoryEvent]:
        """Publish late entries independently of retries for the latest movement."""
        if live is not None:
            events = [event for event in events if event.event_timestamp > live.event_timestamp]
        elif restored is not None:
            events = [
                event
                for event in events
                if event.event_timestamp.timestamp() >= self._started_at
                and event.event_timestamp > restored.event_timestamp
            ]
        events.sort(key=lambda event: event.event_timestamp)
        matched = movement is not None and bool(events) and movement.matches(events[-1])
        if (
            not matched
            and movement is not None
            and self.latest(serial) is movement
            and movement.attempts < len(_RETRY_DELAYS)
        ):
            self._retry(serial, movement)
        if live is None:
            events = self._initial_events(serial, events, matched)
        if events:
            self._first_unreported.pop(serial, None)
        return events

    def _initial_events(
        self, serial: str, events: list[MyQDeviceHistoryEvent], matched: bool
    ) -> list[MyQDeviceHistoryEvent]:
        first = self._first_unreported.get(serial)
        if first and first is not self.latest(serial):
            delayed = first.since_first_movement(events)
            if delayed:
                return delayed
        if not matched:
            return []
        return events[-1:]

    def _retry(self, serial: str, movement: _Movement) -> None:
        @callback
        def refresh(_now: datetime) -> None:
            movement.cancel = None
            self._refresh((serial,))

        delay = _RETRY_DELAYS[movement.attempts]
        movement.attempts += 1
        movement.cancel = async_call_later(self._hass, delay, refresh)
