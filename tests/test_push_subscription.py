import asyncio
from contextlib import suppress
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from myqcloud import MyQError
from myqcloud.push_receiver import PushReceiverError

from custom_components.myq.push_subscription import MyQPushSubscription, _Registration

from .push import IDENTITY


def make_listener(
    listener_started: asyncio.Event,
    *,
    disconnect: asyncio.Event | None = None,
    connection_error: Exception | None = None,
) -> MagicMock:
    listener = MagicMock()
    stop_signal = disconnect if disconnect is not None else asyncio.Event()

    async def start() -> None:
        listener.tasks = [asyncio.create_task(stop_signal.wait())]
        listener_started.set()

    async def stop() -> None:
        listener.tasks[0].cancel()

    listener.start = AsyncMock(side_effect=start)
    listener.stop = AsyncMock(side_effect=stop)
    listener.async_wait_connected = AsyncMock(side_effect=connection_error)
    return listener


async def stop_task(task: asyncio.Task[None]) -> None:
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


async def test_subscription_reuses_registration_on_reload(hass: HomeAssistant) -> None:
    session = MagicMock()
    client = MagicMock()
    client.async_register_push = AsyncMock()
    registration_ready = asyncio.Event()
    listener_started = asyncio.Event()

    def subscription() -> MyQPushSubscription:
        return MyQPushSubscription(hass, "entry", session, client, MagicMock())

    first = subscription()
    save_registration = first._store.async_save

    async def save_and_signal(data: _Registration) -> None:
        await save_registration(data)
        if client.async_register_push.await_count:
            registration_ready.set()

    with (
        patch(
            "custom_components.myq.push_subscription.async_create_identity", return_value=IDENTITY
        ) as create,
        patch(
            "custom_components.myq.push_subscription.async_get_push_token",
            return_value="test-token",
        ) as token,
        patch(
            "custom_components.myq.push_subscription.MyQPushReceiver",
            side_effect=lambda *_: make_listener(listener_started),
        ),
        patch.object(first._store, "async_save", side_effect=save_and_signal),
    ):
        task = asyncio.create_task(first.async_run())
        try:
            async with asyncio.timeout(5):
                await registration_ready.wait()
        finally:
            await stop_task(task)

        listener_started.clear()
        task = asyncio.create_task(subscription().async_run())
        try:
            async with asyncio.timeout(5):
                await listener_started.wait()
            create.assert_awaited_once_with(session)
            token.assert_awaited_once_with(session, IDENTITY)
            client.async_register_push.assert_awaited_once_with(
                ANY, "test-token", model="Home Assistant"
            )
        finally:
            await stop_task(task)


async def _run_retry_scenario(
    hass: HomeAssistant,
    entry_id: str,
    *,
    sleep_count: int,
    disconnect_after_registration: bool = False,
    connection_error: Exception | None = None,
    registration_error: Exception | None = None,
) -> tuple[list[float], list[MagicMock], AsyncMock]:
    session = MagicMock()
    client = MagicMock()
    register_push = AsyncMock(side_effect=registration_error)
    client.async_register_push = register_push
    listener_started = asyncio.Event()
    registration_ready = asyncio.Event()
    disconnect = asyncio.Event()
    sleep_called = asyncio.Event()
    release_sleep = asyncio.Event()
    sleep_delays: list[float] = []
    listeners: list[MagicMock] = []
    real_sleep = asyncio.sleep
    subscription = MyQPushSubscription(hass, entry_id, session, client, MagicMock())
    save_registration = subscription._store.async_save

    async def save_and_signal(data: _Registration) -> None:
        await save_registration(data)
        if register_push.await_count:
            registration_ready.set()

    async def fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)
        if len(sleep_delays) == sleep_count:
            sleep_called.set()
            await release_sleep.wait()
        else:
            await real_sleep(0)

    def create_listener(*_args: object) -> MagicMock:
        listener = make_listener(
            listener_started,
            disconnect=disconnect if disconnect_after_registration else None,
            connection_error=connection_error,
        )
        listeners.append(listener)
        return listener

    with (
        patch(
            "custom_components.myq.push_subscription.async_create_identity", return_value=IDENTITY
        ),
        patch(
            "custom_components.myq.push_subscription.async_get_push_token",
            return_value="test-token",
        ),
        patch(
            "custom_components.myq.push_subscription.MyQPushReceiver",
            side_effect=create_listener,
        ),
        patch.object(subscription._store, "async_load", new=AsyncMock(return_value=None)),
        patch.object(subscription._store, "async_save", side_effect=save_and_signal),
        patch("custom_components.myq.push_subscription.asyncio.sleep", side_effect=fake_sleep),
    ):
        task = asyncio.create_task(subscription.async_run())
        try:
            if disconnect_after_registration:
                async with asyncio.timeout(5):
                    await registration_ready.wait()
                disconnect.set()
            async with asyncio.timeout(5):
                await sleep_called.wait()
        finally:
            release_sleep.set()
            await stop_task(task)

    return sleep_delays, listeners, register_push


async def test_subscription_resets_retry_after_connected_listener_disconnects(
    hass: HomeAssistant,
) -> None:
    sleep_delays, _listeners, _register_push = await _run_retry_scenario(
        hass, "retry-reset", sleep_count=3, disconnect_after_registration=True
    )
    assert sleep_delays == [60.0, 60.0, 60.0]


@pytest.mark.parametrize(
    ("connection_error", "registration_error"),
    [
        pytest.param(PushReceiverError("connection failed"), None, id="listener-cannot-connect"),
        pytest.param(None, MyQError("registration failed"), id="myq-registration-fails"),
    ],
)
async def test_subscription_keeps_retry_growth_when_establishment_fails(
    hass: HomeAssistant,
    connection_error: PushReceiverError | None,
    registration_error: MyQError | None,
) -> None:
    entry_id = "connection-failure" if connection_error is not None else "registration-failure"
    sleep_delays, listeners, register_push = await _run_retry_scenario(
        hass,
        entry_id,
        sleep_count=8,
        connection_error=connection_error,
        registration_error=registration_error,
    )
    assert sleep_delays == [60.0, 120.0, 240.0, 480.0, 960.0, 1920.0, 3600.0, 3600.0]
    if connection_error is not None:
        register_push.assert_not_awaited()
    else:
        assert len(listeners) == 8
        assert register_push.await_count == 8
