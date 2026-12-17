"""Polling coordinator for one Pawport account."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import dataclasses
from datetime import timedelta, tzinfo
import time
from typing import TYPE_CHECKING, Any, Protocol

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import PawportAuthError, PawportClient, PawportError
from .const import (
    CONF_AUTH_TOKEN,
    CONF_REFRESH_TOKEN,
    DIAGNOSTICS_MISSES,
    DIAGNOSTICS_TIMEOUT,
    DOMAIN,
    DOOR_HEALTH_INTERVAL,
    ISSUE_FIELD_DROPPED,
    LOGGER,
    SCAN_INTERVAL,
    SETTLE_POLLS,
    SETTLE_WINDOW,
    TAG_FIRMWARE_INTERVAL,
    TAG_SLEEP_INTERVAL,
)
from .models import (
    Account,
    DoorHealth,
    DoorState,
    TagSleep,
    door_health_from_api,
    tag_firmware_from_api,
    timezone_names,
)

if TYPE_CHECKING:
    from . import PawportConfigEntry


class Settling(Protocol):
    """An entity showing a just-commanded value the cloud has not reported yet."""

    # Whether the door-only snapshot read can confirm it (door settings can,
    # schedules can't).
    settles_from_snapshot: bool


@dataclasses.dataclass
class _Diagnostic:
    """One read-only query that runs beside the main poll, never inside it."""

    fetch: Callable[[Account], Awaitable[Any]]
    interval: timedelta
    value: Any = None
    misses: int = 0
    due: float = float("-inf")
    running: bool = False
    down: bool = False


class PawportCoordinator(DataUpdateCoordinator[Account]):
    """Polls ``authDataGet`` and owns the account's client."""

    config_entry: PawportConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: PawportConfigEntry, client: PawportClient
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=SCAN_INTERVAL,
        )
        self.client = client
        # Resolved once per zone name, failures included, since every lookup
        # Home Assistant can't answer from cache costs an executor job.
        self._timezones: dict[str, tzinfo | None] = {}
        # Polls one at a time, so an older answer never lands after a newer one.
        self._poll_lock = asyncio.Lock()
        # Diagnostics, keyed by the Account field each one fills.
        self._diagnostics: dict[str, _Diagnostic] = {
            "tag_firmware": _Diagnostic(self._fetch_tag_firmware, TAG_FIRMWARE_INTERVAL),
            "door_health": _Diagnostic(self._fetch_door_health, DOOR_HEALTH_INTERVAL),
            "tag_sleep": _Diagnostic(self._fetch_tag_sleep, TAG_SLEEP_INTERVAL),
        }
        # Failures in a row per tag of the tag sleep query.
        self._tag_sleep_misses: dict[str, int] = {}
        # Health values already logged as unrecognised, so each is logged once.
        self._seen_health: set[tuple[str, str]] = set()
        # Entities still showing a just-commanded value, and the timers that
        # poll again while they wait.
        self._pending: set[Settling] = set()
        self._settle_unsubs: list[CALLBACK_TYPE] = []
        entry.async_on_unload(self._cancel_settle)

    async def _async_update_data(self) -> Account:
        """Fetch the account, signing in again once if the token was rejected."""
        async with self._poll_lock:
            try:
                context = await self._with_relogin(self.client.get_user_context)
            except PawportAuthError as err:
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN, translation_key="auth_failed"
                ) from err
            except PawportError as err:
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="update_failed",
                    translation_placeholders={"error": str(err)},
                ) from err
        # Resolving a zone can read the zone database from disk, which must
        # not happen on the event loop, so it goes through Home Assistant's
        # async helper the first time each name is seen.
        for name in timezone_names(context) - self._timezones.keys():
            try:
                self._timezones[name] = await dt_util.async_get_time_zone(name)
            # Before Home Assistant 2026.11 only "not found" was caught there. A
            # malformed name (a path) raised ValueError, and one too long for
            # the filesystem OSError. Unreachable on 2026.11, which returns None.
            except ValueError, OSError:  # pragma: no cover
                self._timezones[name] = None
        account = Account.from_api(
            context, {name: zone for name, zone in self._timezones.items() if zone is not None}
        )
        self.sync_issues()
        self._start_due_diagnostics(account)
        return self._with_diagnostics(account)

    @callback
    def sync_issues(self) -> None:
        """Raise a repair issue for each field the API stopped answering.

        The integration keeps working without it, so the log line alone would
        go unnoticed while the entities built from it read unknown for good.
        """
        for field, type_name in self.client.dropped_fields().items():
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                f"{ISSUE_FIELD_DROPPED}{self.config_entry.entry_id}_{type_name}_{field}",
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="field_dropped",
                translation_placeholders={"field": f"{type_name}.{field}"},
            )

    def _with_diagnostics(self, account: Account) -> Account:
        return dataclasses.replace(
            account, **{name: d.value for name, d in self._diagnostics.items()}
        )

    # Diagnostics

    def _start_due_diagnostics(self, account: Account) -> None:
        """Start each due diagnostics query in the background.

        The main poll never waits for them: a slow or failing diagnostics
        query must not delay the lock, the door or a command's result.
        """
        now = time.monotonic()
        for name, diagnostic in self._diagnostics.items():
            if not diagnostic.running and now >= diagnostic.due:
                diagnostic.running = True
                # A background task, so unloading cancels it rather than
                # waiting on a query that may hang.
                self.config_entry.async_create_background_task(
                    self.hass,
                    self._run_diagnostic(name, diagnostic, account),
                    f"{DOMAIN} {name}",
                    eager_start=False,
                )

    async def _run_diagnostic(self, name: str, diagnostic: _Diagnostic, account: Account) -> None:
        """Refresh one diagnostics query; its failure costs only its own entities.

        A failed attempt is retried on the next poll, and the last answer is
        kept through DIAGNOSTICS_MISSES - 1 failures in a row, so one timeout
        doesn't flap a problem sensor to unavailable. After that the entities
        read unavailable, never a stale value.
        """
        label = name.replace("_", " ")
        try:
            # Tag rests are one request per tag, each under its own timeout in
            # _fetch_tag_sleep, so a hanging tag counts as that tag's failure;
            # an outer timeout here could cut the run before it is counted.
            timeout = None if name == "tag_sleep" else DIAGNOSTICS_TIMEOUT.total_seconds()
            async with asyncio.timeout(timeout):
                value = await diagnostic.fetch(account)
        # Anything, not only PawportError: a parser tripping over a reshaped
        # answer must cost these entities, never the main poll.
        except Exception as err:  # noqa: BLE001
            diagnostic.misses += 1
            # Retried on the next poll, until it has failed enough to count as
            # down; from then on only at its own interval, to spare the API.
            diagnostic.due = time.monotonic()
            if diagnostic.misses >= DIAGNOSTICS_MISSES:
                diagnostic.due += diagnostic.interval.total_seconds()
                diagnostic.value = None
                if not diagnostic.down:
                    diagnostic.down = True
                    LOGGER.info("Pawport %s unavailable: %s", label, err or type(err).__name__)
            else:
                LOGGER.debug("Pawport %s failed, retrying: %s", label, err or type(err).__name__)
        else:
            diagnostic.value = value
            diagnostic.misses = 0
            diagnostic.due = time.monotonic() + diagnostic.interval.total_seconds()
            if diagnostic.down:
                diagnostic.down = False
                LOGGER.info("Pawport %s available again", label)
        finally:
            diagnostic.running = False
            self.sync_issues()
        if self.data is not None:
            self.data = dataclasses.replace(self.data, **{name: diagnostic.value})
            self.async_update_listeners()

    async def _fetch_tag_firmware(self, _account: Account) -> Any:
        return tag_firmware_from_api(await self.client.get_tag_firmware())

    async def _fetch_door_health(self, _account: Account) -> dict[str, DoorHealth]:
        health = door_health_from_api(await self.client.get_door_health())
        for report in health.values():
            for item in report.unrecognised.items():
                if item not in self._seen_health:
                    self._seen_health.add(item)
                    LOGGER.warning(
                        "Pawport door reports %s=%s; the Health report counts anything "
                        "but 'healthy' as a problem. Please report this value",
                        *item,
                    )
        return health

    async def _fetch_tag_sleep(self, account: Account) -> dict[str, TagSleep]:
        """Read each tag's rests on its own, so one failing tag costs only its own.

        A tag that fails keeps its last answer through DIAGNOSTICS_MISSES - 1
        failures in a row, like the query as a whole.
        """
        previous = self._diagnostics["tag_sleep"].value or {}
        for gone in self._tag_sleep_misses.keys() - account.tags.keys():
            del self._tag_sleep_misses[gone]
        result: dict[str, TagSleep] = {}
        answered = 0
        error: Exception | None = None
        for tag_id in account.tags:
            try:
                async with asyncio.timeout(DIAGNOSTICS_TIMEOUT.total_seconds()):
                    answer = await self.client.get_tag_sleep(tag_id)
                result[tag_id] = TagSleep.from_api(answer)
                self._tag_sleep_misses.pop(tag_id, None)
                answered += 1
            # Anything, so a reshaped answer for one tag costs only that tag.
            except Exception as err:  # noqa: BLE001
                error = err
                misses = self._tag_sleep_misses[tag_id] = self._tag_sleep_misses.get(tag_id, 0) + 1
                if tag_id in previous and misses < DIAGNOSTICS_MISSES:
                    result[tag_id] = previous[tag_id]
        # With no tag answering, the query as a whole failed: its own miss
        # count then decides, rather than the kept values passing as an answer.
        if error is not None and not answered:
            # Keep only what each tag's own count still allows, so a tag past
            # its limit doesn't ride along on the whole query's kept value.
            self._diagnostics["tag_sleep"].value = result
            raise error
        return result

    # Commands

    async def async_command(self, command: Callable[[], Awaitable[None]]) -> None:
        """Run a door command, then poll at once so entities show the result."""
        try:
            await self._with_relogin(command)
        except PawportAuthError as err:
            self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="auth_failed"
            ) from err
        except PawportError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        # Not async_request_refresh: its debouncer would hold back the poll
        # after a second command within 10 seconds and show a stale state.
        await self.async_refresh()
        if self._pending:
            self._schedule_settle_polls()

    @callback
    def track_pending(self, entity: Settling) -> None:
        """Note an entity waiting for the cloud to report a command."""
        self._pending.add(entity)

    @callback
    def untrack_pending(self, entity: Settling) -> None:
        """Note an entity no longer waiting."""
        self._pending.discard(entity)

    def _schedule_settle_polls(self) -> None:
        """Poll again a few times while a command lands.

        On door firmware 3.x the cloud reports a change about a second after
        accepting the command (seen live 2026-12-15), so the poll right after
        it usually still reads the old state. The polls stop as soon as
        nothing is waiting, and a last update after SETTLE_WINDOW lets each
        entity drop a value the cloud never confirmed.
        """
        self._cancel_settle()
        for delay in SETTLE_POLLS:
            self._settle_unsubs.append(async_call_later(self.hass, delay, self._settle_poll))
        self._settle_unsubs.append(
            async_call_later(self.hass, SETTLE_WINDOW + 1, self._settle_expired)
        )

    async def _settle_poll(self, _now: Any) -> None:
        if not self._pending:
            self._cancel_settle()
            return
        if all(entity.settles_from_snapshot for entity in self._pending):
            await self._refresh_door_states()
        else:
            await self.async_refresh()

    async def _refresh_door_states(self) -> None:
        """Update just the doors' live state with the app's lighter door-only read.

        Falls back to the full poll if that read fails, so a change Pawport
        makes to it costs only some extra requests.
        """
        doors = None
        async with self._poll_lock:
            # After a failed main poll, only a full one may mark the data good again.
            if self.data is not None and self.last_update_success:
                try:
                    states = await self._with_relogin(self.client.get_door_snapshot)
                    doors = {
                        door_id: dataclasses.replace(
                            door, state=DoorState.from_api(states[door_id])
                        )
                        if door_id in states
                        else door
                        for door_id, door in self.data.doors.items()
                    }
                # Anything, so a reshaped snapshot costs a full poll, not an
                # error in a timer callback.
                except Exception as err:  # noqa: BLE001
                    LOGGER.debug("Door snapshot failed, polling in full: %s", err)
        if doors is None or self.data is None:
            await self.async_refresh()
            return
        self.async_set_updated_data(dataclasses.replace(self.data, doors=doors))

    @callback
    def _settle_expired(self, _now: Any) -> None:
        """Let entities drop any just-commanded value the cloud never confirmed."""
        self.async_update_listeners()

    @callback
    def _cancel_settle(self) -> None:
        for unsub in self._settle_unsubs:
            unsub()
        self._settle_unsubs.clear()

    async def _with_relogin[T](self, call: Callable[[], Awaitable[T]]) -> T:
        """Run call; on a rejected token, sign in with the stored password and retry.

        Pawport's refresh endpoint is not live, so a dead token can only be
        replaced by signing in again. With a stored password that happens
        here, silently. Without one, the auth error propagates and Home
        Assistant asks the user to reauthenticate with an emailed code.
        """
        try:
            return await call()
        except PawportAuthError:
            password = self.config_entry.data.get(CONF_PASSWORD)
            if not password:
                raise
            LOGGER.debug("Token rejected; signing in again with the stored password")
            session = await self.client.login_password(self.config_entry.data[CONF_EMAIL], password)
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data={
                    **self.config_entry.data,
                    CONF_AUTH_TOKEN: session.auth_token,
                    CONF_REFRESH_TOKEN: session.refresh_token,
                },
            )
            return await call()
