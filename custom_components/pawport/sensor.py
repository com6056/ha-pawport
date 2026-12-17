"""Sensors for Pawport doors, pets, and tags."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta, tzinfo
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfElectricPotential, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.util import dt as dt_util

from . import PawportConfigEntry
from .entity import (
    PawportDoorEntity,
    PawportPetEntity,
    PawportTagEntity,
    async_add_door_feature_entities,
    async_add_new_entities,
)
from .models import DoorHealth, DoorState, Pet, Tag, TagSleep

PARALLEL_UPDATES = 0

type SensorValue = int | float | str | datetime | None


@dataclass(frozen=True, kw_only=True)
class DoorSensorDescription(SensorEntityDescription):
    """Describes a door sensor."""

    value_fn: Callable[[DoorState], SensorValue]
    # Whether the door has the hardware this reads; no entity until it does.
    exists_fn: Callable[[DoorState], bool] | None = None


@dataclass(frozen=True, kw_only=True)
class PetSensorDescription(SensorEntityDescription):
    """Describes a pet sensor."""

    value_fn: Callable[[Pet], SensorValue]


@dataclass(frozen=True, kw_only=True)
class TagSensorDescription(SensorEntityDescription):
    """Describes a tag sensor."""

    value_fn: Callable[[Tag], SensorValue]


def _today(pet: Pet) -> bool:
    """Return whether the pet's latest activity is for today.

    The cloud reports only the latest day with activity, so on a day the pet
    has not used the door yet, today's counts are zero rather than that day's.
    Days follow the Pawport home's time zone, as the cloud counts them.
    """
    return pet.activity is not None and pet.activity.day == dt_util.now(pet.timezone).date()


def _last_door_event(pet: Pet) -> str | None:
    transit = pet.last_transit
    if transit is None or transit.opened_from_inside is None:
        return None
    return "opened_from_inside" if transit.opened_from_inside else "came_in"


DOOR_SENSORS: tuple[DoorSensorDescription, ...] = (
    DoorSensorDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: s.battery_level,
        # The battery is an optional accessory; without one the door reads 0.
        exists_fn=lambda s: s.has_battery is True,
    ),
    DoorSensorDescription(
        key="last_seen",
        translation_key="last_seen",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        # The door reports about every 5 minutes (2 before firmware 3.x), and
        # on every door event, so this changes that often.
        entity_registry_enabled_default=False,
        value_fn=lambda s: s.updated_at,
    ),
)

PET_SENSORS: tuple[PetSensorDescription, ...] = (
    PetSensorDescription(
        key="last_door_event",
        translation_key="last_door_event",
        device_class=SensorDeviceClass.ENUM,
        options=["came_in", "opened_from_inside"],
        value_fn=_last_door_event,
    ),
    PetSensorDescription(
        key="last_trip",
        translation_key="last_trip",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda p: p.last_transit.transit_at if p.last_transit else None,
    ),
    PetSensorDescription(
        key="trips_today",
        translation_key="trips_today",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda p: (p.activity.trips_outside or 0) if p.activity and _today(p) else 0,
    ),
    PetSensorDescription(
        key="time_outside_today",
        translation_key="time_outside_today",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda p: (p.activity.time_outside or 0) if p.activity and _today(p) else 0,
    ),
)

# Successive reports of one boot can put it a minute apart.
BOOT_JITTER = timedelta(minutes=2)

# When the door last started, from its uptime (firmware 3.x).
LAST_RESTART = SensorEntityDescription(
    key="last_restart",
    translation_key="last_restart",
    device_class=SensorDeviceClass.TIMESTAMP,
    entity_category=EntityCategory.DIAGNOSTIC,
)


@dataclass(frozen=True, kw_only=True)
class TagRestDescription(SensorEntityDescription):
    """Describes a reading from a tag's Sleep mode rests."""

    value_fn: Callable[[TagSleep, tzinfo | None], SensorValue]


def _midnight(zone: tzinfo | None) -> datetime:
    """Return today's midnight in the pet's home time zone, like its trips."""
    # Through UTC, so a zone whose clocks change at midnight gets a real time.
    local = datetime.combine(
        dt_util.now(zone).date(), time(), zone or dt_util.get_default_time_zone()
    )
    return local.astimezone(UTC).astimezone(local.tzinfo)


def _rests_today(sleep: TagSleep, zone: tzinfo | None) -> int:
    """Count today's rests."""
    return sleep.rests_since(_midnight(zone))


# Each rest is a stretch Sleep mode paused the tag while the pet lay still
# near the door. Tags report them through the door, so they only arrive
# while the tag is near one, and only with Sleep mode on.
TAG_REST_SENSORS: tuple[TagRestDescription, ...] = (
    TagRestDescription(
        key="last_rest",
        translation_key="last_rest",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda sleep, _zone: sleep.last_rest,
    ),
    # TOTAL with a midnight reset, not TOTAL_INCREASING: the cloud returns a
    # limited window of rests, so the count can drop without being a reset.
    TagRestDescription(
        key="rests_today",
        translation_key="rests_today",
        state_class=SensorStateClass.TOTAL,
        value_fn=_rests_today,
    ),
)

TAG_SENSORS: tuple[TagSensorDescription, ...] = (
    TagSensorDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda t: t.battery_level,
    ),
    TagSensorDescription(
        key="battery_voltage",
        translation_key="battery_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        suggested_display_precision=2,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda t: t.battery_voltage,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PawportConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up door, pet, and tag sensors."""
    coordinator = entry.runtime_data
    async_add_door_feature_entities(
        coordinator,
        async_add_entities,
        DOOR_SENSORS,
        lambda description, state: (
            description.exists_fn is None or (state is not None and description.exists_fn(state))
        ),
        lambda door_id, description: DoorSensor(coordinator, door_id, description),
    )
    async_add_new_entities(
        coordinator,
        async_add_entities,
        lambda a: a.pets,
        lambda pet_id: [PetSensor(coordinator, pet_id, d) for d in PET_SENSORS],
    )
    async_add_new_entities(
        coordinator,
        async_add_entities,
        lambda a: a.tags,
        lambda tag_id: [TagSensor(coordinator, tag_id, d) for d in TAG_SENSORS],
    )
    async_add_new_entities(
        coordinator,
        async_add_entities,
        # Only once a door has reported its uptime (firmware 3.x).
        lambda a: [
            d for d, h in (a.door_health or {}).items() if d in a.doors and h.booted_at is not None
        ],
        lambda door_id: [LastRestartSensor(coordinator, door_id, LAST_RESTART)],
    )
    async_add_new_entities(
        coordinator,
        async_add_entities,
        # Only tags that support Sleep mode.
        lambda a: [t for t, s in (a.tag_sleep or {}).items() if t in a.tags and s.supported],
        lambda tag_id: [TagRestSensor(coordinator, tag_id, d) for d in TAG_REST_SENSORS],
    )


class DoorSensor(PawportDoorEntity, SensorEntity):
    """A door reading."""

    entity_description: DoorSensorDescription

    @property
    def available(self) -> bool:
        """Unavailable if the hardware this reads was removed."""
        state = self.door_state
        if not super().available or state is None:
            return False
        exists = self.entity_description.exists_fn
        return exists is None or exists(state)

    @property
    def native_value(self) -> SensorValue:
        """Return the reading."""
        state = self.door_state
        return self.entity_description.value_fn(state) if state else None


class PetSensor(PawportPetEntity, SensorEntity):
    """A pet reading."""

    entity_description: PetSensorDescription

    @property
    def native_value(self) -> SensorValue:
        """Return the reading."""
        pet = self.pet
        return self.entity_description.value_fn(pet) if pet else None


class TagSensor(PawportTagEntity, RestoreSensor):
    """A tag reading that keeps its last good value.

    A tag only reports when it passes the door, and sometimes reports a junk
    battery voltage that the model turns into no reading. The cell hasn't
    changed, so the last good value stands until the next real one, across a
    restart too. A tag removed from the account still goes unavailable.
    """

    entity_description: TagSensorDescription
    _last: SensorValue = None

    async def async_added_to_hass(self) -> None:
        """Restore the last good value, then take the current reading."""
        await super().async_added_to_hass()
        data = await self.async_get_last_sensor_data()
        if data is not None and isinstance(data.native_value, int | float):
            self._last = data.native_value
        self._update_last()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._update_last()
        super()._handle_coordinator_update()

    def _update_last(self) -> None:
        tag = self.tag
        value = self.entity_description.value_fn(tag) if tag else None
        if value is not None:
            self._last = value

    @property
    def native_value(self) -> SensorValue:
        """Return the last good reading."""
        return self._last


@dataclass
class _BootData(ExtraStoredData):
    """The boot a Last restart value belongs to, kept across restarts."""

    generation: str | None
    booted_at: datetime | None

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict."""
        return {
            "generation": self.generation,
            "booted_at": self.booted_at.isoformat() if self.booted_at else None,
        }


class LastRestartSensor(PawportDoorEntity, SensorEntity, RestoreEntity):
    """When the door last started.

    Worked out from the door's uptime at each report, so successive reports
    can differ by a minute. The value only moves for a new boot generation
    or a change of BOOT_JITTER or more (a wrong first reading, or a door that
    reports no generation), and it survives a Home Assistant restart, so an
    automation on it doesn't fire for a restart that never happened.
    """

    _boot: _BootData | None = None

    async def async_added_to_hass(self) -> None:
        """Restore the boot this entity last showed."""
        await super().async_added_to_hass()
        if (data := await self.async_get_last_extra_data()) is not None:
            stored = data.as_dict()
            raw = stored.get("booted_at")
            booted_at = dt_util.parse_datetime(raw) if isinstance(raw, str) else None
            generation = stored.get("generation")
            self._boot = _BootData(generation if isinstance(generation, str) else None, booted_at)

    @property
    def extra_restore_state_data(self) -> _BootData | None:
        """Return the boot to restore."""
        return self._boot

    @property
    def health(self) -> DoorHealth | None:
        """Return this door's health from the latest diagnostics query."""
        return (self.coordinator.data.door_health or {}).get(self.door_id)

    @property
    def available(self) -> bool:
        """Unavailable while the health query is not answering."""
        return super().available and self.health is not None

    @property
    def native_value(self) -> datetime | None:
        """Return when the door started."""
        health = self.health
        if health is None or health.booted_at is None:
            return self._boot.booted_at if self._boot else None
        boot = self._boot
        if (
            boot is None
            or boot.booted_at is None
            or (health.boot_generation is not None and health.boot_generation != boot.generation)
            or abs(health.booted_at - boot.booted_at) >= BOOT_JITTER
        ):
            self._boot = _BootData(health.boot_generation, health.booted_at)
        return self._boot.booted_at if self._boot else None


class TagRestSensor(PawportTagEntity, SensorEntity):
    """A reading from a tag's Sleep mode rests."""

    entity_description: TagRestDescription

    @property
    def sleep(self) -> TagSleep | None:
        """Return this tag's rests from the latest diagnostics query."""
        return (self.coordinator.data.tag_sleep or {}).get(self.tag_id)

    @property
    def available(self) -> bool:
        """Unavailable while the rest history query is not answering."""
        return super().available and self.sleep is not None

    @property
    def _zone(self) -> tzinfo | None:
        tag = self.tag
        pet = self.coordinator.data.pets.get(tag.pet_id or "") if tag else None
        return pet.timezone if pet else None

    @property
    def native_value(self) -> SensorValue:
        """Return the reading."""
        sleep = self.sleep
        if sleep is None:  # pragma: no cover - not read while unavailable
            return None
        return self.entity_description.value_fn(sleep, self._zone)

    @property
    def last_reset(self) -> datetime | None:
        """Return midnight for the daily count."""
        if self.entity_description.state_class is not SensorStateClass.TOTAL:
            return None
        return _midnight(self._zone)
