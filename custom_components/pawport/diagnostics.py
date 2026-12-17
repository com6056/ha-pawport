"""Diagnostics for Pawport."""

from __future__ import annotations

import dataclasses
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant

from . import PawportConfigEntry
from .const import CONF_AUTH_TOKEN, CONF_REFRESH_TOKEN

TO_REDACT = {
    CONF_AUTH_TOKEN,
    CONF_EMAIL,
    CONF_PASSWORD,
    CONF_REFRESH_TOKEN,
    "emailAddress",
    # Carried by the door health report; the models drop it, this is a backstop.
    "matterOnboardingPayload",
    "userID",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: PawportConfigEntry
) -> dict[str, Any]:
    """Return redacted entry data and the raw account poll."""
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "account": async_redact_data(entry.runtime_data.data.raw, TO_REDACT),
        # Parsed, and from an allowlist: the raw report holds the Matter code.
        "door_health": {
            door_id: dataclasses.asdict(health)
            for door_id, health in (entry.runtime_data.data.door_health or {}).items()
        },
    }
