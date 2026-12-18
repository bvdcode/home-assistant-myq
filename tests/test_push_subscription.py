import asyncio
from contextlib import suppress
from unittest.mock import ANY, AsyncMock, MagicMock, patch

from homeassistant.core import HomeAssistant

from custom_components.myq.push_subscription import MyQPushSubscription, _Registration

from .push import IDENTITY


async def test_subscription_reuses_registration_on_reload(hass: HomeAssistant) -> None:
    session = MagicMock()
    client = MagicMock()
    client.async_register_push = AsyncMock()
    registration_ready = asyncio.Event()
    listener_started = asyncio.Event()

    def make_listener() -> MagicMock:
        listener = MagicMock()

        async def start() -> None:
            listener.tasks = [asyncio.create_task(asyncio.Event().wait())]
            listener_started.set()

        async def stop() -> None:
            listener.tasks[0].cancel()

        listener.start = AsyncMock(side_effect=start)
        listener.stop = AsyncMock(side_effect=stop)
        listener.async_wait_connected = AsyncMock()
        return listener

    def subscription() -> MyQPushSubscription:
        return MyQPushSubscription(hass, "entry", session, client, MagicMock())

    async def stop_task(task: asyncio.Task[None]) -> None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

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
            side_effect=lambda *_: make_listener(),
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
