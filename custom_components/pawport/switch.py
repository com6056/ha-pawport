"""Switches for Pawport doors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PawportConfigEntry
from .const import DOMAIN
from .coordinator import PawportCoordinator
from .entity import PawportDoorEntity, async_add_door_entities, async_add_new_entities
from .models import Account, DoorState, LightSchedule, LockSchedule, OpenSchedule

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class PawportSwitchDescription(SwitchEntityDescription):
    """Describes a door switch and the command that drives it."""

    value_fn: Callable[[DoorState], bool | None]
    command: str
    arguments_fn: Callable[[bool], dict[str, Any]]


SWITCHES: tuple[PawportSwitchDescription, ...] = (
    PawportSwitchDescription(
        key="sound",
        translation_key="sound",
        entity_category=EntityCategory.CONFIG,
        value_fn=lambda s: s.sound_enabled,
        command="set_sound_enabled",
        arguments_fn=lambda on: {"enable": on},
    ),
    # The app's "Panel Buttons": on means the buttons on the door work, which
    # the door stores as control-panel lockout being off.
    PawportSwitchDescription(
        key="panel_buttons",
        translation_key="panel_buttons",
        entity_category=EntityCategory.CONFIG,
        value_fn=lambda s: None if s.control_panel_lockout is None else not s.control_panel_lockout,
        command="set_control_panel_lockout",
        arguments_fn=lambda on: {"enable": not on},
    ),
    PawportSwitchDescription(
        key="rain_lock",
        translation_key="rain_lock",
        entity_category=EntityCategory.CONFIG,
        value_fn=lambda s: s.rain_lock_enabled,
        command="set_rain_lock_enabled",
        arguments_fn=lambda on: {"enable": on},
    ),
    PawportSwitchDescription(
        key="lightning_lock",
        translation_key="lightning_lock",
        entity_category=EntityCategory.CONFIG,
        value_fn=lambda s: s.lightning_lock_enabled,
        command="set_lightning_lock_enabled",
        arguments_fn=lambda on: {"enable": on},
    ),
)


LOCK_SCHEDULE = SwitchEntityDescription(
    key="lock_schedule", translation_key="lock_schedule", entity_category=EntityCategory.CONFIG
)
LIGHT_SCHEDULE = SwitchEntityDescription(
    key="light_schedule", translation_key="light_schedule", entity_category=EntityCategory.CONFIG
)
NAMED_LIGHT_SCHEDULE = SwitchEntityDescription(
    key="light_schedule",
    translation_key="named_light_schedule",
    entity_category=EntityCategory.CONFIG,
)
ROAM_SCHEDULE = SwitchEntityDescription(
    key="roam_schedule", translation_key="roam_schedule", entity_category=EntityCategory.CONFIG
)
UNNAMED_ROAM_SCHEDULE = SwitchEntityDescription(
    key="roam_schedule",
    translation_key="unnamed_roam_schedule",
    entity_category=EntityCategory.CONFIG,
)


def light_schedule_unique_id(schedule: LightSchedule) -> str:
    """Return the unique ID for a light schedule's switch.

    An unnamed schedule (accounts from before app 1.97.8) keeps the door-based
    ID it always had; one with an ID is keyed by it.
    """
    if schedule.schedule_id is None:
        return f"{schedule.door_id}_{LIGHT_SCHEDULE.key}"
    return f"light_schedule_{schedule.schedule_id}"


def _migrate_light_schedule(hass: HomeAssistant, account: Account) -> bool:
    """Hand a door's old light schedule switch to its first schedule with an ID.

    When an account's light schedule gains an ID, keeping the entity (and
    its entity ID in automations) beats removing it and adding a new one.
    Returns whether anything moved.
    """
    registry = er.async_get(hass)
    moved = False
    for door_id in account.doors:
        schedules = sorted(
            (s for s in account.light_schedules.values() if s.door_id == door_id),
            key=lambda s: s.key,
        )
        if not schedules or any(s.schedule_id is None for s in schedules):
            continue
        old = registry.async_get_entity_id(
            Platform.SWITCH, DOMAIN, f"{door_id}_{LIGHT_SCHEDULE.key}"
        )
        if old is None:
            continue
        new_unique_id = light_schedule_unique_id(schedules[0])
        if registry.async_get_entity_id(Platform.SWITCH, DOMAIN, new_unique_id) is None:
            registry.async_update_entity(old, new_unique_id=new_unique_id)
        else:
            # The schedule already has its own entity; the old one has nothing
            # left to show.
            registry.async_remove(old)
        moved = True
    return moved


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PawportConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up door switches."""
    coordinator = entry.runtime_data
    async_add_door_entities(
        coordinator,
        async_add_entities,
        lambda door_id: [PawportSwitch(coordinator, door_id, d) for d in SWITCHES],
    )
    async_add_new_entities(
        coordinator,
        async_add_entities,
        # Only schedules on a door the account still has, so a removed door's
        # schedules cannot recreate its device.
        lambda a: [k for k, v in a.lock_schedules.items() if v.door_id in a.doors],
        lambda schedule_id: [LockScheduleSwitch(coordinator, schedule_id)],
        remove_gone=(Platform.SWITCH, LockScheduleSwitch.unique_id_for),
    )

    _migrate_light_schedule(hass, coordinator.data)

    reload_pending = False

    @callback
    def _migrate_while_running() -> None:
        # Registered before the light schedule listener below, so it runs
        # first: a schedule gaining an ID while Home Assistant runs moves the
        # old entity instead of having it removed. The loaded entity still
        # carries the old ID, so the entry reloads to pick up the move.
        nonlocal reload_pending
        if _migrate_light_schedule(hass, coordinator.data):
            reload_pending = True
            hass.config_entries.async_schedule_reload(entry.entry_id)

    entry.async_on_unload(coordinator.async_add_listener(_migrate_while_running))
    unique_ids: dict[str, str] = {}

    def light_switch(key: str) -> list[LightScheduleSwitch]:
        # Until the reload, the moved entity is still loaded under its old ID;
        # adding it now would only log a duplicate unique ID.
        if reload_pending:
            return []
        switch = LightScheduleSwitch(coordinator, key)
        unique_ids[key] = switch.unique_id or ""
        return [switch]

    async_add_new_entities(
        coordinator,
        async_add_entities,
        lambda a: [k for k, v in a.light_schedules.items() if v.door_id in a.doors],
        light_switch,
        remove_gone=(Platform.SWITCH, lambda key: unique_ids.get(key, "")),
    )
    async_add_new_entities(
        coordinator,
        async_add_entities,
        lambda a: [k for k, v in a.open_schedules.items() if v.door_id in a.doors],
        lambda schedule_id: [RoamScheduleSwitch(coordinator, schedule_id)],
        remove_gone=(Platform.SWITCH, RoamScheduleSwitch.unique_id_for),
    )


class PawportSwitch(PawportDoorEntity, SwitchEntity):
    """A door switch."""

    entity_description: PawportSwitchDescription

    @property
    def is_on(self) -> bool | None:
        """Return the switch state, or the one just asked for while it lands."""
        state = self.door_state
        return self.settled(self.entity_description.value_fn(state) if state else None)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on."""
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off."""
        await self._set(False)

    async def _set(self, on: bool) -> None:
        description = self.entity_description
        state = self.door_state
        await self.async_send(
            description.command,
            description.arguments_fn(on),
            expected=on,
            reported=description.value_fn(state) if state else None,
        )


def _schedule_attributes(schedule: LockSchedule | LightSchedule | OpenSchedule) -> dict[str, Any]:
    return {
        "start": schedule.start,
        "end": schedule.end,
        "days": list(schedule.days),
    }


class LockScheduleSwitch(PawportDoorEntity, SwitchEntity):
    """Turns one of a door's lock schedules on or off."""

    # Schedules are not door state, so only the full poll confirms them.
    settles_from_snapshot = False

    def __init__(self, coordinator: PawportCoordinator, schedule_id: str) -> None:
        """Initialize for one lock schedule."""
        schedule = coordinator.data.lock_schedules[schedule_id]
        super().__init__(coordinator, schedule.door_id, LOCK_SCHEDULE)
        self.schedule_id = schedule_id
        self._attr_unique_id = self.unique_id_for(schedule_id)
        self._attr_translation_placeholders = {"name": schedule.name}

    @staticmethod
    def unique_id_for(schedule_id: str) -> str:
        """Return the unique ID for a lock schedule's switch."""
        return f"lock_schedule_{schedule_id}"

    @property
    def schedule(self) -> LockSchedule | None:
        """Return this schedule from the latest poll."""
        return self.coordinator.data.lock_schedules.get(self.schedule_id)

    @property
    def available(self) -> bool:
        """Available while the schedule still exists."""
        return self.coordinator.last_update_success and self.schedule is not None

    @property
    def is_on(self) -> bool | None:
        """Return whether the schedule is enabled."""
        schedule = self.schedule
        return self.settled(schedule.enabled if schedule else None)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return when the schedule applies and what it allows."""
        schedule = self.schedule
        if schedule is None:  # pragma: no cover - not read while unavailable
            return None
        permission = schedule.permission.lower() if schedule.permission else None
        return {**_schedule_attributes(schedule), "permission": permission}

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable the schedule."""
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable the schedule."""
        await self._set(False)

    async def _set(self, enabled: bool) -> None:
        schedule = self.schedule
        await self.async_command_expecting(
            enabled,
            schedule.enabled if schedule else None,
            lambda: self.coordinator.client.set_lock_schedule_enabled(self.schedule_id, enabled),
        )


class LightScheduleSwitch(PawportDoorEntity, SwitchEntity):
    """Turns one of a door's light schedules on or off."""

    # Schedules are not door state, so only the full poll confirms them.
    settles_from_snapshot = False

    def __init__(self, coordinator: PawportCoordinator, key: str) -> None:
        """Initialize for one light schedule, keyed by LightSchedule.key."""
        schedule = coordinator.data.light_schedules[key]
        # Named only when the door has several and this one has a name; a
        # door's only schedule stays "Light schedule", as it always was.
        siblings = [
            s for s in coordinator.data.light_schedules.values() if s.door_id == schedule.door_id
        ]
        named = schedule.name is not None and len(siblings) > 1
        super().__init__(
            coordinator, schedule.door_id, NAMED_LIGHT_SCHEDULE if named else LIGHT_SCHEDULE
        )
        self.key = key
        self._attr_unique_id = light_schedule_unique_id(schedule)
        if named:
            self._attr_translation_placeholders = {"name": schedule.name or ""}

    @property
    def schedule(self) -> LightSchedule | None:
        """Return this light schedule from the latest poll."""
        return self.coordinator.data.light_schedules.get(self.key)

    @property
    def available(self) -> bool:
        """Available while the light schedule still exists."""
        return self.coordinator.last_update_success and self.schedule is not None

    @property
    def is_on(self) -> bool | None:
        """Return whether the light schedule is enabled."""
        schedule = self.schedule
        return self.settled(schedule.enabled if schedule else None)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return when the light schedule applies."""
        schedule = self.schedule
        return _schedule_attributes(schedule) if schedule else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable the light schedule."""
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable the light schedule."""
        await self._set(False)

    async def _set(self, enabled: bool) -> None:
        schedule = self.schedule
        schedule_id = schedule.schedule_id if schedule else None
        await self.async_command_expecting(
            enabled,
            schedule.enabled if schedule else None,
            lambda: self.coordinator.client.set_light_schedule_enabled(
                self.door_id, enabled, schedule_id
            ),
        )


class RoamScheduleSwitch(PawportDoorEntity, SwitchEntity):
    """Turns one of a door's roam schedules on or off (the app's "Roam schedule")."""

    # Schedules are not door state, so only the full poll confirms them.
    settles_from_snapshot = False

    def __init__(self, coordinator: PawportCoordinator, schedule_id: str) -> None:
        """Initialize for one roam schedule."""
        schedule = coordinator.data.open_schedules[schedule_id]
        super().__init__(
            coordinator, schedule.door_id, ROAM_SCHEDULE if schedule.name else UNNAMED_ROAM_SCHEDULE
        )
        self.schedule_id = schedule_id
        self._attr_unique_id = self.unique_id_for(schedule_id)
        if schedule.name:
            self._attr_translation_placeholders = {"name": schedule.name}

    @staticmethod
    def unique_id_for(schedule_id: str) -> str:
        """Return the unique ID for a roam schedule's switch."""
        return f"roam_schedule_{schedule_id}"

    @property
    def schedule(self) -> OpenSchedule | None:
        """Return this schedule from the latest poll."""
        return self.coordinator.data.open_schedules.get(self.schedule_id)

    @property
    def available(self) -> bool:
        """Available while the schedule still exists."""
        return self.coordinator.last_update_success and self.schedule is not None

    @property
    def is_on(self) -> bool | None:
        """Return whether the schedule is enabled."""
        schedule = self.schedule
        return self.settled(schedule.enabled if schedule else None)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return when the schedule holds the door open."""
        schedule = self.schedule
        return _schedule_attributes(schedule) if schedule else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable the schedule."""
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable the schedule."""
        await self._set(False)

    async def _set(self, enabled: bool) -> None:
        schedule = self.schedule
        await self.async_command_expecting(
            enabled,
            schedule.enabled if schedule else None,
            lambda: self.coordinator.client.set_open_schedule_enabled(
                self.door_id, self.schedule_id, enabled
            ),
        )
