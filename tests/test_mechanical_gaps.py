"""Tests from the mechanical gate: each kills a mutant the rest of the suite missed."""

from __future__ import annotations

from datetime import timedelta
import json

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
)
from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMockResponse
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.pawport.api import GRAPHQL_URL, PawportApiError, PawportClient
from custom_components.pawport.const import (
    DOMAIN,
    DOOR_HEALTH_INTERVAL,
    SCAN_INTERVAL,
    SETTLE_POLLS,
)
from custom_components.pawport.models import HEALTH_STALE_AFTER, tag_firmware_from_api

from .conftest import MATTER_CODE, FakePawport, setup_entry
from .test_api import client  # noqa: F401
from .test_diagnostics_queries import (
    COVER,
    HEALTH,
    LAST_RESTART,
    LOCK,
    NOW,
    answer,
    graphql_error,
    lock,
    operations,
    report,
    tick,
)

ROAM = "switch.dog_door_roam_schedule_daytime"
NIGHT = "switch.dog_door_schedule_night"
LIGHT = "light.dog_door_lights"
INSIDE_SENSOR = "binary_sensor.dog_door_inside_sensor"


@pytest.fixture(autouse=True)
def _now(freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to(NOW)


async def _tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, by: timedelta) -> None:
    freezer.tick(by)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_the_doors_are_never_left_out(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    pawport.unknown_fields = {"doors": "UserContext"}
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_a_field_the_query_does_not_select_is_not_left_out(
    client: PawportClient,  # noqa: F811
    pawport: FakePawport,
) -> None:
    """A field the server names but the query never selects can't be stripped."""
    pawport.overrides["authDataGet"] = AiohttpClientMockResponse(
        "post",
        GRAPHQL_URL,
        json={"errors": [{"message": 'Cannot query field "ghost" on type "Door".'}]},
    )
    with pytest.raises(PawportApiError, match="ghost"):
        await client.get_user_context()
    assert client.dropped_fields() == {}


async def test_a_diagnostics_field_left_out_raises_a_repair_at_once(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    pawport.unknown_fields = {"bootGeneration": "DoorState"}
    await setup_entry(hass, config_entry)
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"field_dropped_{config_entry.entry_id}_DoorState_bootGeneration"
    )
    assert issue is not None


async def test_a_field_left_out_later_raises_a_repair_on_that_poll(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    pawport.unknown_fields = {"isOnline": "Tag"}
    del pawport.context["tags"][0]["isOnline"]
    await _tick(hass, freezer, SCAN_INTERVAL)
    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, f"field_dropped_{config_entry.entry_id}_Tag_isOnline"
        )
        is not None
    )


async def test_a_diagnostics_field_left_out_does_not_block_removals(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Only a field left out of the main read can hide something; others don't."""
    pawport.unknown_fields = {"bootGeneration": "DoorState"}
    await setup_entry(hass, config_entry)
    registry = er.async_get(hass)
    assert registry.async_get(ROAM) is not None
    pawport.context["doors"][0]["openSchedules"] = []
    await _tick(hass, freezer, SCAN_INTERVAL)
    assert registry.async_get(ROAM) is None


async def test_a_schedule_waiting_makes_the_follow_up_a_full_poll(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """With a lock and a schedule both waiting, only the full poll can confirm both."""
    await setup_entry(hass, config_entry)
    pawport.lagging = True
    pawport.overrides["doorOpenScheduleEnabledSet"] = answer({"doorOpenScheduleEnabledSet": True})
    await lock(hass, "unlock")
    await hass.services.async_call("switch", "turn_on", {ATTR_ENTITY_ID: ROAM}, blocking=True)
    before = operations(pawport).count("authDataGet")
    await tick(hass, freezer, SETTLE_POLLS[0])
    assert operations(pawport).count("authDataGet") == before + 1
    assert "mobileDoorLiveSnapshot" not in operations(pawport)


async def test_a_snapshot_never_marks_a_failed_poll_good(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    pawport.lagging = True
    pawport.overrides["authDataGet"] = graphql_error("Internal server error")
    await lock(hass, "unlock")
    assert hass.states.get(LOCK).state == "unavailable"
    await tick(hass, freezer, SETTLE_POLLS[0])
    assert hass.states.get(LOCK).state == "unavailable"


async def test_a_report_exactly_at_the_stale_limit_is_still_judged(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    report(pawport)["door_health"] = "degraded"
    pawport.door_state()["lastHeartbeatAt"] = NOW.isoformat()
    freezer.move_to(NOW + HEALTH_STALE_AFTER - DOOR_HEALTH_INTERVAL)
    await tick(hass, freezer, DOOR_HEALTH_INTERVAL)
    assert hass.states.get(HEALTH).state == "on"


def test_an_empty_tag_firmware_version_is_none() -> None:
    firmware = tag_firmware_from_api(
        {"tags": [{"tagID": "t", "firmwareVersion": "", "latestAvailableFirmwareVersion": ""}]}
    )
    assert firmware["t"].version is None
    assert firmware["t"].latest_version is None


async def test_only_listed_report_fields_reach_diagnostics(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    hass_client: ClientSessionGenerator,
) -> None:
    """The allowlist, not the key name, keeps anything else in the report out."""
    report(pawport)["pairing_code"] = MATTER_CODE
    await setup_entry(hass, config_entry)
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, config_entry)
    # The fake answers every read with the whole context, so check the parsed part.
    assert MATTER_CODE not in json.dumps(diagnostics["door_health"], default=str)


async def test_last_restart_keeps_its_value_when_the_generation_goes_missing(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    assert hass.states.get(LAST_RESTART).state == "2026-12-16T02:19:00+00:00"
    del pawport.door_state()["bootGeneration"]
    del report(pawport)["boot_generation"]
    report(pawport).update(updated_at="2026-12-16 04:49:36", power_observed_monotonic_ms="8975000")
    await tick(hass, freezer, DOOR_HEALTH_INTERVAL)
    assert hass.states.get(LAST_RESTART).state == "2026-12-16T02:19:00+00:00"


async def test_a_restored_tag_value_that_is_not_a_number_is_ignored(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    pawport.context["tags"][0]["batteryLevel"] = 1
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State("sensor.biscuit_s_tag_battery", "junk"),
                {"native_value": "junk", "native_unit_of_measurement": "%"},
            )
        ],
    )
    await setup_entry(hass, config_entry)
    assert hass.states.get("sensor.biscuit_s_tag_battery").state == "unknown"


async def test_a_sensor_module_is_unavailable_while_the_poll_fails(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    assert hass.states.get(INSIDE_SENSOR).state == "on"
    pawport.overrides["authDataGet"] = graphql_error("Internal server error")
    await tick(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(INSIDE_SENSOR).state == "unavailable"


async def test_a_lock_schedule_settles_with_a_full_poll(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    pawport.overrides["doorLockScheduleEnabledSet"] = answer({"doorLockScheduleEnabledSet": True})
    await hass.services.async_call("switch", "turn_off", {ATTR_ENTITY_ID: NIGHT}, blocking=True)
    assert hass.states.get(NIGHT).state == "off"
    await tick(hass, freezer, SETTLE_POLLS[0])
    assert "mobileDoorLiveSnapshot" not in operations(pawport)


async def test_a_settled_light_stops_the_follow_up_polls(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    pawport.lagging = True
    await hass.services.async_call("light", "turn_off", {ATTR_ENTITY_ID: LIGHT}, blocking=True)
    pawport.door_state()["ledEnabled"] = False
    await tick(hass, freezer, SETTLE_POLLS[0])
    assert hass.states.get(LIGHT).state == "off"
    assert operations(pawport).count("mobileDoorLiveSnapshot") == 1
    await tick(hass, freezer, SETTLE_POLLS[-1])
    assert operations(pawport).count("mobileDoorLiveSnapshot") == 1


async def test_a_second_light_command_keeps_the_first_one_s_wait(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, config_entry)
    pawport.lagging = True
    await hass.services.async_call(
        "light", "turn_on", {ATTR_ENTITY_ID: LIGHT, "rgb_color": (255, 0, 0)}, blocking=True
    )
    await hass.services.async_call(
        "light", "turn_on", {ATTR_ENTITY_ID: LIGHT, "brightness": 255}, blocking=True
    )
    assert hass.states.get(LIGHT).attributes["rgb_color"] == (255, 0, 0)


async def test_a_failed_light_command_keeps_an_earlier_wait(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, config_entry)
    pawport.lagging = True
    await hass.services.async_call(
        "light", "turn_on", {ATTR_ENTITY_ID: LIGHT, "rgb_color": (255, 0, 0)}, blocking=True
    )
    pawport.overrides["sendDoorCommand"] = graphql_error("Internal server error")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "light", "turn_on", {ATTR_ENTITY_ID: LIGHT, "brightness": 255}, blocking=True
        )
    assert hass.states.get(LIGHT).attributes["rgb_color"] == (255, 0, 0)


async def test_opening_a_door_already_opening_waits_for_nothing(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    pawport.door_state()["doorActivityIndicator"] = 33  # opening
    await setup_entry(hass, config_entry)
    pawport.lagging = True
    await hass.services.async_call("cover", "open_cover", {ATTR_ENTITY_ID: COVER}, blocking=True)
    await tick(hass, freezer, SETTLE_POLLS[-1])
    assert "mobileDoorLiveSnapshot" not in operations(pawport)
