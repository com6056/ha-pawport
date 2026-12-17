"""Constants for the Pawport integration."""

from datetime import timedelta
import logging
from typing import Final

DOMAIN: Final = "pawport"
LOGGER = logging.getLogger(__package__)

MANUFACTURER: Final = "Pawport"
SCAN_INTERVAL: Final = timedelta(seconds=30)
# Read-only diagnostics, each a query of its own that runs in the background.
# Tag firmware changes a few times a year; the door's health report and the
# tags' rest history are worth reading often.
TAG_FIRMWARE_INTERVAL: Final = timedelta(hours=1)
DOOR_HEALTH_INTERVAL: Final = timedelta(minutes=5)
# Rests only arrive while a tag is near the door, so they need no fast poll.
TAG_SLEEP_INTERVAL: Final = timedelta(minutes=15)
DIAGNOSTICS_TIMEOUT: Final = timedelta(seconds=15)
# Failures in a row before a diagnostics query's entities read unavailable.
DIAGNOSTICS_MISSES: Final = 3
# Seconds after a door command to poll again while it lands, and how long an
# entity shows the value asked for before trusting the cloud's again.
SETTLE_POLLS: Final = (2, 5, 10)
SETTLE_WINDOW: Final = 15

# Repair issue for a field the API stopped answering, suffixed with Type_field.
ISSUE_FIELD_DROPPED: Final = "field_dropped_"

CONF_AUTH_TOKEN: Final = "auth_token"
CONF_REFRESH_TOKEN: Final = "refresh_token"
CONF_CODE: Final = "code"
