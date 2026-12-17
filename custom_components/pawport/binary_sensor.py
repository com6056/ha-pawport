"""Binary sensors for Pawport."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.components.binary_sensor.const import BinarySensorDeviceClass
from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import PawportConfigEntry
from .coordinator import PawportCoordinator
from .entity import (
    PawportDoorEntity,
    PawportTagEntity,
    async_add_door_feature_entities,
    async_add_new_entities,
)
from .models import (
    SENSOR_EXTERNAL,
    SENSOR_INSIDE,
    SENSOR_OUTDOOR_DOOR,
    SENSOR_OUTSIDE,
    Account,
    DoorHealth,
    DoorState,
    SensorModule,
)

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class PawportBinarySensorDescription(BinarySensorEntityDescription):
    """Describes a door binary sensor."""

    value_fn: Callable[[DoorState], bool | None]
    # Whether the door has the hardware this reads; no entity until it does.
    exists_fn: Callable[[DoorState], bool] | None = None


BINARY_SENSORS: tuple[PawportBinarySensorDescription, ...] = (
    PawportBinarySensorDescription(
        key="charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        value_fn=lambda s: s.charging,
        # The battery is an optional accessory.
        exists_fn=lambda s: s.has_battery is True,
    ),
    PawportBinarySensorDescription(
        key="plugged_in",
        translation_key="plugged_in",
        device_class=BinarySensorDeviceClass.PLUG,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.plugged_in,
    ),
    PawportBinarySensorDescription(
        key="online",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.online,
    ),
    # On after the door reports a jam or an alarm, until it moves normally again.
    PawportBinarySensorDescription(
        key="problem",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda s: s.problem,
    ),
    # On while the weather lock is holding the door shut.
    PawportBinarySensorDescription(
        key="rain_lock_active",
        translation_key="rain_lock_active",
        value_fn=lambda s: s.rain_lock_active,
    ),
    PawportBinarySensorDescription(
        key="lightning_lock_active",
        translation_key="lightning_lock_active",
        value_fn=lambda s: s.lightning_lock_active,
    ),
)

# One per sensor module the door reports, keyed by its sensorType.
SENSOR_MODULES: dict[int, BinarySensorEntityDescription] = {
    sensor_type: BinarySensorEntityDescription(
        key=key,
        translation_key=key,
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
    )
    for sensor_type, key in (
        (SENSOR_INSIDE, "inside_sensor"),
        (SENSOR_OUTSIDE, "outside_sensor"),
        (SENSOR_OUTDOOR_DOOR, "outdoor_door_sensor"),
        (SENSOR_EXTERNAL, "external_sensor"),
    )
}

# The door's own health report (firmware 3.x), from its separate query.
HEALTH = BinarySensorEntityDescription(
    key="health",
    translation_key="health",
    device_class=BinarySensorDeviceClass.PROBLEM,
    entity_category=EntityCategory.DIAGNOSTIC,
)

# Whether Sleep mode is on for a tag; it is switched in the Pawport app, which
# needs the tag at the door to do it.
TAG_SLEEP_MODE = BinarySensorEntityDescription(
    key="sleep_mode",
    translation_key="sleep_mode",
    entity_category=EntityCategory.DIAGNOSTIC,
)

TAG_ONLINE = BinarySensorEntityDescription(
    key="online",
    device_class=BinarySensorDeviceClass.CONNECTIVITY,
    entity_category=EntityCategory.DIAGNOSTIC,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PawportConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up door and tag binary sensors."""
    coordinator = entry.runtime_data
    async_add_door_feature_entities(
        coordinator,
        async_add_entities,
        BINARY_SENSORS,
        lambda description, state: (
            description.exists_fn is None or (state is not None and description.exists_fn(state))
        ),
        lambda door_id, description: PawportBinarySensor(coordinator, door_id, description),
    )
    async_add_new_entities(
        coordinator,
        async_add_entities,
        _sensor_module_ids,
        lambda object_id: [PawportSensorModule(coordinator, *_split(object_id))],
        remove_gone=(Platform.BINARY_SENSOR, _sensor_module_unique_id),
    )
    async_add_new_entities(
        coordinator,
        async_add_entities,
        lambda a: a.tags,
        lambda tag_id: [PawportTagOnline(coordinator, tag_id, TAG_ONLINE)],
    )
    async_add_new_entities(
        coordinator,
        async_add_entities,
        # Only doors that send a report (firmware 3.x), so older doors get no
        # entity that would read unknown forever.
        lambda a: [d for d, h in (a.door_health or {}).items() if d in a.doors and h.has_report],
        lambda door_id: [PawportDoorHealth(coordinator, door_id, HEALTH)],
    )
    async_add_new_entities(
        coordinator,
        async_add_entities,
        lambda a: [t for t, s in (a.tag_sleep or {}).items() if t in a.tags and s.supported],
        lambda tag_id: [PawportTagSleepMode(coordinator, tag_id, TAG_SLEEP_MODE)],
    )


def _sensor_module_ids(account: Account) -> list[str]:
    """Return ``door_id/sensor_type`` for every sensor module this integration knows."""
    return [
        f"{door_id}/{sensor_type}"
        for door_id, door in account.doors.items()
        for sensor_type in door.sensors
        if sensor_type in SENSOR_MODULES
    ]


def _split(object_id: str) -> tuple[str, int]:
    door_id, _, sensor_type = object_id.rpartition("/")
    return door_id, int(sensor_type)


def _sensor_module_unique_id(object_id: str) -> str:
    door_id, sensor_type = _split(object_id)
    return f"{door_id}_{SENSOR_MODULES[sensor_type].key}"


class PawportBinarySensor(PawportDoorEntity, BinarySensorEntity):
    """A boolean door reading."""

    entity_description: PawportBinarySensorDescription

    @property
    def available(self) -> bool:
        """Unavailable if the hardware this reads was removed."""
        state = self.door_state
        if not super().available or state is None:
            return False
        exists = self.entity_description.exists_fn
        return exists is None or exists(state)

    @property
    def is_on(self) -> bool | None:
        """Return the reading."""
        state = self.door_state
        return self.entity_description.value_fn(state) if state else None


class PawportSensorModule(PawportDoorEntity, BinarySensorEntity):
    """Whether one of a door's sensor modules is connected."""

    def __init__(self, coordinator: PawportCoordinator, door_id: str, sensor_type: int) -> None:
        """Initialize for one sensor module."""
        super().__init__(coordinator, door_id, SENSOR_MODULES[sensor_type])
        self.sensor_type = sensor_type

    @property
    def sensor(self) -> SensorModule | None:
        """Return this sensor module from the latest poll."""
        door = self.door
        return door.sensors.get(self.sensor_type) if door else None

    @property
    def available(self) -> bool:
        """Available while the door still reports this sensor module."""
        return self.coordinator.last_update_success and self.sensor is not None

    @property
    def is_on(self) -> bool | None:
        """Return whether the sensor module is connected."""
        sensor = self.sensor
        return sensor.connected if sensor else None

    @property
    def extra_state_attributes(self) -> dict[str, object] | None:
        """Return the sensor module's own firmware version."""
        sensor = self.sensor
        return {"firmware_version": sensor.firmware_version} if sensor else None


class PawportTagOnline(PawportTagEntity, BinarySensorEntity):
    """Whether a Smart Pet Tag is reachable."""

    @property
    def is_on(self) -> bool | None:
        """Return whether the tag is online."""
        tag = self.tag
        return tag.is_online if tag else None


class PawportDoorHealth(PawportDoorEntity, BinarySensorEntity):
    """On when the door's own health report names a problem.

    Its attributes carry the report, so the problem can be read off the
    entity. Unknown while the door is offline or its report is stale, since
    the cloud keeps serving the last one; unavailable while the health query
    is not answering.
    """

    @property
    def health(self) -> DoorHealth | None:
        """Return this door's health from the latest diagnostics query."""
        return (self.coordinator.data.door_health or {}).get(self.door_id)

    @property
    def available(self) -> bool:
        """Unavailable while the health query is not answering."""
        return super().available and self.health is not None

    @property
    def is_on(self) -> bool | None:
        """Return whether the door reports a problem."""
        health, state = self.health, self.door_state
        if health is None or state is None or not state.online:
            return None
        return health.problem(dt_util.utcnow())

    @property
    def extra_state_attributes(self) -> dict[str, object] | None:
        """Return the door's report."""
        health = self.health
        if health is None:  # pragma: no cover - not read while unavailable
            return None
        return {**health.health, "fault_mask": health.fault_mask}


class PawportTagSleepMode(PawportTagEntity, BinarySensorEntity):
    """Whether Sleep mode is on for a tag."""

    @property
    def available(self) -> bool:
        """Unavailable while the rest history query is not answering."""
        return (
            super().available
            and (self.coordinator.data.tag_sleep or {}).get(self.tag_id) is not None
        )

    @property
    def is_on(self) -> bool | None:
        """Return whether Sleep mode is on."""
        sleep = (self.coordinator.data.tag_sleep or {}).get(self.tag_id)
        return sleep.enabled if sleep else None
