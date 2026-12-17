"""Tests for the diagnostics queries, renamed fields, command settling and firmware versions."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import json
import logging
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_track_state_change_event
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
)
from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMockResponse
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.pawport.api import GRAPHQL_URL, strip_fields
from custom_components.pawport.const import (
    DIAGNOSTICS_MISSES,
    DOMAIN,
    DOOR_HEALTH_INTERVAL,
    SCAN_INTERVAL,
    SETTLE_POLLS,
    SETTLE_WINDOW,
    TAG_FIRMWARE_INTERVAL,
    TAG_SLEEP_INTERVAL,
)
from custom_components.pawport.models import DoorHealth, Tag, TagSleep, door_health_from_api

from .conftest import DOOR_ID, MATTER_CODE, TAG_ID, FakePawport, setup_entry

TAG_FIRMWARE = "update.biscuit_s_tag_firmware"
HEALTH = "binary_sensor.dog_door_self_check"
LAST_RESTART = "sensor.dog_door_last_restart"
LAST_REST = "sensor.biscuit_s_tag_last_rest"
RESTS_TODAY = "sensor.biscuit_s_tag_rests_today"
LOCK = "lock.dog_door"
COVER = "cover.dog_door"
SOUND = "switch.dog_door_sound"
ROAM = "switch.dog_door_roam_schedule_daytime"
NOW = datetime(2026, 12, 16, 5, 0, tzinfo=UTC)


async def tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, by: timedelta | float) -> None:
    freezer.tick(by if isinstance(by, timedelta) else timedelta(seconds=by))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def operations(pawport: FakePawport) -> list[str]:
    """Return every GraphQL operation sent so far, in order."""
    assert pawport.mocker is not None
    return [
        call[2]["operationName"]
        for call in pawport.mocker.mock_calls
        if str(call[1]) == GRAPHQL_URL and isinstance(call[2], dict)
    ]


def report(pawport: FakePawport) -> dict[str, Any]:
    """Return the door's mutable health report."""
    state: dict[str, Any] = pawport.context["doors"][0]["cloudProtocol"]["state"]
    return state


def graphql_error(message: str) -> AiohttpClientMockResponse:
    return AiohttpClientMockResponse(
        "post", GRAPHQL_URL, json={"errors": [{"message": message}], "data": None}
    )


def answer(data: dict[str, Any]) -> AiohttpClientMockResponse:
    return AiohttpClientMockResponse("post", GRAPHQL_URL, json={"data": data})


@pytest.fixture(autouse=True)
def _now(freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to(NOW)


# Tag firmware


async def test_tag_firmware(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, config_entry)
    state = hass.states.get(TAG_FIRMWARE)
    assert state.state == "off"
    assert state.attributes["installed_version"] == "3.0.19"
    assert state.attributes["latest_version"] == "3.0.19"
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, f"tag_{TAG_ID}"), config_entry.entry_id
    )
    assert device is not None
    assert device.sw_version == "3.0.19"


async def test_tag_firmware_update_available(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    pawport.context["tags"][0]["latestAvailableFirmwareVersion"] = "3.0.20"
    await setup_entry(hass, config_entry)
    state = hass.states.get(TAG_FIRMWARE)
    assert state.state == "on"
    assert state.attributes["latest_version"] == "3.0.20"


async def test_tag_firmware_without_latest_reads_up_to_date(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    pawport.context["tags"][0]["latestAvailableFirmwareVersion"] = None
    await setup_entry(hass, config_entry)
    state = hass.states.get(TAG_FIRMWARE)
    assert state.state == "off"
    assert state.attributes["latest_version"] == "3.0.19"


async def test_tag_firmware_only_for_tags_on_the_account(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    """A tag the firmware query lists but the main poll does not gets no entity."""
    pawport.overrides["tagFirmware"] = answer(
        {
            "userContext": {
                "tags": [
                    {"tagID": TAG_ID, "firmwareVersion": "3.0.19"},
                    {"tagID": "stray", "firmwareVersion": "1.0.0"},
                ]
            }
        }
    )
    await setup_entry(hass, config_entry)
    assert hass.states.get(TAG_FIRMWARE).state == "off"
    assert len(hass.states.async_all("update")) == 2  # the door's and this tag's


# Device firmware versions


async def test_device_firmware_follows_an_update(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A firmware update showed the old version on the device page until a restart."""
    await setup_entry(hass, config_entry)
    registry = dr.async_get(hass)
    door = (DOMAIN, DOOR_ID)
    device = registry.async_get_device_by_identifier(door, config_entry.entry_id)
    assert device.sw_version == "2.4.1"
    pawport.door_state()["firmwareVersion"] = "3.0.52"
    await tick(hass, freezer, SCAN_INTERVAL)
    device = registry.async_get_device_by_identifier(door, config_entry.entry_id)
    assert device.sw_version == "3.0.52"


async def test_device_firmware_keeps_a_version_when_none_is_reported(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    pawport.door_state()["firmwareVersion"] = None
    await tick(hass, freezer, SCAN_INTERVAL)
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, DOOR_ID), config_entry.entry_id
    )
    assert device.sw_version == "2.4.1"


# Door health


async def test_health_report_healthy(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, config_entry)
    state = hass.states.get(HEALTH)
    assert state.state == "off"
    assert state.attributes["door_health"] == "healthy"
    assert state.attributes["fault_mask"] == "0"
    assert "jammed" not in state.attributes


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"door_health": "degraded"}, "on"),
        ({"power_health": "fault"}, "on"),
        ({"active_fault_mask": "4"}, "on"),
        ({"active_fault_mask": 4}, "on"),
        ({"active_fault_mask": 4.0}, "on"),
        ({"active_fault_mask": "0x4"}, "on"),
        ({"active_fault_mask": "junk"}, "on"),
        ({"active_fault_mask": 0.5}, "on"),
        ({"active_fault_mask": "0x0"}, "off"),
        ({"active_fault_mask": "00"}, "off"),
        ({"active_fault_mask": 0.0}, "off"),
        ({"active_fault_mask": None}, "off"),
    ],
)
async def test_health_report_problem(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    change: dict[str, Any],
    expected: str,
) -> None:
    report(pawport).update(change)
    await setup_entry(hass, config_entry)
    assert hass.states.get(HEALTH).state == expected


async def test_unrecognised_health_value_logged_once(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    report(pawport)["door_health"] = "degraded"
    with caplog.at_level(logging.WARNING):
        await setup_entry(hass, config_entry)
        await tick(hass, freezer, DOOR_HEALTH_INTERVAL)
    assert caplog.text.count("door_health=degraded") == 1


async def test_door_without_a_report_gets_no_health_entities(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    """A door on older firmware sends no report; no entity reads unknown forever."""
    pawport.context["doors"][0]["cloudProtocol"] = None
    await setup_entry(hass, config_entry)
    assert hass.states.get(HEALTH) is None
    assert hass.states.get(LAST_RESTART) is None


async def test_stale_report_is_unknown(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The cloud keeps serving a report after the door stops talking."""
    await setup_entry(hass, config_entry)
    assert hass.states.get(HEALTH).state == "off"
    pawport.door_state()["lastHeartbeatAt"] = (NOW - timedelta(minutes=1)).isoformat()
    await tick(hass, freezer, timedelta(minutes=30))
    assert hass.states.get(HEALTH).state == "unknown"


async def test_report_without_heartbeat_is_still_judged(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    del pawport.door_state()["lastHeartbeatAt"]
    report(pawport)["door_health"] = "degraded"
    await setup_entry(hass, config_entry)
    assert hass.states.get(HEALTH).state == "on"


async def test_offline_door_health_is_unknown(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    pawport.door_state()["offlineSince"] = "2026-12-16T04:00:00.000Z"
    await setup_entry(hass, config_entry)
    assert hass.states.get(HEALTH).state == "unknown"


async def test_matter_code_never_reaches_states_or_diagnostics(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    hass_client: ClientSessionGenerator,
) -> None:
    await setup_entry(hass, config_entry)
    states = str([(s.entity_id, s.state, s.attributes) for s in hass.states.async_all()])
    assert MATTER_CODE not in states
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, config_entry)
    assert MATTER_CODE not in json.dumps(diagnostics, default=str)
    details = diagnostics["door_health"][DOOR_ID]["details"]
    assert details["latch_phase"] == "locked"
    assert details["authorized_identity_count"] == 2
    assert details["motor_admitted_open"] is True


# Last restart


async def test_last_restart(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """04:48:35 less 8955.398 s of uptime is 02:19:19.6, shown to the minute."""
    await setup_entry(hass, config_entry)
    assert hass.states.get(LAST_RESTART).state == "2026-12-16T02:19:00+00:00"

    # The same boot read later lands in the next minute: kept.
    report(pawport).update(updated_at="2026-12-16 04:49:36", power_observed_monotonic_ms="8975000")
    await tick(hass, freezer, DOOR_HEALTH_INTERVAL)
    assert hass.states.get(LAST_RESTART).state == "2026-12-16T02:19:00+00:00"

    # No uptime in a later report: the last value stands.
    report(pawport)["power_observed_monotonic_ms"] = None
    await tick(hass, freezer, DOOR_HEALTH_INTERVAL)
    assert hass.states.get(LAST_RESTART).state == "2026-12-16T02:19:00+00:00"

    # A new boot generation is a restart.
    pawport.door_state()["bootGeneration"] = "2"
    report(pawport).update(updated_at="2026-12-16 05:00:00", power_observed_monotonic_ms="60000")
    await tick(hass, freezer, DOOR_HEALTH_INTERVAL)
    assert hass.states.get(LAST_RESTART).state == "2026-12-16T04:59:00+00:00"


async def test_last_restart_corrects_a_wrong_first_reading(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A door whose clock was wrong right after booting reports a far-off time once."""
    report(pawport)["updated_at"] = "2026-12-16 00:00:00"
    await setup_entry(hass, config_entry)
    assert hass.states.get(LAST_RESTART).state == "2026-12-15T21:30:00+00:00"
    report(pawport)["updated_at"] = "2026-12-16 04:48:35"
    await tick(hass, freezer, DOOR_HEALTH_INTERVAL)
    assert hass.states.get(LAST_RESTART).state == "2026-12-16T02:19:00+00:00"


async def test_last_restart_without_a_boot_generation(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    del pawport.door_state()["bootGeneration"]
    del report(pawport)["boot_generation"]
    await setup_entry(hass, config_entry)
    assert hass.states.get(LAST_RESTART).state == "2026-12-16T02:19:00+00:00"
    # A minute's wobble is not a restart.
    report(pawport).update(updated_at="2026-12-16 04:49:36", power_observed_monotonic_ms="8975000")
    await tick(hass, freezer, DOOR_HEALTH_INTERVAL)
    assert hass.states.get(LAST_RESTART).state == "2026-12-16T02:19:00+00:00"


@pytest.mark.parametrize(
    ("generation", "expected"),
    [
        # The same boot, read a minute off from when it was stored: kept.
        ("16973971381026981907", "2026-12-16T02:18:00+00:00"),
        # Another boot (or a stored generation that is not text): replaced.
        ("1", "2026-12-16T02:19:00+00:00"),
        (5, "2026-12-16T02:19:00+00:00"),
    ],
)
async def test_last_restart_survives_a_restart(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    generation: Any,
    expected: str,
) -> None:
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(LAST_RESTART, "2026-12-16T02:18:00+00:00"),
                {"generation": generation, "booted_at": "2026-12-16T02:18:00+00:00"},
            )
        ],
    )
    await setup_entry(hass, config_entry)
    assert hass.states.get(LAST_RESTART).state == expected


def test_health_parsing_edge_cases() -> None:
    """The report arrives decoded or as text; anything malformed costs only its field."""
    now = datetime(2026, 12, 16, 5, tzinfo=UTC)
    state = {
        "updated_at": "2026-12-16 04:48:35",
        "power_observed_monotonic_ms": 60000,
        "door_health": "healthy",
    }
    as_text = door_health_from_api(
        {"doors": [{"doorID": "d", "cloudProtocol": json.dumps({"state": state})}]}
    )["d"]
    assert as_text.health == {"door_health": "healthy"}
    assert as_text.booted_at == datetime(2026, 12, 16, 4, 47, tzinfo=UTC)
    assert as_text.problem(now) is False

    for cloud_protocol in ("not json", "[1]", 7, {"state": "not json"}):
        health = door_health_from_api({"doors": [{"doorID": "d", "cloudProtocol": cloud_protocol}]})
        assert health["d"] == DoorHealth("d", {}, None, None, None)
        assert health["d"].problem(now) is None
        assert health["d"].has_report is False

    for uptime in (-1, "-1", "abc", "²", "١٢", True, 10**15, float("nan"), float("inf")):
        door = {
            "doorID": "d",
            "cloudProtocol": {"state": {**state, "power_observed_monotonic_ms": uptime}},
        }
        assert door_health_from_api({"doors": [door]})["d"].booted_at is None

    # NaN and Infinity also arrive through the JSON text, and cost one door only.
    good = {"doorID": "b", "cloudProtocol": {"state": {"door_health": "healthy"}}}
    for text in (
        '{"state": {"power_observed_monotonic_ms": NaN, "updated_at": "2026-12-16 04:48:35"}}',
        '{"state": {"power_observed_monotonic_ms": 1e400, "updated_at": "2026-12-16 04:48:35"}}',
    ):
        health = door_health_from_api({"doors": [{"doorID": "a", "cloudProtocol": text}, good]})
        assert health["a"].booted_at is None
        assert health["b"].problem(now) is False

    # Uptime reaching back past year 1.
    early = {"updated_at": "0001-01-01 00:00:01", "power_observed_monotonic_ms": 5000}
    health = door_health_from_api({"doors": [{"doorID": "d", "cloudProtocol": {"state": early}}]})
    assert health["d"].booted_at is None

    # A health field that is not text is no reading.
    health = door_health_from_api(
        {"doors": [{"doorID": "d", "cloudProtocol": {"state": {"door_health": True}}}]}
    )
    assert health["d"].health == {}

    # A report nothing can be built from is skipped, and the other doors kept.
    class Exploding(dict[str, Any]):
        def get(self, key: str, default: Any = None) -> Any:
            if key == "cloudProtocol":
                raise TypeError(key)
            return super().get(key, default)

    health = door_health_from_api({"doors": [Exploding(doorID="x"), good]})
    assert list(health) == ["b"]

    # Entries without an ID are skipped.
    assert door_health_from_api({"doors": [{"cloudProtocol": {}}, "x"], "doorStates": ["x"]}) == {}


# Tag rests


async def test_tag_rests(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to("2026-10-06T19:00:00+00:00")  # noon in the pet's home
    await setup_entry(hass, config_entry)
    assert hass.states.get(LAST_REST).state == "2026-10-06T17:44:09+00:00"
    assert hass.states.get(RESTS_TODAY).state == "2"
    # Past midnight in the pet's home (07:00 UTC), yesterday's rests don't count.
    await tick(hass, freezer, timedelta(hours=13))
    assert hass.states.get(RESTS_TODAY).state == "0"


async def test_tag_without_sleep_mode_gets_no_rest_sensors(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    pawport.sleep[TAG_ID]["sleepModeSupport"] = "UNSUPPORTED"
    await setup_entry(hass, config_entry)
    assert hass.states.get(LAST_REST) is None
    assert hass.states.get(RESTS_TODAY) is None


async def test_tag_rest_history_missing_tag(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    del pawport.sleep[TAG_ID]
    await setup_entry(hass, config_entry)
    assert hass.states.get(LAST_REST) is None
    assert hass.states.get(LOCK).state == "locked"


def test_tag_sleep_parsing() -> None:
    sleep = TagSleep.from_api({"tagID": "t", "sleepHistory": "junk", "sleepModeSupport": 3})
    assert sleep.rests == ()
    assert sleep.last_rest is None
    assert sleep.supported is None
    assert sleep.enabled is None


# Diagnostics run beside the main poll and fail on their own


@pytest.mark.parametrize("operation", ["tagFirmware", "doorHealth"])
async def test_a_failing_diagnostics_query_costs_only_its_entities(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    operation: str,
) -> None:
    pawport.overrides[operation] = graphql_error("Internal server error")
    await setup_entry(hass, config_entry)
    assert hass.states.get(LOCK).state == "locked"
    failing = [TAG_FIRMWARE] if operation == "tagFirmware" else [HEALTH, LAST_RESTART]
    working = [HEALTH, LAST_RESTART] if operation == "tagFirmware" else [TAG_FIRMWARE]
    # Never answered, so never created.
    assert all(hass.states.get(e) is None for e in failing)
    assert all(hass.states.get(e).state != "unavailable" for e in working)

    # It answers on the next poll, not an interval later.
    del pawport.overrides[operation]
    await tick(hass, freezer, SCAN_INTERVAL)
    assert all(hass.states.get(e).state != "unavailable" for e in failing)

    # It breaks for good: the last answer holds through the first misses, then
    # the entities read unavailable, never a stale value, logged once.
    pawport.overrides[operation] = graphql_error("Internal server error")
    caplog.clear()
    interval = TAG_FIRMWARE_INTERVAL if operation == "tagFirmware" else DOOR_HEALTH_INTERVAL
    with caplog.at_level(logging.INFO):
        await tick(hass, freezer, interval)
        for _ in range(DIAGNOSTICS_MISSES - 2):
            await tick(hass, freezer, SCAN_INTERVAL)
        assert all(hass.states.get(e).state != "unavailable" for e in failing)
        await tick(hass, freezer, SCAN_INTERVAL)
        assert all(hass.states.get(e).state == "unavailable" for e in failing)
        await tick(hass, freezer, SCAN_INTERVAL)
    assert caplog.text.count("unavailable: ") == 1
    assert hass.states.get(LOCK).state == "locked"

    # Down, it is retried at its own interval, not every poll.
    sent = operations(pawport).count(operation)
    for _ in range(3):
        await tick(hass, freezer, SCAN_INTERVAL)
    assert operations(pawport).count(operation) == sent

    # And back.
    del pawport.overrides[operation]
    caplog.clear()
    with caplog.at_level(logging.INFO):
        await tick(hass, freezer, interval)
    assert all(hass.states.get(e).state != "unavailable" for e in failing)
    assert caplog.text.count("available again") == 1


async def test_a_parser_error_costs_only_its_entities(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not only API errors: a bug parsing a reshaped answer must not stop the poll."""

    def broken(_context: dict[str, Any]) -> dict[str, Any]:
        raise TypeError("reshaped")

    monkeypatch.setattr("custom_components.pawport.coordinator.door_health_from_api", broken)
    await setup_entry(hass, config_entry)
    assert hass.states.get(LOCK).state == "locked"
    assert hass.states.get(HEALTH) is None
    assert hass.states.get(TAG_FIRMWARE).state == "off"


async def test_the_main_poll_never_waits_for_diagnostics(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await setup_entry(hass, config_entry)
    coordinator = config_entry.runtime_data
    gate = asyncio.Event()
    original = coordinator.client.get_door_health

    async def slow() -> dict[str, Any]:
        await gate.wait()
        return await original()

    monkeypatch.setattr(coordinator.client, "get_door_health", slow)
    freezer.tick(DOOR_HEALTH_INTERVAL)
    pawport.door_state()["doorLocked"] = 0
    await coordinator.async_refresh()
    assert hass.states.get(LOCK).state == "unlocked"
    gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(HEALTH).state == "off"


async def test_a_hanging_diagnostics_query_times_out(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "custom_components.pawport.coordinator.DIAGNOSTICS_TIMEOUT", timedelta(seconds=0.01)
    )

    async def hang() -> dict[str, Any]:
        await asyncio.sleep(3600)
        return {}  # pragma: no cover

    await setup_entry(hass, config_entry)
    coordinator = config_entry.runtime_data
    monkeypatch.setattr(coordinator.client, "get_tag_firmware", hang)
    diagnostic = coordinator._diagnostics["tag_firmware"]
    diagnostic.due = 0
    await coordinator.async_refresh()
    # Let the query start and arm its timeout, then move the frozen clock past it.
    for _ in range(3):
        await asyncio.sleep(0)
    await tick(hass, freezer, 1)
    assert diagnostic.misses == 1
    assert hass.states.get(LOCK).state == "locked"


async def test_diagnostics_intervals(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    assert operations(pawport).count("doorHealth") == 1
    await tick(hass, freezer, SCAN_INTERVAL)
    assert operations(pawport).count("authDataGet") == 2
    assert operations(pawport).count("doorHealth") == 1
    await tick(hass, freezer, DOOR_HEALTH_INTERVAL)
    assert operations(pawport).count("doorHealth") == 2
    assert operations(pawport).count("tagSleepHistory") == 1
    assert operations(pawport).count("tagFirmware") == 1
    await tick(hass, freezer, TAG_SLEEP_INTERVAL)
    assert operations(pawport).count("tagSleepHistory") == 2
    await tick(hass, freezer, TAG_FIRMWARE_INTERVAL)
    assert operations(pawport).count("tagFirmware") == 2


async def test_diagnostics_survive_a_failed_main_poll(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    pawport.overrides["authDataGet"] = graphql_error("Internal server error")
    await tick(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(HEALTH).state == "unavailable"
    del pawport.overrides["authDataGet"]
    await tick(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(HEALTH).state == "off"


# A field Pawport renames or removes


async def test_a_renamed_field_costs_only_what_reads_it(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pawport.unknown_fields = {"isOnline": "Tag", "emailAddress": "Profile"}
    # The cloud no longer has the field, so it can't send it either.
    del pawport.context["tags"][0]["isOnline"]
    with caplog.at_level(logging.WARNING):
        await setup_entry(hass, config_entry)
        await tick(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(LOCK).state == "locked"
    assert hass.states.get("sensor.biscuit_last_trip").state != "unavailable"
    assert hass.states.get("binary_sensor.biscuit_s_tag_connectivity").state == "unknown"
    assert caplog.text.count("Tag.isOnline") == 1
    sent = [c[2]["query"] for c in pawport.mocker.mock_calls if isinstance(c[2], dict)]
    assert "isOnline" not in sent[-1]
    assert caplog.text.count("Profile.emailAddress") == 1


async def test_too_many_renamed_fields_fail_the_poll(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    """Each answer names one field; past the retry limit the poll fails as before."""
    pawport.unknown_fields = {
        "isOnline": "Tag",
        "batteryVoltageMillivolts": "Tag",
        "chargerDetails": "DoorState",
        "speakerVolume": "DoorState",
    }
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


QUERY = "query q($tagID: String!) { a { tag(tagID: $tagID) { tagID name ledColor { red } } } }"


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        ({"ledColor"}, "query q($tagID: String!) { a { tag(tagID: $tagID) { tagID name  } } }"),
        (
            {"tagID"},
            "query q($tagID: String!) { a { tag(tagID: $tagID) {  name ledColor { red } } } }",
        ),
        ({"name", "ledColor"}, "query q($tagID: String!) { a { tag(tagID: $tagID) { tagID   } } }"),
        # Nothing left to read: the read fails, as it would have anyway.
        ({"tagID", "name", "ledColor"}, "query "),
        ({"tag"}, "query "),
        ({"absent"}, QUERY),
    ],
)
def test_strip_fields(names: set[str], expected: str) -> None:
    assert strip_fields(QUERY, names) == expected


def test_strip_fields_unbalanced() -> None:
    assert strip_fields("{ a b { c", {"b"}) == "{ a "


# Settling after a command


async def lock(hass: HomeAssistant, service: str) -> None:
    await hass.services.async_call("lock", service, {ATTR_ENTITY_ID: LOCK}, blocking=True)


async def test_lock_reads_unlocking_until_the_cloud_reports_it(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    pawport.lagging = True
    await lock(hass, "unlock")
    assert hass.states.get(LOCK).state == "unlocking"

    # The cloud catches up a second later; the first follow-up poll sees it,
    # through the lighter door-only read.
    pawport.door_state()["doorLocked"] = 0
    before = operations(pawport).count("authDataGet")
    await tick(hass, freezer, SETTLE_POLLS[0])
    assert hass.states.get(LOCK).state == "unlocked"
    assert operations(pawport).count("mobileDoorLiveSnapshot") == 1
    assert operations(pawport).count("authDataGet") == before

    # Nothing is waiting any more, so no further follow-up polls.
    await tick(hass, freezer, SETTLE_POLLS[-1])
    assert operations(pawport).count("mobileDoorLiveSnapshot") == 1


async def test_lock_falls_back_when_the_cloud_never_reports_it(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    pawport.lagging = True
    await lock(hass, "unlock")
    elapsed = 0
    for delay in SETTLE_POLLS:
        await tick(hass, freezer, delay - elapsed)
        elapsed = delay
        assert hass.states.get(LOCK).state == "unlocking"
    assert operations(pawport).count("mobileDoorLiveSnapshot") == len(SETTLE_POLLS)
    await tick(hass, freezer, SETTLE_WINDOW + 1 - elapsed)
    assert hass.states.get(LOCK).state == "locked"


async def test_a_command_that_lands_at_once_needs_no_follow_ups(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    await lock(hass, "unlock")
    assert hass.states.get(LOCK).state == "unlocked"
    await tick(hass, freezer, SETTLE_WINDOW + 1)
    assert "mobileDoorLiveSnapshot" not in operations(pawport)


async def test_snapshot_failure_falls_back_to_a_full_poll(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    pawport.overrides["mobileDoorLiveSnapshot"] = graphql_error("Internal server error")
    pawport.lagging = True
    await lock(hass, "unlock")
    pawport.door_state()["doorLocked"] = 0
    before = operations(pawport).count("authDataGet")
    await tick(hass, freezer, SETTLE_POLLS[0])
    assert operations(pawport).count("authDataGet") == before + 1
    assert hass.states.get(LOCK).state == "unlocked"


async def test_snapshot_without_doors_falls_back(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    pawport.overrides["mobileDoorLiveSnapshot"] = answer({"mobileDoorLiveSnapshot": None})
    pawport.lagging = True
    await lock(hass, "unlock")
    pawport.door_state()["doorLocked"] = 0
    await tick(hass, freezer, SETTLE_POLLS[0])
    assert hass.states.get(LOCK).state == "unlocked"


async def test_snapshot_skips_doors_it_does_not_list(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    pawport.overrides["mobileDoorLiveSnapshot"] = answer(
        {"mobileDoorLiveSnapshot": {"doors": [{"doorID": "other", "state": {}}, "x"]}}
    )
    pawport.lagging = True
    await lock(hass, "unlock")
    await tick(hass, freezer, SETTLE_POLLS[0])
    assert hass.states.get(LOCK).state == "unlocking"


async def test_schedule_commands_settle_with_a_full_poll(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Schedules are not door state, so the door-only read cannot confirm them."""
    await setup_entry(hass, config_entry)
    # Accepted, but the cloud has not caught up yet.
    pawport.overrides["doorOpenScheduleEnabledSet"] = answer({"doorOpenScheduleEnabledSet": True})
    await hass.services.async_call("switch", "turn_on", {ATTR_ENTITY_ID: ROAM}, blocking=True)
    assert hass.states.get(ROAM).state == "on"
    before = operations(pawport).count("authDataGet")
    await tick(hass, freezer, SETTLE_POLLS[0])
    assert operations(pawport).count("authDataGet") == before + 1
    assert "mobileDoorLiveSnapshot" not in operations(pawport)
    await tick(hass, freezer, SETTLE_WINDOW + 1)
    assert hass.states.get(ROAM).state == "off"


async def test_an_old_window_never_ends_a_later_command_in_flight(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await setup_entry(hass, config_entry)
    await lock(hass, "unlock")
    await tick(hass, freezer, SETTLE_WINDOW - 1)

    coordinator = config_entry.runtime_data
    gate = asyncio.Event()
    original = coordinator.client.set_locked

    async def slow(door_id: str, locked: bool) -> None:
        await gate.wait()
        await original(door_id, locked)

    monkeypatch.setattr(coordinator.client, "set_locked", slow)
    pawport.lagging = True
    task = hass.async_create_task(lock(hass, "lock"))
    for _ in range(5):
        await asyncio.sleep(0)
    assert hass.states.get(LOCK).state == "locking"
    # The first command's window and its last update pass while the second
    # command is still being sent.
    freezer.tick(timedelta(seconds=3))
    async_fire_time_changed(hass)
    for _ in range(5):
        await asyncio.sleep(0)
    assert hass.states.get(LOCK).state == "locking"
    gate.set()
    await task
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_no_stale_flicker_at_the_last_follow_up(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    seen: list[str] = []
    async_track_state_change_event(hass, [LOCK], lambda e: seen.append(e.data["new_state"].state))
    pawport.lagging = True
    await lock(hass, "unlock")
    await tick(hass, freezer, SETTLE_POLLS[-2])
    pawport.door_state()["doorLocked"] = 0
    await tick(hass, freezer, SETTLE_POLLS[-1] - SETTLE_POLLS[-2])
    assert seen[-1] == "unlocked"
    assert "locked" not in seen, seen


async def test_an_external_change_after_confirmation_shows(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    pawport.lagging = True
    await lock(hass, "unlock")
    pawport.door_state()["doorLocked"] = 0
    await tick(hass, freezer, SETTLE_POLLS[0])
    assert hass.states.get(LOCK).state == "unlocked"
    pawport.door_state()["doorLocked"] = 1  # locked at the keypad
    await tick(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(LOCK).state == "locked"


async def test_one_entity_never_stretches_another_s_wait(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    pawport.lagging = True
    await lock(hass, "unlock")
    await tick(hass, freezer, SETTLE_WINDOW - 2)
    await hass.services.async_call("switch", "turn_off", {ATTR_ENTITY_ID: SOUND}, blocking=True)
    await tick(hass, freezer, 3)
    assert hass.states.get(LOCK).state == "locked"
    assert hass.states.get(SOUND).state == "off"


async def test_failed_lock_command_shows_the_real_state(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, config_entry)
    pawport.overrides["sendDoorCommand"] = answer({"sendDoorCommand": False})
    with pytest.raises(HomeAssistantError):
        await lock(hass, "unlock")
    assert hass.states.get(LOCK).state == "locked"


async def test_command_already_in_effect_shows_no_transition(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    pawport.lagging = True
    await lock(hass, "lock")
    assert hass.states.get(LOCK).state == "locked"
    await tick(hass, freezer, SETTLE_WINDOW + 1)
    assert "mobileDoorLiveSnapshot" not in operations(pawport)


@pytest.mark.parametrize(
    ("service", "indicator", "landing", "moving", "landed", "final"),
    [
        ("open_cover", 36, "opening", 33, 35, "open"),
        ("close_cover", 35, "closing", 34, 36, "closed"),
    ],
)
async def test_cover_reads_moving_until_the_cloud_reports_it(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    service: str,
    indicator: int,
    landing: str,
    moving: int,
    landed: int,
    final: str,
) -> None:
    pawport.door_state()["doorActivityIndicator"] = indicator
    await setup_entry(hass, config_entry)
    pawport.lagging = True
    await hass.services.async_call("cover", service, {ATTR_ENTITY_ID: COVER}, blocking=True)
    assert hass.states.get(COVER).state == landing
    pawport.door_state()["doorActivityIndicator"] = moving
    await tick(hass, freezer, SETTLE_POLLS[0])
    assert hass.states.get(COVER).state == landing
    pawport.door_state()["doorActivityIndicator"] = landed
    await tick(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(COVER).state == final


async def test_cover_motion_wins_over_a_landing_command(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Asked to close, the door reports itself opening: it reads opening, not both."""
    pawport.door_state()["doorActivityIndicator"] = 35  # open
    await setup_entry(hass, config_entry)
    pawport.lagging = True
    await hass.services.async_call("cover", "close_cover", {ATTR_ENTITY_ID: COVER}, blocking=True)
    assert hass.states.get(COVER).state == "closing"
    pawport.door_state()["doorActivityIndicator"] = 33  # opening
    await tick(hass, freezer, SETTLE_POLLS[0])
    assert hass.states.get(COVER).state == "opening"


@pytest.mark.parametrize(
    ("entity_id", "domain", "service", "data", "field", "new", "shown"),
    [
        (SOUND, "switch", "turn_off", {}, "soundEnabled", False, "off"),
        ("number.dog_door_volume", "number", "set_value", {"value": 5}, "speakerVolume", 5, "5"),
        (
            "select.dog_door_time_to_close",
            "select",
            "select_option",
            {"option": "30"},
            "openTime",
            30,
            "30",
        ),
    ],
)
async def test_settings_show_the_new_value_while_it_lands(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    entity_id: str,
    domain: str,
    service: str,
    data: dict[str, Any],
    field: str,
    new: Any,
    shown: str,
) -> None:
    await setup_entry(hass, config_entry)
    old = hass.states.get(entity_id).state
    pawport.lagging = True
    await hass.services.async_call(
        domain, service, {ATTR_ENTITY_ID: entity_id, **data}, blocking=True
    )
    assert hass.states.get(entity_id).state == shown
    # Never confirmed: the cloud's value is back once the window closes.
    await tick(hass, freezer, SETTLE_WINDOW + 1)
    assert hass.states.get(entity_id).state == old
    # Confirmed later: shown from the cloud.
    pawport.door_state()[field] = new
    await tick(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(entity_id).state == shown


@pytest.mark.parametrize(
    ("entity_id", "operation"),
    [
        ("switch.dog_door_schedule_night", "doorLockScheduleEnabledSet"),
        ("switch.dog_door_light_schedule", "doorLightScheduleEnabledSet"),
        (ROAM, "doorOpenScheduleEnabledSet"),
    ],
)
async def test_failed_schedule_change_shows_the_real_state(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    entity_id: str,
    operation: str,
) -> None:
    await setup_entry(hass, config_entry)
    old = hass.states.get(entity_id).state
    pawport.overrides[operation] = answer({operation: False})
    service = "turn_off" if old == "on" else "turn_on"
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "switch", service, {ATTR_ENTITY_ID: entity_id}, blocking=True
        )
    assert hass.states.get(entity_id).state == old


async def test_sensor_module_firmware(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, config_entry)
    state = hass.states.get("binary_sensor.dog_door_inside_sensor")
    assert state.attributes["firmware_version"] == "2.2.7"


def test_tag_battery_from_millivolts() -> None:
    tag = Tag.from_api({"tagID": "t", "batteryLevel": None, "batteryVoltageMillivolts": 3034})
    assert tag.battery_voltage == 3.034
    tag = Tag.from_api({"tagID": "t", "batteryLevel": None, "batteryVoltageMillivolts": True})
    assert tag.battery_voltage is None


@pytest.mark.parametrize(
    ("field", "type_name"),
    [
        # Selected on doors, pets, tags and schedules: which one is unknown.
        ("name", "Pet"),
        # An ID, or the doors themselves: the read would mean something else.
        ("petID", "Pet"),
        ("doorStates", "UserContext"),
    ],
)
async def test_fields_that_cannot_be_left_out_fail_the_poll(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    field: str,
    type_name: str,
) -> None:
    pawport.unknown_fields = {field: type_name}
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_a_left_out_field_raises_a_repair(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    from homeassistant.helpers import issue_registry as ir

    pawport.unknown_fields = {"isOnline": "Tag"}
    del pawport.context["tags"][0]["isOnline"]
    await setup_entry(hass, config_entry)
    issue_id = f"field_dropped_{config_entry.entry_id}_Tag_isOnline"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_placeholders == {"field": "Tag.isOnline"}

    # A restart reads every field afresh; the issue goes once it answers again.
    pawport.unknown_fields = {}
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_nothing_is_removed_while_a_field_is_left_out(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A schedule or device missing from a read that left a field out may only be unread."""
    from homeassistant.helpers import entity_registry as er

    await setup_entry(hass, config_entry)
    registry = er.async_get(hass)
    assert registry.async_get(ROAM) is not None
    # openSchedules is renamed: the read leaves it out, so no roam schedules.
    pawport.unknown_fields = {"openSchedules": "Door"}
    del pawport.context["doors"][0]["openSchedules"]
    await tick(hass, freezer, SCAN_INTERVAL)
    assert registry.async_get(ROAM) is not None
    assert hass.states.get(ROAM).state == "unavailable"

    # Nor are devices removed at the next start.
    pawport.context["pets"] = []
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    pet = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, "pet_pet-1"), config_entry.entry_id
    )
    assert pet is not None


async def test_sleep_mode_sensor(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    assert hass.states.get("binary_sensor.biscuit_s_tag_sleep_mode").state == "on"
    pawport.sleep[TAG_ID]["sleepModeEnabled"] = False
    await tick(hass, freezer, TAG_SLEEP_INTERVAL)
    assert hass.states.get("binary_sensor.biscuit_s_tag_sleep_mode").state == "off"


async def test_rests_today_resets_at_midnight(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to("2026-10-06T19:00:00+00:00")
    await setup_entry(hass, config_entry)
    state = hass.states.get(RESTS_TODAY)
    assert state.attributes["state_class"] == "total"
    assert datetime.fromisoformat(state.attributes["last_reset"]) == datetime(
        2026, 10, 6, 7, tzinfo=UTC
    )


async def test_one_tag_failing_keeps_the_others(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    second = {**pawport.context["tags"][0], "tagID": "tag-2", "name": "Second tag"}
    pawport.context["tags"].append(second)
    # No entry for tag-2 in the fake's sleep data: its query answers no tag.
    await setup_entry(hass, config_entry)
    assert hass.states.get(LAST_REST).state != "unavailable"
    assert hass.states.get("sensor.second_tag_last_rest") is None


async def test_tag_firmware_waits_for_a_version(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    pawport.context["tags"][0]["firmwareVersion"] = None
    await setup_entry(hass, config_entry)
    assert hass.states.get(TAG_FIRMWARE) is None
