"""Manage the push registration and connection owned by a myQ entry."""

import asyncio
import logging
from collections.abc import Callable, Mapping
from datetime import timedelta
from time import time
from typing import Final, TypedDict, cast
from uuid import uuid4

from aiohttp import ClientError, ClientSession
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from myqcloud import MyQAuth, MyQClient, MyQError, MyQRateLimitError, OAuthTokens
from myqcloud.push_receiver import (
    MyQPushReceiver,
    PushEvent,
    PushReceiverError,
    ReceiverIdentity,
    async_create_identity,
    async_get_push_token,
    async_revoke_push_token,
)

from .const import CONF_TOKENS, DOMAIN
from .runtime import MyQConfigEntry, tokens_from_data

_LOGGER = logging.getLogger(__name__)
_RENEW_INTERVAL: Final = timedelta(days=30).total_seconds()
_INITIAL_RETRY: Final = timedelta(minutes=1).total_seconds()
_MAX_RETRY: Final = timedelta(hours=1).total_seconds()
_CONNECTION_TIMEOUT: Final = 20
_PUSH_ERRORS = (ClientError, MyQError, OSError, PushReceiverError, TimeoutError)


class _Registration(TypedDict):
    identity: ReceiverIdentity
    receiver_id: str
    token: str
    registered_at: float


def _store(hass: HomeAssistant, entry_id: str) -> Store[_Registration]:
    return Store(hass, 1, f"{DOMAIN}.push.{entry_id}", private=True, atomic_writes=True)


class MyQPushSubscription:
    """Own the account receiver while the integration entry is loaded."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        session: ClientSession,
        client: MyQClient,
        on_event: Callable[[PushEvent], None],
    ) -> None:
        self._store = _store(hass, entry_id)
        self._session = session
        self._client = client
        self._on_event = on_event
        self._retry = _INITIAL_RETRY

    async def async_run(self) -> None:
        """Connect in the background and renew the same recipient periodically."""
        registration: _Registration | None = None
        while True:
            try:
                if registration is None:
                    registration = await self._store.async_load()
                if registration is None:
                    identity = await async_create_identity(self._session)
                    registration = _Registration(
                        identity=identity, receiver_id=str(uuid4()), token="", registered_at=0
                    )
                    await self._store.async_save(registration)
                if not registration["token"] or (
                    registration["registered_at"] and self._renew_in(registration) <= 0
                ):
                    token = await async_get_push_token(self._session, registration["identity"])
                    registration["token"] = token
                    registration["registered_at"] = 0
                    await self._store.async_save(registration)
                await self._async_listen(registration)
            except _PUSH_ERRORS as error:
                delay = (
                    max(self._retry, error.retry_after)
                    if isinstance(error, MyQRateLimitError)
                    else self._retry
                )
                _LOGGER.debug(
                    "myQ push disconnected (%s). Retry in %.0fs", type(error).__name__, delay
                )
                await asyncio.sleep(delay)
                self._retry = min(self._retry * 2, _MAX_RETRY)

    @staticmethod
    def _renew_in(registration: _Registration) -> float:
        return registration["registered_at"] + _RENEW_INTERVAL - time()

    async def _async_listen(self, registration: _Registration) -> None:
        listener = MyQPushReceiver(registration["identity"], self._on_event)
        try:
            await listener.start()
            async with asyncio.timeout(_CONNECTION_TIMEOUT):
                await listener.async_wait_connected()
            if not registration["registered_at"]:
                async with asyncio.timeout(_CONNECTION_TIMEOUT):
                    await self._client.async_register_push(
                        registration["receiver_id"], registration["token"], model="Home Assistant"
                    )
                registration["registered_at"] = time()
                await self._store.async_save(registration)
            self._retry = _INITIAL_RETRY
            done, _pending = await asyncio.wait(
                listener.tasks,
                timeout=self._renew_in(registration),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if done:
                raise PushReceiverError("Google listener stopped")
        finally:
            await listener.stop()
            if listener.tasks:
                await asyncio.gather(*listener.tasks, return_exceptions=True)


def _ignore_tokens(_tokens: OAuthTokens) -> None:
    pass


async def async_remove_push_subscription(hass: HomeAssistant, entry: MyQConfigEntry) -> None:
    """Remove the persisted registration when the account is deleted from HA."""
    store = _store(hass, entry.entry_id)
    if (registration := await store.async_load()) is None:
        return
    session = async_get_clientsession(hass)
    if registration["token"]:
        token_data = cast(Mapping[str, object], entry.data[CONF_TOKENS])
        client = MyQClient(session, MyQAuth(session, tokens_from_data(token_data), _ignore_tokens))
        try:
            async with asyncio.timeout(_CONNECTION_TIMEOUT):
                await client.async_unregister_push(registration["receiver_id"])
        except _PUSH_ERRORS as error:
            _LOGGER.debug("Could not remove myQ push registration (%s)", type(error).__name__)
        try:
            await async_revoke_push_token(session, registration["identity"])
        except _PUSH_ERRORS as error:
            _LOGGER.debug("Could not revoke myQ push token (%s)", type(error).__name__)
    await store.async_remove()
