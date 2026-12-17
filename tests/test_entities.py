"""Tests for the door entities and diagnostics."""

from __future__ import annotations

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.cover import (
    DOMAIN as COVER_DOMAIN,
    SERVICE_CLOSE_COVER,
    SERVICE_OPEN_COVER,
)
from homeassistant.components.lock import DOMAIN as LOCK_DOMAIN, SERVICE_LOCK, SERVICE_UNLOCK
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.const import ATTR_ENTITY_ID, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMockResponse
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.pawport.api import GRAPHQL_URL
from custom_components.pawport.const import SCAN_INTERVAL

from .conftest import DOOR_ID, EMAIL, TOKEN, FakePawport, setup_entry

LOCK = "lock.dog_door"
DOOR = "cover.dog_door"
BATTERY = "sensor.dog_door_battery"
LAST_SEEN = "sensor.dog_door_last_seen"
CHARGING = "binary_sensor.dog_door_charging"
PLUGGED_IN = "binary_sensor.dog_door_plugged_in"
INSIDE_SENSOR = "binary_sensor.dog_door_inside_sensor"
OUTSIDE_SENSOR = "binary_sensor.dog_door_outside_sensor"


async def tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    freezer.tick(SCAN_INTERVAL)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def call(hass: HomeAssistant, domain: str, service: str, entity_id: str) -> None:
    await hass.services.async_call(domain, service, {ATTR_ENTITY_ID: entity_id}, blocking=True)


async def test_lock(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, config_entry)
    assert hass.states.get(LOCK).state == "locked"

    await call(hass, LOCK_DOMAIN, SERVICE_UNLOCK, LOCK)
    assert pawport.commands[-1] == ("door_lock", {"locked": False})
    assert hass.states.get(LOCK).state == "unlocked"

    await call(hass, LOCK_DOMAIN, SERVICE_LOCK, LOCK)
    assert pawport.commands[-1] == ("door_lock", {"locked": True})
    assert hass.states.get(LOCK).state == "locked"


async def test_door_cover(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, config_entry)
    state = hass.states.get(DOOR)
    assert state.state == "closed"
    assert state.attributes["device_class"] == "door"

    await call(hass, COVER_DOMAIN, SERVICE_OPEN_COVER, DOOR)
    assert pawport.commands[-1] == ("force_open", {"forceOpen": True})
    assert hass.states.get(DOOR).state == "open"

    await call(hass, COVER_DOMAIN, SERVICE_CLOSE_COVER, DOOR)
    assert pawport.commands[-1] == ("force_open", {"forceOpen": False})
    assert hass.states.get(DOOR).state == "closed"


@pytest.mark.parametrize(
    ("indicator", "expected"),
    [(1, "opening"), (2, "closing"), (5, "unknown"), (None, "unknown")],
)
async def test_door_cover_states(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    indicator: int | None,
    expected: str,
) -> None:
    pawport.door_state()["doorActivityIndicator"] = indicator
    await setup_entry(hass, config_entry)
    assert hass.states.get(DOOR).state == expected


async def test_sensors(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    # The isPluggedIn and isCharging fields are ignored, as in the app.
    pawport.door_state().update(
        chargerDetails=2,
        isPluggedIn=False,
        isCharging=False,
        offlineSince="2026-10-06T00:00:00Z",
    )
    await setup_entry(hass, config_entry)
    battery = hass.states.get(BATTERY)
    assert battery.state == "87"
    assert battery.attributes["unit_of_measurement"] == "%"
    assert hass.states.get(CHARGING).state == "on"
    assert hass.states.get(PLUGGED_IN).state == "on"
    assert hass.states.get("binary_sensor.dog_door_connectivity").state == "off"


@pytest.mark.parametrize(
    ("charger", "battery", "charging", "plugged_in"),
    [
        # No battery fitted: the door reads 0%, which would be misleading.
        # No battery fitted: no battery entities at all, rather than a 0%.
        (0, None, None, "on"),
        (1, "87", "off", "on"),
        (2, "87", "on", "on"),
        (3, "87", "off", "off"),
        # A value the app doesn't know.
        (9, None, None, "unknown"),
        (None, None, None, "unknown"),
    ],
)
async def test_power(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    charger: int | None,
    battery: str | None,
    charging: str | None,
    plugged_in: str,
) -> None:
    pawport.door_state()["chargerDetails"] = charger
    await setup_entry(hass, config_entry)
    assert _state(hass, BATTERY) == battery
    assert _state(hass, CHARGING) == charging
    assert hass.states.get(PLUGGED_IN).state == plugged_in


def _state(hass: HomeAssistant, entity_id: str) -> str | None:
    state = hass.states.get(entity_id)
    return state.state if state else None


async def test_battery_fitted_later(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The battery entities appear without a restart once a battery is fitted."""
    pawport.door_state().update(chargerDetails=0, batteryChargeLevel=0)
    await setup_entry(hass, config_entry)
    assert hass.states.get(BATTERY) is None
    assert hass.states.get(CHARGING) is None

    pawport.door_state().update(chargerDetails=2, batteryChargeLevel=40)
    await tick(hass, freezer)
    assert hass.states.get(BATTERY).state == "40"
    assert hass.states.get(CHARGING).state == "on"

    # Taken out again, they stay but go unavailable rather than reading 0%.
    pawport.door_state().update(chargerDetails=0, batteryChargeLevel=0)
    await tick(hass, freezer)
    assert hass.states.get(BATTERY).state == "unavailable"
    assert hass.states.get(CHARGING).state == "unavailable"


async def test_sensor_modules(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    assert hass.states.get(INSIDE_SENSOR).state == "on"
    assert hass.states.get(OUTSIDE_SENSOR).state == "off"
    registry = er.async_get(hass)
    entry = registry.async_get(INSIDE_SENSOR)
    assert entry is not None
    assert entry.entity_category is EntityCategory.DIAGNOSTIC

    # A sensor module added later appears, and one deleted is removed.
    sensors = pawport.context["doors"][0]["sensors"]
    sensors[:] = [
        {"sensorType": 2, "isConnected": True},
        {"sensorType": 4, "isConnected": True},
        # Types the app doesn't name are left out.
        {"sensorType": 9, "isConnected": True},
        {"isConnected": True},
    ]
    await tick(hass, freezer)
    assert registry.async_get(INSIDE_SENSOR) is None
    assert hass.states.get(OUTSIDE_SENSOR).state == "on"
    assert hass.states.get("binary_sensor.dog_door_external_sensor").state == "on"
    sensor_entities = {
        e.unique_id
        for e in er.async_entries_for_config_entry(registry, config_entry.entry_id)
        if e.unique_id.endswith("_sensor")
    }
    assert sensor_entities == {f"{DOOR_ID}_outside_sensor", f"{DOOR_ID}_external_sensor"}


async def test_door_without_state_is_unavailable(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    pawport.context["doorStates"] = []
    await setup_entry(hass, config_entry)
    assert hass.states.get(LOCK).state == "unavailable"
    assert hass.states.get(PLUGGED_IN).state == "unavailable"
    # Whether a battery is fitted can't be known yet, so none is created.
    assert hass.states.get(BATTERY) is None


async def test_command_failure(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, config_entry)
    pawport.overrides["sendDoorCommand"] = AiohttpClientMockResponse(
        "post", GRAPHQL_URL, json={"data": {"sendDoorCommand": False}}
    )
    with pytest.raises(HomeAssistantError, match="didn't accept"):
        await call(hass, LOCK_DOMAIN, SERVICE_UNLOCK, LOCK)
    assert hass.states.get(LOCK).state == "locked"


async def test_command_auth_failure_starts_reauth(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, config_entry)
    pawport.valid_token = "revoked"
    with pytest.raises(HomeAssistantError, match="Sign in again"):
        await call(hass, LOCK_DOMAIN, SERVICE_UNLOCK, LOCK)
    await hass.async_block_till_done(wait_background_tasks=True)
    flows = hass.config_entries.flow.async_progress()
    assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]


async def test_diagnostics_redacts(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    hass_client: ClientSessionGenerator,
) -> None:
    await setup_entry(hass, config_entry)
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, config_entry)
    text = str(diagnostics)
    assert TOKEN not in text
    assert EMAIL not in text
    assert diagnostics["account"]["doorStates"][0]["batteryChargeLevel"] == 87


@pytest.mark.parametrize(("indicator", "expected"), [(20, "off"), (5, "on"), (0, "unknown")])
async def test_problem_sensor(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    indicator: int,
    expected: str,
) -> None:
    pawport.door_state()["doorActivityIndicator"] = indicator
    await setup_entry(hass, config_entry)
    state = hass.states.get("binary_sensor.dog_door_problem")
    assert state.state == expected
    assert state.attributes["device_class"] == "problem"


@pytest.mark.usefixtures("pawport")
async def test_last_seen_is_off_by_default(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, config_entry)
    entry = er.async_get(hass).async_get(LAST_SEEN)
    assert entry is not None
    assert entry.entity_category is EntityCategory.DIAGNOSTIC
    assert entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_last_seen(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The door's own report time, which moves about every 2 minutes."""
    await setup_entry(hass, config_entry)
    state = hass.states.get(LAST_SEEN)
    assert state.state == "2026-10-06T20:00:00+00:00"
    assert state.attributes["device_class"] == "timestamp"
    assert "state_class" not in state.attributes

    pawport.door_state()["updatedAt"] = "2026-10-06T20:02:00.000Z"
    await tick(hass, freezer)
    assert hass.states.get(LAST_SEEN).state == "2026-10-06T20:02:00+00:00"

    # Still shown while the cloud says the door is offline, when it matters most.
    pawport.door_state().update(
        offlineSince="2026-10-06T20:03:00Z", updatedAt="2026-10-06T20:02:30.000Z"
    )
    await tick(hass, freezer)
    assert hass.states.get("binary_sensor.dog_door_connectivity").state == "off"
    assert hass.states.get(LAST_SEEN).state == "2026-10-06T20:02:30+00:00"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize(
    "value",
    [None, "not a time", "9999-12-31T23:59:59-01:00", "0001-01-01T00:00:00+01:00"],
)
async def test_last_seen_unreadable(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    value: str | None,
) -> None:
    """A missing, malformed or out-of-range time reads unknown and breaks nothing."""
    pawport.door_state()["updatedAt"] = value
    await setup_entry(hass, config_entry)
    assert hass.states.get(LAST_SEEN).state == "unknown"
    assert hass.states.get(BATTERY).state == "87"
