"""Fetch, retain and publish door history independently of device polling."""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping
from datetime import timedelta
from time import monotonic, time

from aiohttp import ClientError
from homeassistant.const import ATTR_DEVICE_ID, ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from myqcloud import (
    GarageDoor,
    MyQApiError,
    MyQAuthenticationError,
    MyQDeviceHistoryEvent,
    MyQRateLimitError,
)
from myqcloud.exceptions import MyQForbiddenError
from myqcloud.push_receiver import DoorPushEvent

from .const import (
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    EVENT_DEVICE_HISTORY,
    MAX_UPDATE_RETRY_INTERVAL,
)
from .door_history import HistoryFollowUp, activation_source

_LOGGER = logging.getLogger(__name__)


class DoorHistoryUpdater:
    """Own the latest door events, their refresh task and the retries of each account."""

    def __init__(
        self,
        hass: HomeAssistant,
        doors: Callable[[], Mapping[str, GarageDoor]],
        read_history: Callable[[str, set[str]], Awaitable[Collection[MyQDeviceHistoryEvent]]],
        on_change: Callable[[], None],
    ) -> None:
        self._hass = hass
        self._doors = doors
        self._read_history = read_history
        self._on_change = on_change
        self._latest: dict[str, MyQDeviceHistoryEvent] = {}
        self._restored: dict[str, MyQDeviceHistoryEvent] = {}
        self._follow_up = HistoryFollowUp(hass, self._schedule_refresh)
        self._pending_serials: set[str] = set()
        self._retry_at: dict[str, float] = {}
        self._retry_intervals: dict[str, timedelta] = {}
        self._refresh_task: asyncio.Task[None] | None = None
        self._closed = False

    def latest_event(self, serial: str) -> MyQDeviceHistoryEvent | None:
        """Return the latest history event retained for a door."""
        return self._latest.get(serial) or self._restored.get(serial)

    def last_activation_source(self, serial: str) -> str | None:
        """Return the latest source reported by history or device discovery."""
        door = self._doors().get(serial)
        if door is None:
            return None
        return activation_source(door, self._latest.get(serial), self._restored.get(serial))

    @callback
    def async_restore(self, serial: str, event: MyQDeviceHistoryEvent) -> None:
        """Restore display attributes separately from this session's published events."""
        if serial not in self._latest:
            self._restored[serial] = event
            self._on_change()

    @callback
    def async_track_pushes(self, pushes: Mapping[str, DoorPushEvent]) -> None:
        """Request the history of movements reported by notifications."""
        for serial, push in pushes.items():
            if not self._follow_up.is_duplicate(serial, push.state, push.sent_at):
                self._expect(serial, push.state, push.sent_at)
        self._schedule_refresh(())

    @callback
    def async_track_inventory(
        self,
        doors: Mapping[str, GarageDoor],
        previous_doors: Mapping[str, GarageDoor],
        previous_requests: Mapping[str, float],
        pushes: Mapping[str, DoorPushEvent],
    ) -> None:
        """Request the history of movements found by polling and forget removed doors."""
        observed_at = time()
        for serial, previous in previous_doors.items():
            door = doors.get(serial)
            if door is None or door.account_id != previous.account_id:
                self._discard(serial)
            elif serial not in pushes and previous.door_state != door.door_state:
                self._expect(
                    serial, door.door_state, observed_at, previous_requests.get(door.account_id)
                )
        self.async_track_pushes(pushes)

    async def async_shutdown(self) -> None:
        """Cancel scheduled checks and wait for the running refresh to stop."""
        self._closed = True
        self._follow_up.clear()
        if self._refresh_task is not None:
            self._refresh_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._refresh_task
            self._refresh_task = None

    def _discard(self, serial: str) -> None:
        self._follow_up.discard(serial)
        self._pending_serials.discard(serial)
        self._latest.pop(serial, None)
        self._restored.pop(serial, None)

    def _expect(
        self, serial: str, state: str | None, observed_at: float, since: float | None = None
    ) -> None:
        if self._follow_up.expect(serial, state, observed_at, poll_since=since):
            self._pending_serials.add(serial)
        else:
            self._pending_serials.discard(serial)

    def _schedule_refresh(self, serials: Collection[str]) -> None:
        self._pending_serials.update(serials)
        if self._closed or not self._due_serials_by_account():
            return
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = self._hass.async_create_task(
                self._async_refresh(), eager_start=False
            )

    def _due_serials_by_account(self) -> dict[str, set[str]]:
        now = monotonic()
        return {
            account_id: serials
            for account_id, serials in self._pending_serials_by_account().items()
            if self._retry_at.get(account_id, 0.0) <= now
        }

    def _pending_serials_by_account(self) -> dict[str, set[str]]:
        doors = self._doors()
        serials_by_account: dict[str, set[str]] = {}
        for serial in self._pending_serials:
            door = doors.get(serial)
            if door is not None:
                serials_by_account.setdefault(door.account_id, set()).add(serial)
        return serials_by_account

    async def _async_refresh(self) -> None:
        try:
            await self._async_publish_due()
        finally:
            self._refresh_task = None
        if self._pending_serials:
            self._schedule_refresh(())

    async def _async_publish_due(self) -> None:
        await asyncio.sleep(0)
        serials_by_account = self._due_serials_by_account()
        movements = {
            serial: self._follow_up.latest(serial)
            for serials in serials_by_account.values()
            for serial in serials
        }
        self._pending_serials.difference_update(movements)
        histories = await self._async_fetch(serials_by_account)
        new_events: list[tuple[str, MyQDeviceHistoryEvent]] = []
        for serial, events in histories.items():
            events = self._follow_up.select(
                serial,
                movements[serial],
                events,
                live=self._latest.get(serial),
                restored=self._restored.get(serial),
            )
            if not events:
                continue
            self._restored.pop(serial, None)
            self._latest[serial] = events[-1]
            new_events.extend((serial, event) for event in events)
        if new_events:
            self._on_change()
        for serial, event in new_events:
            self._fire_event(serial, event)

    async def _async_fetch(
        self, serials_by_account: Mapping[str, set[str]]
    ) -> dict[str, list[MyQDeviceHistoryEvent]]:
        history_groups = await asyncio.gather(
            *(
                self._read_history(account_id, account_serials)
                for account_id, account_serials in serials_by_account.items()
            ),
            return_exceptions=True,
        )
        doors = self._doors()
        histories: dict[str, list[MyQDeviceHistoryEvent]] = {}
        for account_id, history_group in zip(serials_by_account, history_groups, strict=True):
            serials = {
                serial
                for serial in serials_by_account[account_id]
                if (door := doors.get(serial)) and door.account_id == account_id
            }
            if isinstance(history_group, BaseException):
                if isinstance(history_group, asyncio.CancelledError):
                    raise history_group
                self._handle_error(account_id, serials, history_group)
                continue
            self._retry_at.pop(account_id, None)
            self._retry_intervals.pop(account_id, None)
            histories.update({serial: [] for serial in serials})
            for event in history_group:
                if (
                    (serial_number := event.device_serial_number) is not None
                    and serial_number in serials
                    and event.action is not None
                ):
                    histories[serial_number].append(event)
        return histories

    def _handle_error(self, account_id: str, serials: set[str], error: BaseException) -> None:
        if isinstance(error, (MyQAuthenticationError, MyQForbiddenError)):
            _LOGGER.debug("Unable to refresh myQ device history: %s", error)
            for serial in serials - self._pending_serials:
                self._follow_up.discard(serial)
            self._retry_at.pop(account_id, None)
            self._retry_intervals.pop(account_id, None)
            return
        if not isinstance(error, (ClientError, MyQApiError, TimeoutError)):
            raise error

        interval = self._retry_intervals.get(account_id, DEFAULT_UPDATE_INTERVAL)
        retry_after = interval.total_seconds()
        if isinstance(error, MyQRateLimitError):
            retry_after = max(retry_after, error.retry_after)
        retry_after = min(retry_after, MAX_UPDATE_RETRY_INTERVAL.total_seconds())
        self._retry_at[account_id] = monotonic() + retry_after
        self._retry_intervals[account_id] = min(
            timedelta(seconds=retry_after * 2), MAX_UPDATE_RETRY_INTERVAL
        )
        self._pending_serials.update(serials)
        _LOGGER.debug("Unable to refresh myQ device history: %s", error)

    def _fire_event(self, serial: str, event: MyQDeviceHistoryEvent) -> None:
        door = self._doors().get(serial)
        if door is None:
            return
        device_name = event.device_name
        if device_name is None:
            device_name = door.name
        registry = er.async_get(self._hass)
        target: dict[str, str] = {}
        if entity_id := registry.async_get_entity_id("cover", DOMAIN, serial):
            target[ATTR_ENTITY_ID] = entity_id
            if (entry := registry.async_get(entity_id)) and entry.device_id:
                target[ATTR_DEVICE_ID] = entry.device_id
        self._hass.bus.async_fire(
            EVENT_DEVICE_HISTORY,
            {
                **target,
                "account_id": door.account_id,
                "device_serial_number": serial,
                "device_name": device_name,
                "event_id": event.event_id,
                "event_timestamp": event.event_timestamp.isoformat(),
                "event_type": event.event_type,
                "device_event": event.device_event,
                "action": event.action,
                "actor_name": event.actor_name,
                "actor_source": event.actor_source,
                "actor_user_id": event.actor_user_id,
            },
        )
