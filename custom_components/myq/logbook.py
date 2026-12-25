"""Show myQ door history in Home Assistant Activity."""

from collections.abc import Callable

from homeassistant.components.logbook.const import (
    LOGBOOK_ENTRY_ENTITY_ID,
    LOGBOOK_ENTRY_MESSAGE,
    LOGBOOK_ENTRY_NAME,
)
from homeassistant.components.logbook.models import LazyEventPartialState
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN, EVENT_DEVICE_HISTORY


@callback
def async_describe_events(
    hass: HomeAssistant,
    async_describe_event: Callable[
        [str, str, Callable[[LazyEventPartialState], dict[str, str]]], None
    ],
) -> None:
    """Register the existing history event with the Activity integration."""
    async_describe_event(DOMAIN, EVENT_DEVICE_HISTORY, _describe_history)


@callback
def _describe_history(event: LazyEventPartialState) -> dict[str, str]:
    data = event.data
    action = data.get("action")
    actor = data.get("actor_name")
    source = data.get("actor_source")
    message = action.capitalize() if isinstance(action, str) else "Door activity"
    if isinstance(actor, str) and actor:
        message += f" by {actor}"
    if isinstance(source, str) and source:
        source = source.replace("_", " ")
        if source.casefold() == "myq":
            source = "myQ"
        if not isinstance(actor, str) or source.casefold() != actor.casefold():
            message += f" via {source}"
    description = {
        LOGBOOK_ENTRY_NAME: data.get("device_name") or "myQ",
        LOGBOOK_ENTRY_MESSAGE: message,
    }
    if entity_id := data.get(ATTR_ENTITY_ID):
        description[LOGBOOK_ENTRY_ENTITY_ID] = entity_id
    return description
