"""Regression tests from the release reviews; each failed before its fix."""

from __future__ import annotations

from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.pawport.api import TAG_SLEEP_QUERY, strip_fields
from custom_components.pawport.const import SCAN_INTERVAL

from .conftest import DOOR_ID, FakePawport, setup_entry

LOCK = "lock.dog_door"
COVER = "cover.dog_door"
LIGHTS = "switch.dog_door_light_schedule"


async def lock(hass: HomeAssistant, service: str) -> None:
    await hass.services.async_call("lock", service, {ATTR_ENTITY_ID: LOCK}, blocking=True)


async def test_reversing_a_landing_command_drops_the_old_wait(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    """Unlock, then lock again before the cloud reports either.

    The second request asks for what the cloud already reports, so nothing
    new is pending, but the first command's wait is kept and the lock keeps
    reading "unlocking" for the rest of the window.
    """
    await setup_entry(hass, config_entry)
    pawport.lagging = True
    await lock(hass, "unlock")
    assert hass.states.get(LOCK).state == "unlocking"
    await lock(hass, "lock")
    assert hass.states.get(LOCK).state == "locked"


async def test_reversing_a_landing_cover_command(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, config_entry)
    pawport.lagging = True
    await hass.services.async_call("cover", "open_cover", {ATTR_ENTITY_ID: COVER}, blocking=True)
    assert hass.states.get(COVER).state == "opening"
    await hass.services.async_call("cover", "close_cover", {ATTR_ENTITY_ID: COVER}, blocking=True)
    assert hass.states.get(COVER).state == "closed"


async def test_rename_on_one_type_keeps_the_same_name_on_others(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    """Pawport drops DoorLightSchedule.name: doors, pets and tags keep theirs.

    strip_fields removes a name wherever it is selected, whatever the type
    the server named, so every door, pet, tag, species and schedule name
    is dropped from the main poll for good.
    """
    pawport.unknown_fields = {"name": "DoorLightSchedule"}
    await setup_entry(hass, config_entry)
    # The fake answers the whole context whatever is selected, so check what
    # the poll now asks for: the real server would answer only that.
    queries = [
        c[2]["query"]
        for c in pawport.mocker.mock_calls
        if isinstance(c[2], dict) and c[2].get("operationName") == "authDataGet"
    ]
    assert "species { name }" in queries[-1]
    assert "doorID name homeID" in queries[-1]


def test_stripping_sleep_history_leaves_no_unused_variable() -> None:
    """GraphQL rejects a declared variable the operation never uses."""
    query = strip_fields(TAG_SLEEP_QUERY, {"sleepHistory"})
    assert "$first" not in query


async def test_light_schedule_gaining_an_id_while_running_keeps_its_entity(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await setup_entry(hass, config_entry)
    registry = er.async_get(hass)
    assert registry.async_get(LIGHTS) is not None
    pawport.context["doorLightSchedules"][0]["lightScheduleID"] = "light-1"
    pawport.context["doorLightSchedules"][0]["name"] = "Evening"
    freezer.tick(SCAN_INTERVAL)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    entry = registry.async_get(LIGHTS)
    assert entry is not None and entry.unique_id == "light_schedule_light-1"


async def test_unload_cancels_a_running_diagnostics_query(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
) -> None:
    """A diagnostics query in flight must not hold up unload or outlive the entry.

    config_entry.async_create_task tasks are awaited (not cancelled) on unload,
    for up to 10 s, then left running with a "did not complete in time" warning.
    A background task would be cancelled at once.
    """
    import asyncio

    await setup_entry(hass, config_entry)
    coordinator = config_entry.runtime_data
    gate = asyncio.Event()
    cancelled = False

    async def hang() -> dict:
        nonlocal cancelled
        try:
            await gate.wait()
        except asyncio.CancelledError:
            cancelled = True
            raise
        return {}

    coordinator.client.get_door_health = hang  # type: ignore[method-assign]
    coordinator._diagnostics["door_health"].due = 0
    await coordinator.async_refresh()
    for _ in range(5):
        await asyncio.sleep(0)
    unload = hass.async_create_task(hass.config_entries.async_unload(config_entry.entry_id))
    for _ in range(20):
        await asyncio.sleep(0)
    finished_early = unload.done()
    gate.set()
    await unload
    assert cancelled or finished_early
    assert cancelled


async def test_another_change_while_a_setting_lands_shows(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Kills the reported == pending mutant: a third value someone else set shows at once."""
    entity_id = "select.dog_door_time_to_close"
    await setup_entry(hass, config_entry)
    pawport.lagging = True
    await hass.services.async_call(
        "select", "select_option", {ATTR_ENTITY_ID: entity_id, "option": "30"}, blocking=True
    )
    assert hass.states.get(entity_id).state == "30"
    pawport.door_state()["openTime"] = 15  # changed in the app meanwhile
    freezer.tick(timedelta(seconds=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(entity_id).state == "15"


async def test_light_schedule_migration_onto_a_taken_id_leaves_no_orphan(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    from .test_schedules import named_light_schedule

    pawport.context["doorLightSchedules"] = [named_light_schedule("light-1", "Evening", True)]
    await setup_entry(hass, config_entry)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "switch", "pawport", f"{DOOR_ID}_light_schedule", config_entry=config_entry
    )
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert registry.async_get_entity_id("switch", "pawport", f"{DOOR_ID}_light_schedule") is None


async def test_removed_entity_stops_holding_follow_up_polls(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A roam schedule removed while its change lands must not keep follow-ups alive."""
    from pytest_homeassistant.test_util.aiohttp import AiohttpClientMockResponse

    from custom_components.pawport.api import GRAPHQL_URL

    roam = "switch.dog_door_roam_schedule_daytime"
    await setup_entry(hass, config_entry)
    pawport.overrides["doorOpenScheduleEnabledSet"] = AiohttpClientMockResponse(
        "post", GRAPHQL_URL, json={"data": {"doorOpenScheduleEnabledSet": True}}
    )
    await hass.services.async_call("switch", "turn_on", {ATTR_ENTITY_ID: roam}, blocking=True)
    pawport.context["doors"][0]["openSchedules"] = []
    freezer.tick(timedelta(seconds=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(roam) is None
    coordinator = config_entry.runtime_data
    assert not coordinator._pending


async def test_last_restart_moves_at_exactly_the_jitter_limit(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    from custom_components.pawport.const import DOOR_HEALTH_INTERVAL

    await setup_entry(hass, config_entry)
    assert hass.states.get("sensor.dog_door_last_restart").state == "2026-12-16T02:19:00+00:00"
    state = pawport.context["doors"][0]["cloudProtocol"]["state"]
    # Two minutes less uptime at the same report time: 02:21, exactly the limit.
    state["power_observed_monotonic_ms"] = str(8955398 - 120000)
    freezer.tick(DOOR_HEALTH_INTERVAL)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("sensor.dog_door_last_restart").state == "2026-12-16T02:21:00+00:00"


async def test_rests_today_uses_the_pet_s_time_zone(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Home Assistant in UTC, the pet's home in Los Angeles."""
    await hass.config.async_set_time_zone("UTC")
    # 03:00 UTC is 20:00 the evening before in Los Angeles, where both rests
    # (17:21 and 17:44 UTC on the 6th) fall on the same local day.
    freezer.move_to("2026-10-07T03:00:00+00:00")
    await setup_entry(hass, config_entry)
    assert hass.states.get("sensor.biscuit_s_tag_rests_today").state == "2"


async def test_a_running_diagnostics_query_is_not_started_twice(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    import asyncio

    await setup_entry(hass, config_entry)
    coordinator = config_entry.runtime_data
    gate = asyncio.Event()
    calls = 0
    original = coordinator.client.get_door_health

    async def slow() -> dict:
        nonlocal calls
        calls += 1
        await gate.wait()
        return await original()

    coordinator.client.get_door_health = slow  # type: ignore[method-assign]
    coordinator._diagnostics["door_health"].due = 0
    await coordinator.async_refresh()
    for _ in range(5):
        await asyncio.sleep(0)
    await coordinator.async_refresh()
    for _ in range(5):
        await asyncio.sleep(0)
    gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert calls == 1


async def test_a_report_with_only_a_fault_mask_gets_a_self_check(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    pawport.context["doors"][0]["cloudProtocol"]["state"] = {"active_fault_mask": "0"}
    await setup_entry(hass, config_entry)
    assert hass.states.get("binary_sensor.dog_door_self_check").state == "off"


async def test_reversing_a_landing_light_command(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, config_entry)
    pawport.lagging = True
    light = {ATTR_ENTITY_ID: "light.dog_door_lights"}
    await hass.services.async_call("light", "turn_off", light, blocking=True)
    assert hass.states.get("light.dog_door_lights").state == "off"
    await hass.services.async_call("light", "turn_on", light, blocking=True)
    assert hass.states.get("light.dog_door_lights").state == "on"


async def test_a_rounded_light_color_shows_at_once(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A door that rounds a color reports something else; that is the command landing."""
    await setup_entry(hass, config_entry)
    pawport.lagging = True
    light = {ATTR_ENTITY_ID: "light.dog_door_lights"}
    await hass.services.async_call(
        "light", "turn_on", {**light, "rgb_color": (255, 1, 0)}, blocking=True
    )
    pawport.door_state()["ledColor"] = {"red": 255, "green": 0, "blue": 0}
    freezer.tick(timedelta(seconds=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("light.dog_door_lights").attributes["rgb_color"] == (255, 0, 0)


# From the review of round 3


async def test_renamed_user_id_creates_no_entry(hass: HomeAssistant, pawport: FakePawport) -> None:
    """userID keys the config entry; leaving it out would key it on 'None'."""
    from homeassistant.data_entry_flow import FlowResultType

    from .conftest import CODE
    from .test_config_flow import configure, start

    pawport.unknown_fields = {"userID": "UserContext"}
    del pawport.context["userID"]
    result = await start(hass)
    result = await configure(hass, result["flow_id"], {"code": CODE})
    assert result["type"] is not FlowResultType.CREATE_ENTRY


async def test_one_tag_failing_once_keeps_its_rests(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    import copy

    from custom_components.pawport.const import DIAGNOSTICS_MISSES, TAG_SLEEP_INTERVAL

    from .conftest import TAG_ID

    second = {**pawport.context["tags"][0], "tagID": "tag-2", "name": "Second tag"}
    pawport.context["tags"].append(second)
    pawport.sleep["tag-2"] = copy.deepcopy(pawport.sleep[TAG_ID])
    await setup_entry(hass, config_entry)
    del pawport.sleep["tag-2"]
    for _ in range(DIAGNOSTICS_MISSES - 1):
        freezer.tick(TAG_SLEEP_INTERVAL)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert hass.states.get("sensor.second_tag_last_rest").state != "unavailable"
    freezer.tick(TAG_SLEEP_INTERVAL)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("sensor.second_tag_last_rest").state == "unavailable"
    assert hass.states.get("sensor.biscuit_s_tag_last_rest").state != "unavailable"


async def test_repair_issue_goes_with_the_entry(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    from homeassistant.helpers import issue_registry as ir

    from custom_components.pawport.const import DOMAIN

    pawport.unknown_fields = {"isOnline": "Tag"}
    del pawport.context["tags"][0]["isOnline"]
    await setup_entry(hass, config_entry)
    issue_id = f"field_dropped_{config_entry.entry_id}_Tag_isOnline"
    other = "field_dropped_another-entry_Tag_isOnline"
    ir.async_create_issue(
        hass,
        DOMAIN,
        other,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="field_dropped",
        translation_placeholders={"field": "Tag.isOnline"},
    )
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    # Another entry's issue is its own business.
    assert ir.async_get(hass).async_get_issue(DOMAIN, other) is not None


async def test_devices_cannot_be_deleted_while_a_field_is_left_out(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    from homeassistant.helpers import device_registry as dr

    from custom_components.pawport import async_remove_config_entry_device
    from custom_components.pawport.const import DOMAIN

    pawport.unknown_fields = {"isOnline": "Tag"}
    await setup_entry(hass, config_entry)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers={(DOMAIN, "gone")}
    )
    assert not await async_remove_config_entry_device(hass, config_entry, device)


async def test_snapshot_after_a_failed_main_poll_polls_in_full(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Only a full poll may mark the data good again after one failed."""
    from pytest_homeassistant.test_util.aiohttp import AiohttpClientMockResponse

    from custom_components.pawport.api import GRAPHQL_URL

    await setup_entry(hass, config_entry)
    pawport.lagging = True
    await lock(hass, "unlock")
    pawport.overrides["authDataGet"] = AiohttpClientMockResponse(
        "post", GRAPHQL_URL, json={"errors": [{"message": "Internal server error"}]}
    )
    freezer.tick(SCAN_INTERVAL)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    await lock(hass, "unlock")
    assert hass.states.get(LOCK).state == "unavailable"
    freezer.tick(timedelta(seconds=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(LOCK).state == "unavailable"


async def test_an_unknown_field_the_read_never_asked_for_fails_it(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    """Nothing to leave out: recording it would only raise a false repair."""
    from homeassistant.config_entries import ConfigEntryState
    from pytest_homeassistant.test_util.aiohttp import AiohttpClientMockResponse

    from custom_components.pawport.api import GRAPHQL_URL

    pawport.overrides["authDataGet"] = AiohttpClientMockResponse(
        "post",
        GRAPHQL_URL,
        json={"errors": [{"message": 'Cannot query field "nowhere" on type "Tag".'}]},
    )
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_a_failed_light_command_keeps_the_restored_wait_tracked(
    hass: HomeAssistant, pawport: FakePawport, config_entry: MockConfigEntry
) -> None:
    from pytest_homeassistant.test_util.aiohttp import AiohttpClientMockResponse

    from custom_components.pawport.api import GRAPHQL_URL

    await setup_entry(hass, config_entry)
    pawport.lagging = True
    light = {ATTR_ENTITY_ID: "light.dog_door_lights"}
    await hass.services.async_call(
        "light", "turn_on", {**light, "rgb_color": (255, 0, 0)}, blocking=True
    )
    pawport.overrides["sendDoorCommand"] = AiohttpClientMockResponse(
        "post", GRAPHQL_URL, json={"data": {"sendDoorCommand": False}}
    )
    from homeassistant.exceptions import HomeAssistantError
    import pytest as _pytest

    with _pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "light", "turn_on", {**light, "rgb_color": (94, 225, 90)}, blocking=True
        )
    coordinator = config_entry.runtime_data
    assert coordinator._pending


def _strip_cases() -> list[tuple[str, str]]:
    import re

    from custom_components.pawport import api

    queries = {
        "authDataGet": api.ACCOUNT_QUERY,
        "snapshot": api.DOOR_SNAPSHOT_QUERY,
        "tagFirmware": api.TAG_FIRMWARE_QUERY,
        "doorHealth": api.DOOR_HEALTH_QUERY,
        "tagSleep": api.TAG_SLEEP_QUERY,
    }
    out = []
    for name, query in queries.items():
        body = re.sub(r"^\s*query\s+\w+(\([^)]*\))?", "", query)
        for field in sorted(set(re.findall(r"(?<![\w$])[A-Za-z]\w*\b(?!\s*:)", body))):
            out.append((name, field))
    return out


import pytest  # noqa: E402


@pytest.mark.parametrize(("name", "field"), _strip_cases())
def test_every_field_left_out_gives_a_valid_query_or_is_refused(name: str, field: str) -> None:
    """Every field of every read: either it strips cleanly, or the read refuses to strip it."""
    import re

    from custom_components.pawport import api

    query = {
        "authDataGet": api.ACCOUNT_QUERY,
        "snapshot": api.DOOR_SNAPSHOT_QUERY,
        "tagFirmware": api.TAG_FIRMWARE_QUERY,
        "doorHealth": api.DOOR_HEALTH_QUERY,
        "tagSleep": api.TAG_SLEEP_QUERY,
    }[name]
    if not api.strip_is_safe(query, set(), {field}):
        return
    stripped = api.strip_fields(query, {field})
    assert stripped.count("{") == stripped.count("}")
    assert not re.search(r"\{\s*\}", stripped)
    assert api._field_pattern(field).findall(stripped) == []
    header = re.match(r"\s*query\s+\w+\s*(\(([^)]*)\))?", stripped)
    assert header is not None
    declared = set(re.findall(r"\$(\w+)\s*:", header.group(2) or ""))
    used = set(re.findall(r"\$(\w+)", stripped[header.end() :]))
    assert declared == used
    # The roots and the account ID always survive. A collection may go as a
    # whole (pets, homes), taking its own IDs with it; nothing is removed
    # while that lasts.
    for protected in ("userContext", "userID", "doors", "doorStates", "tag", "state"):
        assert len(api._field_pattern(protected).findall(stripped)) == len(
            api._field_pattern(protected).findall(query)
        )
    doors = re.search(r"\bdoors\s*\{\s*(\w+)", stripped)
    assert doors is None or doors.group(1) == "doorID"


# From the review of round 4

from custom_components.pawport import api  # noqa: E402
from custom_components.pawport.const import (  # noqa: E402
    DIAGNOSTICS_MISSES as _MISSES,
    TAG_SLEEP_INTERVAL as _SLEEP_INTERVAL,
)

from .conftest import TAG_ID as _TAG_ID  # noqa: E402

REST = "sensor.biscuit_s_tag_last_rest"


async def test_a_lone_failing_tag_goes_unavailable_after_three_failures(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Per-tag keep plus whole-query keep must not add up to five failures."""
    await setup_entry(hass, config_entry)
    assert hass.states.get(REST).state != "unavailable"
    del pawport.sleep[_TAG_ID]
    for _ in range(_MISSES):
        freezer.tick(_SLEEP_INTERVAL)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(REST).state == "unavailable"


def test_a_shared_name_left_alone_after_its_twin_went_can_go() -> None:
    """Kills M3: count on the already-stripped query, not the original."""
    assert api.strip_is_safe(api.ACCOUNT_QUERY, {"sensors"}, {"firmwareVersion"})


async def test_a_tag_answering_again_resets_its_count(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Kills M5: fail, answer, fail, fail must still show the rests."""
    import copy

    second = {**pawport.context["tags"][0], "tagID": "tag-2", "name": "Second tag"}
    pawport.context["tags"].append(second)
    saved = copy.deepcopy(pawport.sleep[_TAG_ID])
    pawport.sleep["tag-2"] = copy.deepcopy(saved)
    await setup_entry(hass, config_entry)
    for present in (False, True, False, False):
        if present:
            pawport.sleep["tag-2"] = copy.deepcopy(saved)
        else:
            pawport.sleep.pop("tag-2", None)
        freezer.tick(_SLEEP_INTERVAL)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("sensor.second_tag_last_rest").state != "unavailable"


def test_which_lists_can_be_left_out() -> None:
    """A list may go only if its ID is selected elsewhere in the read."""
    from custom_components.pawport import api

    for refused in ("tags", "doorLockSchedules", "doorLightSchedules", "openSchedules"):
        assert not api.strip_is_safe(api.ACCOUNT_QUERY, set(), {refused}), refused
    for allowed in ("pets", "homes"):
        assert api.strip_is_safe(api.ACCOUNT_QUERY, set(), {allowed}), allowed


async def test_a_tag_that_leaves_is_forgotten(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Its failure count goes with it. Only memory: a tag that left has no kept value."""
    import copy

    second = {**pawport.context["tags"][0], "tagID": "tag-2", "name": "Second tag"}
    pawport.context["tags"].append(second)
    pawport.sleep["tag-2"] = copy.deepcopy(pawport.sleep[_TAG_ID])
    await setup_entry(hass, config_entry)
    coordinator = config_entry.runtime_data

    async def run() -> None:
        freezer.tick(_SLEEP_INTERVAL)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

    del pawport.sleep["tag-2"]
    await run()
    assert coordinator._tag_sleep_misses == {"tag-2": 1}
    pawport.context["tags"].remove(second)
    await run()
    assert coordinator._tag_sleep_misses == {}


# From the review of round 5


async def test_kept_value_does_not_outlive_three_own_failures(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Tag A fails twice while B answers, then both fail: A has now failed
    three times in a row, so its rests must read unavailable."""
    import copy

    second = {**pawport.context["tags"][0], "tagID": "tag-2", "name": "Second tag"}
    pawport.context["tags"].append(second)
    saved_b = copy.deepcopy(pawport.sleep[_TAG_ID])
    pawport.sleep["tag-2"] = copy.deepcopy(saved_b)
    await setup_entry(hass, config_entry)
    assert hass.states.get(REST).state != "unavailable"

    async def run() -> None:
        freezer.tick(_SLEEP_INTERVAL)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

    del pawport.sleep[_TAG_ID]
    await run()  # A fails (1), B answers: A kept
    await run()  # A fails (2), B answers: A kept
    assert hass.states.get(REST).state != "unavailable"
    del pawport.sleep["tag-2"]
    await run()  # A fails (3), B fails: whole-query miss 1
    assert hass.states.get(REST).state == "unavailable", "A's third failure"


async def test_every_tag_failing_counts_as_a_whole_query_miss(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Retried on the next poll, not the next 15-minute interval."""
    await setup_entry(hass, config_entry)
    coordinator = config_entry.runtime_data
    del pawport.sleep[_TAG_ID]
    freezer.tick(_SLEEP_INTERVAL)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator._diagnostics["tag_sleep"].misses == 1


async def test_a_reshaped_answer_for_one_tag_costs_only_that_tag(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import copy

    second = {**pawport.context["tags"][0], "tagID": "tag-2", "name": "Second tag"}
    pawport.context["tags"].append(second)
    pawport.sleep["tag-2"] = copy.deepcopy(pawport.sleep[_TAG_ID])
    await setup_entry(hass, config_entry)
    coordinator = config_entry.runtime_data
    original = coordinator.client.get_tag_sleep

    async def reshaped(tag_id: str) -> dict:
        data = await original(tag_id)
        return {k: v for k, v in data.items() if k != "tagID"} if tag_id == _TAG_ID else data

    monkeypatch.setattr(coordinator.client, "get_tag_sleep", reshaped)
    freezer.tick(_SLEEP_INTERVAL)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator._diagnostics["tag_sleep"].misses == 0
    assert hass.states.get("sensor.second_tag_last_rest").state != "unavailable"


# From the review of round 6


async def test_timeout_counts_as_the_tags_third_failure(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import copy

    second = {**pawport.context["tags"][0], "tagID": "tag-2", "name": "Second tag"}
    pawport.context["tags"].append(second)
    pawport.sleep["tag-2"] = copy.deepcopy(pawport.sleep[_TAG_ID])
    await setup_entry(hass, config_entry)
    coordinator = config_entry.runtime_data
    diag = coordinator._diagnostics["tag_sleep"]
    monkeypatch.setattr(
        "custom_components.pawport.coordinator.DIAGNOSTICS_TIMEOUT", timedelta(seconds=0.01)
    )
    original = coordinator.client.get_tag_sleep
    mode = {"a": "ok"}

    async def fake(tag_id: str) -> dict:
        if tag_id == _TAG_ID:
            if mode["a"] == "error":
                raise KeyError("reshaped")
            if mode["a"] == "hang":
                await asyncio.sleep(3600)
        return await original(tag_id)

    monkeypatch.setattr(coordinator.client, "get_tag_sleep", fake)

    async def run() -> None:
        await coordinator._run_diagnostic("tag_sleep", diag, coordinator.data)
        await hass.async_block_till_done(wait_background_tasks=True)

    mode["a"] = "error"
    await run()
    await run()
    assert hass.states.get(REST).state != "unavailable"
    mode["a"] = "hang"
    task = hass.async_create_task(run())
    for _ in range(3):
        await asyncio.sleep(0)
    # Past the tag's own timeout only, as in real time.
    freezer.tick(timedelta(seconds=0.015))
    async_fire_time_changed(hass)
    await task
    # The hang timed out as A's own third failure, while B answered.
    assert diag.misses == 0
    assert hass.states.get(REST).state == "unavailable", "A's third failure was a timeout"


async def test_tags_within_their_limit_keep_showing_when_every_tag_fails(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    import copy

    second = {**pawport.context["tags"][0], "tagID": "tag-2", "name": "Second tag"}
    pawport.context["tags"].append(second)
    pawport.sleep["tag-2"] = copy.deepcopy(pawport.sleep[_TAG_ID])
    await setup_entry(hass, config_entry)
    del pawport.sleep[_TAG_ID]
    del pawport.sleep["tag-2"]
    freezer.tick(_SLEEP_INTERVAL)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(REST).state != "unavailable"
    assert hass.states.get("sensor.second_tag_last_rest").state != "unavailable"


# From the release GO/NO-GO


async def test_a_reshaped_snapshot_falls_back_to_a_full_poll(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A snapshot the parser trips over costs a full poll, not an error in a timer."""
    await setup_entry(hass, config_entry)
    coordinator = config_entry.runtime_data

    async def reshaped() -> dict:
        return {"aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee": {}}  # no doorID: from_api raises

    monkeypatch.setattr(coordinator.client, "get_door_snapshot", reshaped)
    pawport.lagging = True
    await lock(hass, "unlock")
    pawport.door_state()["doorLocked"] = 0
    freezer.tick(timedelta(seconds=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(LOCK).state == "unlocked"


async def test_cancelled_snapshot_is_not_swallowed(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await setup_entry(hass, config_entry)
    coordinator = config_entry.runtime_data
    full = []

    import asyncio

    async def cancelled() -> dict:
        raise asyncio.CancelledError

    async def refresh() -> None:
        full.append(1)

    monkeypatch.setattr(coordinator.client, "get_door_snapshot", cancelled)
    monkeypatch.setattr(coordinator, "async_refresh", refresh)
    with pytest.raises(asyncio.CancelledError):
        await coordinator._refresh_door_states()
    assert not full
    assert not coordinator._poll_lock.locked()


async def test_snapshot_parse_runs_under_the_lock(
    hass: HomeAssistant,
    pawport: FakePawport,
    config_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await setup_entry(hass, config_entry)
    coordinator = config_entry.runtime_data
    original = coordinator.client.get_door_snapshot
    seen = []

    async def snap() -> dict:
        states = await original()

        class Watch(dict):  # type: ignore[type-arg]
            def __getitem__(self, k: str) -> object:
                seen.append(coordinator._poll_lock.locked())
                return dict.__getitem__(self, k)

        return Watch(states)

    monkeypatch.setattr(coordinator.client, "get_door_snapshot", snap)
    await coordinator._refresh_door_states()
    assert seen and all(seen)
