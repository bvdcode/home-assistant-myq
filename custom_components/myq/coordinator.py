import asyncio
import contextlib
import logging
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import timedelta
from time import monotonic
from typing import Literal, assert_never

from aiohttp import ClientError
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.signal_type import SignalType
from myqcloud import (
    GarageDoor,
    KeypadDevice,
    MyQApiError,
    MyQAuthenticationError,
    MyQCamera,
    MyQClient,
    MyQDeviceHistoryEvent,
    MyQDevices,
    MyQLight,
    MyQRateLimitError,
)
from myqcloud.exceptions import MyQForbiddenError
from myqcloud.push_receiver import CallPushEvent, DoorPushEvent, PushEvent

from .const import (
    COMMAND_UPDATE_INITIAL_INTERVAL,
    COMMAND_UPDATE_INTERVAL,
    COMMAND_UPDATE_MIN_DURATION,
    COMMAND_UPDATE_TIMEOUT,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    EVENT_DEVICE_HISTORY,
    MAX_UPDATE_RETRY_INTERVAL,
)
from .keypad_diagnostics import KeypadDiagnostics
from .runtime import MyQConfigEntry, MyQCoordinatorData

_LOGGER = logging.getLogger(__name__)


def _match_push_serial(event: DoorPushEvent, doors: Mapping[str, GarageDoor]) -> str | None:
    candidates = event.candidate_serials or (event.serial_number,)
    matches = {
        serial
        for serial in candidates
        if (door := doors.get(serial)) is not None
        and (not event.account_id or door.account_id == event.account_id)
    }
    return matches.pop() if len(matches) == 1 else None


@dataclass(slots=True)
class _PendingCommand:
    target_state: Literal["open", "closed", "on", "off"]
    started_at: float
    motion: Literal["opening", "closing"] | None = None
    interval: timedelta = COMMAND_UPDATE_INITIAL_INTERVAL


class MyQDataUpdateCoordinator(DataUpdateCoordinator[MyQCoordinatorData]):
    """Share device discovery and bounded command-follow-up polling across entities."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: MyQConfigEntry,
        client: MyQClient,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=DEFAULT_UPDATE_INTERVAL,
        )
        self.client = client
        self.cameras: dict[str, MyQCamera] = {}
        self._camera_models: dict[str, str] = {}
        self.keypad_devices: dict[str, KeypadDevice] = {}
        self.lights: dict[str, MyQLight] = {}
        self._pending_commands: dict[str, _PendingCommand] = {}
        self._failure_retry_interval = DEFAULT_UPDATE_INTERVAL
        self._inventory_requested_at: Mapping[str, float] = {}
        self._door_push_events: dict[str, DoorPushEvent] = {}
        self._history_by_serial: dict[str, MyQDeviceHistoryEvent] = {}
        self._history_pending_serials: set[str] = set()
        self._history_retry_at: dict[str, float] = {}
        self._history_retry_intervals: dict[str, timedelta] = {}
        self._history_refresh_task: asyncio.Task[None] | None = None
        self._inventory_in_progress = False
        self._push_available_doors: set[str] = set()
        self._inventory_listeners: set[Callable[[], None]] = set()

        self.keypad_diagnostics = KeypadDiagnostics(
            hass,
            entry.entry_id,
            lambda: self.keypads,
            client.async_get_keypad_power,
            self.async_update_listeners,
        )

    @property
    def keypads(self) -> tuple[MyQCamera, ...]:
        """Return independently discovered Video Keypads."""
        return tuple(camera for camera in self.cameras.values() if camera.is_video_keypad)

    def call_signal(self, serial: str) -> SignalType[CallPushEvent]:
        """Address a call to one keypad in this config entry."""
        return SignalType(f"{self.name}_{serial}_call")

    @callback
    def async_add_inventory_listener(
        self, update_callback: Callable[[], None]
    ) -> Callable[[], None]:
        """Run a callback after an inventory refresh without starting polling."""
        self._inventory_listeners.add(update_callback)

        def remove_listener() -> None:
            self._inventory_listeners.discard(update_callback)

        return remove_listener

    @callback
    def async_apply_push(self, event: PushEvent) -> None:
        """Route position updates and incoming calls independently."""
        if isinstance(event, DoorPushEvent):
            self.async_apply_door_push(event)
            return
        keypad = self.keypad_devices.get(event.serial_number)
        if keypad is None or (event.account_id and event.account_id not in keypad.account_ids):
            return
        async_dispatcher_send(self.hass, self.call_signal(event.serial_number), event)

    async def async_shutdown(self) -> None:
        """Release keypad diagnostics and scheduled device updates."""
        if self._history_refresh_task is not None:
            self._history_refresh_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._history_refresh_task
            self._history_refresh_task = None
        self._inventory_listeners.clear()
        await self.keypad_diagnostics.async_shutdown()
        await super().async_shutdown()

    def history_event(self, serial_number: str) -> MyQDeviceHistoryEvent | None:
        """Return the latest history event retained for a door."""
        return self._history_by_serial.get(serial_number)

    def last_activation_source(self, serial_number: str) -> str | None:
        """Return the latest source reported by history or device discovery."""
        history = self._history_by_serial.get(serial_number)
        if history is not None and (source := history.actor_source) is not None:
            if source.casefold() == "myq app":
                return "myq_app"
            return source
        door = self.data.get(serial_number)
        if door is None:
            return None
        return door.last_device_activation_source

    @callback
    def _async_refresh_finished(self) -> None:
        if self.last_update_success:
            for update_callback in tuple(self._inventory_listeners):
                self.hass.loop.call_soon(update_callback)

    @callback
    def async_schedule_command_updates(
        self, serial_number: str, target_state: Literal["open", "closed", "on", "off"]
    ) -> None:
        """Schedule status updates with increasing delays after an accepted command."""
        if self.config_entry and self.config_entry.pref_disable_polling:
            return
        motion: Literal["opening", "closing"] | None = None
        door = self.data.get(serial_number)
        if door is not None:
            match (door.door_state, target_state):
                case ("closed", "open"):
                    motion = "opening"
                case ("open", "closed"):
                    motion = "closing"
        self._pending_commands[serial_number] = _PendingCommand(target_state, monotonic(), motion)
        self._update_command_interval()
        self._schedule_refresh()
        self.async_update_listeners()

    def command_motion(self, serial_number: str) -> Literal["opening", "closing"] | None:
        """Return provisional movement until a status response supersedes it."""
        command = self._pending_commands.get(serial_number)
        if command is None:
            return None
        return command.motion

    def door_position_available(self, serial_number: str) -> bool:
        """Treat a fresh push as confirmation of the position during a polling failure."""
        door = self.data.get(serial_number)
        return (
            door is not None
            and door.online is not False
            and (self.last_update_success or serial_number in self._push_available_doors)
        )

    @callback
    def async_apply_door_push(self, event: DoorPushEvent) -> None:
        """Apply a recent notification without issuing or rescheduling a cloud request."""
        serial = _match_push_serial(event, self.data)
        if serial is None:
            return
        door = self.data[serial]
        if door.online is False or event.sent_at < self._inventory_requested_at.get(
            door.account_id, 0.0
        ):
            return
        previous = self._door_push_events.get(serial)
        if previous and previous.sent_at >= event.sent_at:
            return

        self._door_push_events[serial] = event
        if self._inventory_in_progress and len(event.candidate_serials) > 1:
            return
        self._publish_door_push(door, event)
        if self._inventory_in_progress:
            return
        self._schedule_history_refresh((serial,))

    def _publish_door_push(self, door: GarageDoor, event: DoorPushEvent) -> None:
        serial = door.serial_number
        was_available = self.door_position_available(serial)
        if not self.last_update_success:
            self._push_available_doors.add(serial)
        command = self._pending_commands.get(serial)
        if command and event.state in (command.target_state, "stopped"):
            command.motion = None
        elif event.state == door.door_state and was_available:
            return
        self.data = {**self.data, serial: replace(door, door_state=event.state)}
        self.async_update_listeners()

    async def _async_update_data(self) -> MyQCoordinatorData:
        pending_at_request = self._pending_commands.copy()
        pushes_at_request = self._door_push_events.copy()
        previous_data = self.data or {}
        self._inventory_in_progress = True
        try:
            devices = await self.client.async_get_devices()
        except MyQAuthenticationError as error:
            self._stop_command_updates(pending_at_request)
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="invalid_auth",
            ) from error
        except (ClientError, MyQApiError, TimeoutError) as error:
            self._stop_command_updates(pending_at_request)
            received = {
                serial: event
                for serial, event in self._door_push_events.items()
                if event is not pushes_at_request.get(serial)
            }
            for serial, event in received.items():
                if len(event.candidate_serials) > 1:
                    self._publish_door_push(self.data[serial], event)
            self._push_available_doors.update(received)
            self._schedule_history_refresh(received)
            self._failure_retry_interval = min(
                self._failure_retry_interval * 2, MAX_UPDATE_RETRY_INTERVAL
            )
            retry_after = self._failure_retry_interval.total_seconds()
            if isinstance(error, MyQRateLimitError):
                retry_after = max(retry_after, error.retry_after)
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                retry_after=retry_after,
            ) from error
        finally:
            self._inventory_in_progress = False
        self._failure_retry_interval = DEFAULT_UPDATE_INTERVAL
        devices = self._resolve_camera_models(devices)
        self.cameras = {camera.serial_number: camera for camera in devices.standalone_cameras}
        self.keypad_devices = devices.keypad_devices
        self._register_preview_owners()
        self.lights = {light.serial_number: light for light in devices.lights}
        data = {door.serial_number: door for door in devices.doors}
        self._reconcile_door_pushes(data, devices.requested_at_by_account, pushes_at_request)
        self._history_by_serial = {
            serial: event for serial, event in self._history_by_serial.items() if serial in data
        }
        changed_serials = tuple(
            serial
            for serial, door in data.items()
            if (previous := previous_data.get(serial)) is not None
            and previous.door_state != door.door_state
        )
        history_serials = set(changed_serials)
        history_serials.update(
            serial
            for serial, event in self._door_push_events.items()
            if event is not pushes_at_request.get(serial) and serial in data
        )
        self._schedule_history_refresh(history_serials)
        now = monotonic()
        for serial_number, command in pending_at_request.items():
            if self._pending_commands.get(serial_number) is not command:
                continue
            self._advance_command(serial_number, command, data, now)
        self._update_command_interval()
        return data

    def _reconcile_door_pushes(
        self,
        doors: MyQCoordinatorData,
        requested_at_by_account: Mapping[str, float],
        pushes_at_request: dict[str, DoorPushEvent],
    ) -> None:
        self._inventory_requested_at = requested_at_by_account
        self._push_available_doors.clear()
        for serial, event in tuple(self._door_push_events.items()):
            if _match_push_serial(event, doors) != serial:
                del self._door_push_events[serial]
                continue
            if event is pushes_at_request.get(serial):
                continue
            door = doors[serial]
            requested_at = requested_at_by_account.get(door.account_id)
            if (
                requested_at is not None
                and event.sent_at >= requested_at
                and door.online is not False
            ):
                doors[serial] = replace(door, door_state=event.state)

    def _schedule_history_refresh(self, serials: Collection[str]) -> None:
        self._history_pending_serials.update(serials)
        if not self._history_due_serials_by_account():
            return
        if self._history_refresh_task is None or self._history_refresh_task.done():
            self._history_refresh_task = self.hass.async_create_task(
                self._async_refresh_history(), eager_start=False
            )

    def _history_serials_by_account(self, serials: Collection[str]) -> dict[str, set[str]]:
        serials_by_account: dict[str, set[str]] = {}
        for serial in serials:
            door = self.data.get(serial)
            if door is not None:
                serials_by_account.setdefault(door.account_id, set()).add(serial)
        return serials_by_account

    def _history_due_serials_by_account(self) -> dict[str, set[str]]:
        now = monotonic()
        return {
            account_id: serials
            for account_id, serials in self._history_serials_by_account(
                self._history_pending_serials
            ).items()
            if self._history_retry_at.get(account_id, 0.0) <= now
        }

    def _handle_history_error(
        self, account_id: str, serials: set[str], error: BaseException
    ) -> None:
        if isinstance(error, (MyQAuthenticationError, MyQForbiddenError)):
            _LOGGER.debug("Unable to refresh myQ device history: %s", error)
            self._history_retry_at.pop(account_id, None)
            self._history_retry_intervals.pop(account_id, None)
            return
        if not isinstance(error, (ClientError, MyQApiError, TimeoutError)):
            raise error

        interval = self._history_retry_intervals.get(account_id, DEFAULT_UPDATE_INTERVAL)
        retry_after = interval.total_seconds()
        if isinstance(error, MyQRateLimitError):
            retry_after = max(retry_after, error.retry_after)
        retry_after = min(retry_after, MAX_UPDATE_RETRY_INTERVAL.total_seconds())
        self._history_retry_at[account_id] = monotonic() + retry_after
        self._history_retry_intervals[account_id] = min(
            timedelta(seconds=retry_after * 2), MAX_UPDATE_RETRY_INTERVAL
        )
        self._history_pending_serials.update(serials)
        _LOGGER.debug("Unable to refresh myQ device history: %s", error)

    async def _async_fetch_history(
        self, serials_by_account: Mapping[str, set[str]]
    ) -> list[MyQDeviceHistoryEvent]:
        history_groups = await asyncio.gather(
            *(
                self.client.async_get_device_history(account_id, account_serials)
                for account_id, account_serials in serials_by_account.items()
            ),
            return_exceptions=True,
        )
        events: list[MyQDeviceHistoryEvent] = []
        for account_id, history_group in zip(serials_by_account, history_groups, strict=True):
            if isinstance(history_group, BaseException):
                if isinstance(history_group, asyncio.CancelledError):
                    raise history_group
                self._handle_history_error(
                    account_id, serials_by_account[account_id], history_group
                )
                continue
            self._history_retry_at.pop(account_id, None)
            self._history_retry_intervals.pop(account_id, None)
            events.extend(history_group)
        return events

    async def _async_refresh_history(self) -> None:
        await asyncio.sleep(0)
        serials_by_account = self._history_due_serials_by_account()
        serials = set().union(*serials_by_account.values())
        self._history_pending_serials.difference_update(serials)
        if not serials_by_account:
            self._history_refresh_task = None
            return
        events = await self._async_fetch_history(serials_by_account)
        latest_by_serial, new_events = self._select_history_events(events, serials)

        changed = False
        for serial, event in latest_by_serial.items():
            current = self._history_by_serial.get(serial)
            if current is not None and current.event_timestamp >= event.event_timestamp:
                continue
            self._history_by_serial[serial] = event
            changed = True
        if changed:
            self.async_update_listeners()
        for serial, event in new_events:
            self._fire_history_event(serial, event)
        self._history_refresh_task = None
        if self._history_pending_serials:
            self._schedule_history_refresh(())

    def _select_history_events(
        self, events: Collection[MyQDeviceHistoryEvent], serials: set[str]
    ) -> tuple[dict[str, MyQDeviceHistoryEvent], list[tuple[str, MyQDeviceHistoryEvent]]]:
        events_by_serial: dict[str, list[MyQDeviceHistoryEvent]] = {}
        for event in events:
            serial = event.device_serial_number
            if serial not in serials or event.action is None:
                continue
            events_by_serial.setdefault(serial, []).append(event)

        latest_by_serial: dict[str, MyQDeviceHistoryEvent] = {}
        new_events: list[tuple[str, MyQDeviceHistoryEvent]] = []
        for serial, serial_events in events_by_serial.items():
            serial_events.sort(key=lambda event: event.event_timestamp)
            latest_by_serial[serial] = serial_events[-1]
            current = self._history_by_serial.get(serial)
            if current is None:
                new_events.append((serial, serial_events[-1]))
                continue
            new_events.extend(
                (serial, event)
                for event in serial_events
                if event.event_timestamp > current.event_timestamp
            )
        return latest_by_serial, new_events

    def _fire_history_event(self, serial_number: str, event: MyQDeviceHistoryEvent) -> None:
        door = self.data.get(serial_number)
        if door is None:
            return
        device_name = event.device_name
        if device_name is None:
            device_name = door.name
        self.hass.bus.async_fire(
            EVENT_DEVICE_HISTORY,
            {
                "account_id": door.account_id,
                "device_serial_number": serial_number,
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

    def _resolve_camera_models(self, devices: MyQDevices) -> MyQDevices:
        """Complete partial inventory records only for previously identified cameras."""
        attached = [door.camera for door in devices.doors if door.camera is not None]
        cameras = (*devices.cameras, *attached)
        for camera in cameras:
            if camera.device_model:
                self._camera_models[camera.serial_number] = camera.device_model

        missing = {
            camera: replace(camera, device_model=model)
            for camera in cameras
            if not camera.device_model and (model := self._camera_models.get(camera.serial_number))
        }
        if not missing:
            return devices

        return replace(
            devices,
            cameras=tuple(missing.get(camera, camera) for camera in devices.cameras),
            doors=tuple(
                replace(door, camera=missing[door.camera])
                if door.camera is not None and door.camera in missing
                else door
                for door in devices.doors
            ),
        )

    def _register_preview_owners(self) -> None:
        """Keep ownership until removal, including keypads identified after setup."""
        entry = self.config_entry
        if entry is None or not self.keypad_devices:
            return
        known = set(entry.data.get("preview_serials", ()))
        if new := self.keypad_devices.keys() - known:
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, "preview_serials": sorted(known | new)}
            )

    def _advance_command(
        self, serial: str, command: _PendingCommand, data: MyQCoordinatorData, now: float
    ) -> None:
        device: GarageDoor | MyQLight | None
        match command.target_state:
            case "open" | "closed":
                device = data.get(serial)
                reported_state = device.door_state if device is not None else None
                min_duration = COMMAND_UPDATE_MIN_DURATION
                if device is not None and (
                    (command.motion, device.door_state)
                    not in (("opening", "closed"), ("closing", "open"))
                ):
                    command.motion = None
            case "on" | "off":
                device = self.lights.get(serial)
                reported_state = device.lamp_state if device is not None else None
                min_duration = timedelta(0)
            case unexpected:
                assert_never(unexpected)
        elapsed = now - command.started_at
        if (
            elapsed >= COMMAND_UPDATE_TIMEOUT.total_seconds()
            or device is None
            or device.online is False
            or (elapsed >= min_duration.total_seconds() and reported_state == command.target_state)
        ):
            del self._pending_commands[serial]
        else:
            command.interval = min(
                command.interval + COMMAND_UPDATE_INITIAL_INTERVAL, COMMAND_UPDATE_INTERVAL
            )

    def _stop_command_updates(self, pending_at_request: dict[str, _PendingCommand]) -> None:
        self._pending_commands = {
            serial_number: command
            for serial_number, command in self._pending_commands.items()
            if command is not pending_at_request.get(serial_number)
        }
        self._update_command_interval()

    def _update_command_interval(self) -> None:
        self.update_interval = min(
            (command.interval for command in self._pending_commands.values()),
            default=DEFAULT_UPDATE_INTERVAL,
        )
