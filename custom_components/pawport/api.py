"""Async client for the Pawport cloud API.

No Home Assistant imports: everything HA-specific lives in the integration
modules, so this file can be tested against a fake server on its own and
lifted into a library unchanged if that is ever needed.

The API is not published. Auth is REST under ``/api/public/auth``; reads and
door commands are GraphQL at ``/graphql``, authenticated with an
``x-auth-token`` header.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
import logging
import re
from typing import Any, Final

import aiohttp

from .models import Account

API_URL: Final = "https://api.app.pawport.com"
GRAPHQL_URL: Final = f"{API_URL}/graphql"
USER_AGENT: Final = "ha-pawport"
TIMEOUT: Final = aiohttp.ClientTimeout(total=30)

_LOGGER = logging.getLogger(__package__)

# Error codes Apollo Server uses for a missing or rejected token.
_AUTH_ERROR_CODES: Final = frozenset({"UNAUTHENTICATED", "FORBIDDEN"})

DOOR_STATE_FIELDS: Final = """
      doorID doorActivityIndicator powerState batteryChargeLevel doorLocked
      firmwareVersion latestAvailableFirmwareVersion isFirmwareUpdateAvailable
      chargerDetails offlineSince updatedAt
      openTime leftAngle speakerVolume soundEnabled
      ledEnabled ledBrightness ledColor { red green blue }
      insideRange outsideRange controlPanelLockout
      rainLockEnabled lightningLockEnabled rainLockActive lightningLockActive
"""

# The app's own query fields, trimmed to what the integration reads.
ACCOUNT_QUERY: Final = """
query authDataGet {
  userContext {
    userID
    profile { emailAddress }
    homes { homeID timezone }
    doors {
      doorID name homeID sensors { sensorType isConnected firmwareVersion }
      openSchedules {
        openScheduleID name isEnabled startTime endTime days { Mon Tue Wed Thu Fri Sat Sun }
      }
    }
    doorStates { DOOR_STATE_FIELDS }
    pets {
      petID name species { name }
      latestActivity {
        date timeOutsideTotal tripsOutside
        activity { transits { doorID transitAt location } }
      }
    }
    tags { tagID name petID batteryLevel batteryVoltageMillivolts isOnline }
    doorLockSchedules {
      doorLockScheduleID doorID name isEnabled startTime endTime permission
      days { Mon Tue Wed Thu Fri Sat Sun }
    }
    doorLightSchedules {
      lightScheduleID name doorID isEnabled startTime endTime
      days { Mon Tue Wed Thu Fri Sat Sun }
    }
  }
}
""".replace("DOOR_STATE_FIELDS", DOOR_STATE_FIELDS)

# The app's lighter door-only read (app 1.97.8), used for the quick polls
# after a command. Its ``state`` is the same DoorState type as above.
DOOR_SNAPSHOT_QUERY: Final = """
query mobileDoorLiveSnapshot {
  mobileDoorLiveSnapshot { doors { doorID state { DOOR_STATE_FIELDS } } }
}
""".replace("DOOR_STATE_FIELDS", DOOR_STATE_FIELDS)

# Read-only diagnostics, each its own query so a field Pawport renames or drops
# costs only the entities built from that query, never the main poll above.
# Tag firmware fields are not in the app's Tag fragment but answer (app 1.97.8).
TAG_FIRMWARE_QUERY: Final = """
query tagFirmware {
  userContext { tags { tagID firmwareVersion latestAvailableFirmwareVersion } }
}
"""

# From app 1.97.8 (door firmware 3.x). ``cloudProtocol`` is a JSON scalar whose
# ``state`` object carries the door's own health report; it also holds the
# door's Matter setup code, which the models drop on purpose.
DOOR_HEALTH_QUERY: Final = """
query doorHealth {
  userContext {
    doors { doorID cloudProtocol }
    doorStates { doorID bootGeneration lastHeartbeatAt }
  }
}
"""

# A tag's rests by the door while Sleep mode paused it (app 1.97.8). The tag
# reports these through the door, so they arrive only when it is near one.
TAG_SLEEP_QUERY: Final = """
query tagSleepHistory($tagID: String!, $first: Int) {
  userContext {
    tag(tagID: $tagID) {
      tagID sleepModeSupport sleepModeEnabled
      sleepHistory(first: $first) { intervals { startAt endAt durationSeconds } }
    }
  }
}
"""

# Validation errors name a field the API no longer knows. Seen live: an
# unknown field answers 'Cannot query field "x" on type "Tag".'
_UNKNOWN_FIELD: Final = re.compile(r'Cannot query field "(\w+)" on type "(\w+)"')
_MAX_FIELD_RETRIES: Final = 3
# Never left out, whatever the API says: without an ID or the doors
# themselves the read means something else, so losing one of these fails the
# read as before. A collection goes only if its ID is also selected elsewhere
# in the read (pets, whose petID tags select too; homes, whose homeID doors
# select too); one whose ID appears nowhere else (tags, every schedule list)
# would take that ID with it, so it can't. While anything is left out the
# integration removes no entities or devices.
_PROTECTED_FIELDS: Final = frozenset(
    {
        "userContext",
        # The account's identity: the config entry is keyed by it.
        "userID",
        "doors",
        "doorStates",
        "tag",
        "mobileDoorLiveSnapshot",
        "state",
        "doorID",
        "petID",
        "tagID",
        "homeID",
        "doorLockScheduleID",
        "lightScheduleID",
        "openScheduleID",
    }
)


def _field_pattern(name: str) -> re.Pattern[str]:
    """Match a field selection, not an argument (``tagID: $tagID``) or a variable."""
    return re.compile(rf"(?<![\w$])(?<!query )(?<!mutation ){re.escape(name)}\b(?!\s*:)")


def _closing(query: str, start: int, opening: str, closing: str) -> int:
    """Return the index after the bracket matching the one at ``start``."""
    depth = 0
    for index in range(start, len(query)):
        if query[index] == opening:
            depth += 1
        elif query[index] == closing:
            depth -= 1
            if depth == 0:
                return index + 1
    return len(query)


def strip_fields(query: str, names: set[str]) -> str:
    """Remove fields, with their arguments and selections, from a query.

    Used when Pawport stops answering a field, so the rest of the read keeps
    working. A name is removed wherever it is selected, never where it is an
    argument (``tagID: $tagID``) or a variable. A selection left empty is
    removed too, since GraphQL rejects ``{ }``.
    """
    for name in sorted(names):
        pattern = _field_pattern(name)
        out, position = [], 0
        while (match := pattern.search(query, position)) is not None:
            out.append(query[position : match.start()])
            end = match.end()
            for opening, closing in (("(", ")"), ("{", "}")):
                rest = len(query[end:]) - len(query[end:].lstrip())
                if query[end + rest : end + rest + 1] == opening:
                    end = _closing(query, end + rest, opening, closing)
            position = end
        out.append(query[position:])
        query = "".join(out)
    empty = re.compile(r"\b\w+\s*(\([^()]*\))?\s*\{\s*\}")
    while (stripped := empty.sub("", query)) != query:
        query = stripped
    return _prune_variables(query)


def strip_is_safe(query: str, dropped: set[str], unknown: set[str]) -> bool:
    """Return whether ``unknown`` can be left out of ``query`` on top of ``dropped``.

    Only a field selected once can be left out without touching the same name
    on another type (``name`` is on doors, pets, tags and schedules), never an
    ID or the doors, and never so that emptying a parent selection takes a
    protected field with it.
    """
    current = strip_fields(query, dropped)
    if any(
        field in _PROTECTED_FIELDS or len(_field_pattern(field).findall(current)) != 1
        for field in unknown
    ):
        return False
    stripped = strip_fields(query, dropped | unknown)
    return not any(
        _field_pattern(name).search(query) and not _field_pattern(name).search(stripped)
        for name in _PROTECTED_FIELDS
    )


def _prune_variables(query: str) -> str:
    """Drop variable declarations nothing uses any more; GraphQL rejects those."""
    header = re.match(r"(\s*(?:query|mutation)\s+\w+\s*)\(([^)]*)\)", query)
    if header is None:
        return query
    body = query[header.end() :]
    kept = [
        declaration.strip()
        for declaration in re.findall(r"\$\w+\s*:[^,$]*", header.group(2))
        if re.search(rf"\${re.match(r'\$(\w+)', declaration)[1]}\b", body)  # type: ignore[index]
    ]
    arguments = f"({', '.join(d.rstrip(', ') for d in kept)})" if kept else ""
    return f"{header.group(1).rstrip()}{arguments}{body}"


DOOR_COMMAND_MUTATION: Final = """
mutation sendDoorCommand($command: String!, $doorID: String!, $arguments: json) {
  sendDoorCommand(command: $command, doorID: $doorID, arguments: $arguments)
}
"""


LOCK_SCHEDULE_ENABLED_MUTATION: Final = """
mutation doorLockScheduleEnabledSet($doorLockScheduleID: String!, $enabled: Boolean!) {
  doorLockScheduleEnabledSet(doorLockScheduleID: $doorLockScheduleID, enabled: $enabled)
}
"""

# lightScheduleID is optional: a door can have several named light schedules
# since app 1.97.8, and older accounts send none.
LIGHT_SCHEDULE_ENABLED_MUTATION: Final = """
mutation doorLightScheduleEnabledSet($doorID: String!, $lightScheduleID: String, $enabled: Boolean!) {
  doorLightScheduleEnabledSet(doorID: $doorID, lightScheduleID: $lightScheduleID, enabled: $enabled)
}
"""

# The app's "Roam schedule": the door held open during a window (app 1.97.8).
OPEN_SCHEDULE_ENABLED_MUTATION: Final = """
mutation doorOpenScheduleEnabledSet($doorID: String!, $openScheduleID: String!, $enabled: Boolean!) {
  doorOpenScheduleEnabledSet(doorID: $doorID, openScheduleID: $openScheduleID, enabled: $enabled)
}
"""


class PawportError(Exception):
    """Base error for the Pawport client."""


class PawportConnectionError(PawportError):
    """The API could not be reached, or answered with a server error."""


class PawportAuthError(PawportError):
    """The credentials or the stored token were rejected."""


class PawportInvalidCodeError(PawportAuthError):
    """The emailed verification code was wrong or has expired."""


class PawportApiError(PawportError):
    """The API answered, but not in a shape this client understands."""


@dataclass(frozen=True, slots=True)
class PawportSession:
    """Tokens returned by a successful sign-in."""

    auth_token: str
    refresh_token: str | None = None
    expires_at: datetime | None = None


def parse_session(payload: Any) -> PawportSession:
    """Extract the session from a sign-in response.

    Pawport answers ``{authToken, refreshToken, expiresIn}`` (seen live in
    October 2026), with ``expiresIn`` at the 32-bit maximum, so sessions do
    not expire in practice. A ``data`` or ``session`` wrapper and an
    ``accessToken``/``token`` spelling are accepted too, in case that ever
    changes. Anything else fails loudly, naming the keys it saw (never their
    values) so a log is enough to fix the parser.
    """
    candidates = [payload]
    if isinstance(payload, dict):
        candidates += [payload.get(k) for k in ("data", "session", "auth")]
    for body in candidates:
        if not isinstance(body, dict):
            continue
        token = body.get("authToken") or body.get("accessToken") or body.get("token")
        if not isinstance(token, str) or not token:
            continue
        refresh = body.get("refreshToken")
        expires_at = None
        expires_in = body.get("expiresIn")
        if isinstance(expires_in, int | float) and expires_in > 0:
            expires_at = datetime.now(UTC) + timedelta(seconds=expires_in)
        return PawportSession(
            auth_token=token,
            refresh_token=refresh if isinstance(refresh, str) and refresh else None,
            expires_at=expires_at,
        )
    keys = sorted(payload) if isinstance(payload, dict) else type(payload).__name__
    raise PawportApiError(f"Sign-in response has no token (keys: {keys})")


class PawportClient:
    """Pawport cloud client for one account."""

    def __init__(self, session: aiohttp.ClientSession, auth_token: str | None = None) -> None:
        """Initialize with a shared aiohttp session and an optional token."""
        self._session = session
        self.auth_token = auth_token
        # Fields Pawport stopped answering, per read (field -> its type), left
        # out from then on.
        self._dropped: dict[str, dict[str, str]] = {}

    async def request_email_code(self, email: str) -> bool:
        """Ask Pawport to email a one-time sign-in code.

        Returns whether the account also has a password. The app offers no way
        to set one, so for most accounts this is False and the code is the only
        way in.
        """
        payload = await self._rest("/api/public/auth/user", {"emailAddress": email})
        return isinstance(payload, dict) and payload.get("passwordSupported") is True

    async def verify_email_code(self, email: str, code: str) -> PawportSession:
        """Exchange an emailed code for a session and adopt its token."""
        payload = await self._rest(
            "/api/public/auth/user/verify",
            {"emailAddress": email, "verificationCode": code.strip()},
        )
        return self._adopt(parse_session(payload))

    async def login_password(self, email: str, password: str) -> PawportSession:
        """Sign in with email and password and adopt the token."""
        payload = await self._rest(
            "/api/public/auth/user/password",
            {"emailAddress": email, "password": password},
        )
        return self._adopt(parse_session(payload))

    async def get_user_context(self) -> dict[str, Any]:
        """Fetch the raw ``userContext``: the account, its doors, and their live state."""
        return await self._user_context("authDataGet", ACCOUNT_QUERY)

    async def get_door_snapshot(self) -> dict[str, dict[str, Any]]:
        """Fetch each door's live state with the app's lighter door-only read."""
        data = await self._read("mobileDoorLiveSnapshot", DOOR_SNAPSHOT_QUERY)
        snapshot = data.get("mobileDoorLiveSnapshot")
        doors = snapshot.get("doors") if isinstance(snapshot, dict) else None
        if not isinstance(doors, list):
            raise PawportApiError("mobileDoorLiveSnapshot returned no doors")
        return {
            str(door["doorID"]): {**door["state"], "doorID": door["doorID"]}
            for door in doors
            if isinstance(door, dict) and door.get("doorID") and isinstance(door.get("state"), dict)
        }

    async def get_tag_sleep(self, tag_id: str) -> dict[str, Any]:
        """Fetch one tag's Sleep mode setting and recent rests."""
        context = await self._user_context(
            "tagSleepHistory", TAG_SLEEP_QUERY, {"tagID": tag_id, "first": 100}
        )
        tag = context.get("tag")
        if not isinstance(tag, dict):
            raise PawportApiError("tagSleepHistory returned no tag")
        return tag

    async def get_tag_firmware(self) -> dict[str, Any]:
        """Fetch the raw ``userContext`` holding each tag's firmware versions."""
        return await self._user_context("tagFirmware", TAG_FIRMWARE_QUERY)

    async def get_door_health(self) -> dict[str, Any]:
        """Fetch the raw ``userContext`` holding each door's health report."""
        return await self._user_context("doorHealth", DOOR_HEALTH_QUERY)

    async def _user_context(
        self, operation: str, query: str, variables: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        data = await self._read(operation, query, variables)
        context = data.get("userContext")
        if not isinstance(context, dict):
            raise PawportApiError(f"{operation} returned no userContext")
        return context

    async def get_account(self, timezones: Mapping[str, tzinfo] | None = None) -> Account:
        """Fetch the account and build it with already-resolved time zones."""
        return Account.from_api(await self.get_user_context(), timezones)

    async def send_door_command(
        self, door_id: str, command: str, arguments: dict[str, Any] | None = None
    ) -> None:
        """Send a command to a door; raise unless the cloud accepts it."""
        data = await self._graphql(
            "sendDoorCommand",
            DOOR_COMMAND_MUTATION,
            {"doorID": door_id, "command": command, "arguments": arguments or {}},
        )
        if data.get("sendDoorCommand") is not True:
            raise PawportApiError(f"Door rejected {command}: {data.get('sendDoorCommand')!r}")

    async def set_locked(self, door_id: str, locked: bool) -> None:
        """Lock or unlock a door."""
        await self.send_door_command(door_id, "door_lock", {"locked": locked})

    async def set_open(self, door_id: str, open_: bool) -> None:
        """Open a door and hold it open, or close it again.

        The app's "Open" and "Close" (``doorOpen``/``doorClose``).
        """
        await self.send_door_command(door_id, "force_open", {"forceOpen": open_})

    async def set_lock_schedule_enabled(self, schedule_id: str, enabled: bool) -> None:
        """Turn a lock schedule on or off."""
        data = await self._graphql(
            "doorLockScheduleEnabledSet",
            LOCK_SCHEDULE_ENABLED_MUTATION,
            {"doorLockScheduleID": schedule_id, "enabled": enabled},
        )
        if data.get("doorLockScheduleEnabledSet") is False:
            raise PawportApiError("Lock schedule change rejected")

    async def set_light_schedule_enabled(
        self, door_id: str, enabled: bool, schedule_id: str | None = None
    ) -> None:
        """Turn one of a door's light schedules on or off."""
        data = await self._graphql(
            "doorLightScheduleEnabledSet",
            LIGHT_SCHEDULE_ENABLED_MUTATION,
            {"doorID": door_id, "lightScheduleID": schedule_id, "enabled": enabled},
        )
        if data.get("doorLightScheduleEnabledSet") is False:
            raise PawportApiError("Light schedule change rejected")

    async def set_open_schedule_enabled(
        self, door_id: str, schedule_id: str, enabled: bool
    ) -> None:
        """Turn one of a door's roam schedules on or off."""
        data = await self._graphql(
            "doorOpenScheduleEnabledSet",
            OPEN_SCHEDULE_ENABLED_MUTATION,
            {"doorID": door_id, "openScheduleID": schedule_id, "enabled": enabled},
        )
        if data.get("doorOpenScheduleEnabledSet") is False:
            raise PawportApiError("Roam schedule change rejected")

    async def _read(
        self, operation: str, query: str, variables: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Run a read, leaving out any field Pawport says it no longer has.

        One renamed or removed field fails a whole GraphQL query. Without
        this, a field nobody depends on could take every entity down; with it,
        only what was built from that field goes unknown, and the log names it.
        """
        dropped = self._dropped.setdefault(operation, {})
        for _ in range(_MAX_FIELD_RETRIES):
            query_now = strip_fields(query, set(dropped))
            try:
                return await self._graphql(operation, query_now, variables)
            except PawportApiError as err:
                unknown = {
                    field: type_name
                    for field, type_name in _UNKNOWN_FIELD.findall(str(err))
                    if field not in dropped
                }
                if not unknown or not strip_is_safe(query, set(dropped), set(unknown)):
                    raise
                _LOGGER.warning(
                    "Pawport no longer answers %s; reading %s without it",
                    ", ".join(sorted(f"{t}.{f}" for f, t in unknown.items())),
                    operation,
                )
                dropped.update(unknown)
        raise PawportApiError(f"{operation}: still rejected after leaving out {sorted(dropped)}")

    def dropped_fields(self, operation: str | None = None) -> dict[str, str]:
        """Return the fields left out, as field -> type, for one read or all of them."""
        if operation is not None:
            return dict(self._dropped.get(operation, {}))
        return {f: t for fields in self._dropped.values() for f, t in fields.items()}

    def _adopt(self, session: PawportSession) -> PawportSession:
        self.auth_token = session.auth_token
        return session

    async def _rest(self, path: str, body: dict[str, Any]) -> Any:
        """POST to a public REST endpoint and return the decoded JSON."""
        status, payload = await self._post(f"{API_URL}{path}", body, auth=False)
        if status < 400:
            return payload
        if status in (400, 401, 403, 422):
            raise _rest_error(payload)
        raise PawportApiError(f"{path} answered HTTP {status}")

    async def _graphql(
        self, operation: str, query: str, variables: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Run a GraphQL operation and return its ``data`` object."""
        if not self.auth_token:
            raise PawportAuthError("No auth token")
        body = {"operationName": operation, "query": query, "variables": variables or {}}
        status, payload = await self._post(GRAPHQL_URL, body, auth=True)
        if status in (401, 403):
            raise PawportAuthError(f"{operation}: token rejected (HTTP {status})")
        errors = payload.get("errors") if isinstance(payload, dict) else None
        if errors:
            codes = {(e.get("extensions") or {}).get("code") for e in errors if isinstance(e, dict)}
            messages = "; ".join(str(e.get("message")) for e in errors if isinstance(e, dict))
            if codes & _AUTH_ERROR_CODES:
                raise PawportAuthError(f"{operation}: {messages}")
            raise PawportApiError(f"{operation}: {messages}")
        if status >= 400:
            raise PawportApiError(f"{operation} answered HTTP {status}")
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise PawportApiError(f"{operation} returned no data")
        return data

    async def _post(self, url: str, body: dict[str, Any], *, auth: bool) -> tuple[int, Any]:
        """POST JSON and return (status, decoded body).

        5xx and transport failures become PawportConnectionError, which the
        integration treats as transient. A body that is not JSON decodes to
        None and is judged by the caller from the status alone.
        """
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if auth and self.auth_token:
            headers["x-auth-token"] = self.auth_token
        try:
            async with self._session.post(url, json=body, headers=headers, timeout=TIMEOUT) as resp:
                if resp.status >= 500:
                    raise PawportConnectionError(f"{url} answered HTTP {resp.status}")
                try:
                    payload = await resp.json(content_type=None)
                except ValueError:
                    payload = None
                return resp.status, payload
        except TimeoutError as err:
            # A timeout carries no message, which logged as a bare "Cannot reach Pawport:".
            raise PawportConnectionError(
                f"Pawport didn't answer within {TIMEOUT.total:.0f} seconds"
            ) from err
        except aiohttp.ClientError as err:
            raise PawportConnectionError(f"Cannot reach Pawport: {err}") from err


def _rest_error(payload: Any) -> PawportAuthError:
    """Turn a 4xx auth response into the matching exception.

    Validation failures come back as ``{"message": ..., "errors": {field:
    [messages]}}``; a complaint about ``verificationCode`` is a bad code,
    anything else is bad credentials.
    """
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if isinstance(errors, dict):
        detail = "; ".join(
            f"{k}: {', '.join(map(str, v)) if isinstance(v, list) else v}"
            for k, v in errors.items()
        )
        if "verificationCode" in errors:
            return PawportInvalidCodeError(detail)
        return PawportAuthError(detail)
    message = payload.get("message") if isinstance(payload, dict) else None
    return PawportAuthError(str(message or "Sign-in rejected"))
