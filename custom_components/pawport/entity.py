"""Base entities for Pawport doors, pets, and tags."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
import time
from typing import Any

from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity, EntityDescription
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, LOGGER, MANUFACTURER, SETTLE_WINDOW
from .coordinator import PawportCoordinator
from .models import Account, Door, DoorState, Pet, Tag

_UNSET: Any = object()


def pet_identifier(pet_id: str) -> str:
    """Return the device identifier for a pet."""
    return f"pet_{pet_id}"


def tag_identifier(tag_id: str) -> str:
    """Return the device identifier for a tag."""
    return f"tag_{tag_id}"


def device_identifiers(account: Account) -> set[str]:
    """Return the identifier of every device the account currently has."""
    return (
        set(account.doors)
        | {pet_identifier(p) for p in account.pets}
        | {tag_identifier(t) for t in account.tags}
    )


class PawportEntity(CoordinatorEntity[PawportCoordinator]):
    """Base for every Pawport entity."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: PawportCoordinator, object_id: str, description: EntityDescription
    ) -> None:
        """Initialize for one door, pet, or tag."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{object_id}_{description.key}"
        # A value just asked for, shown until the cloud reports a change or
        # SETTLE_WINDOW passes; _UNSET when there is none. Each entity keeps
        # its own deadline, so one command never stretches another's.
        self._pending: Any = _UNSET
        self._pending_from: Any = None
        self._pending_until = 0.0

    # Whether the coordinator's door-only snapshot read can confirm this
    # entity's commands; schedules are not door state, so they say no.
    settles_from_snapshot = True

    def settled[V](self, reported: V) -> V:
        """Return the value asked for while the cloud still reports the old one.

        Any change from what the cloud reported when the command was sent
        ends the wait, whether it is the command landing or someone changing
        it at the door or in the app, so the newer reading is never hidden.
        """
        if self._pending is not _UNSET:
            if reported != self._pending_from or time.monotonic() >= self._pending_until:
                self._clear_pending()
            else:
                pending: V = self._pending
                return pending
        return reported

    async def async_will_remove_from_hass(self) -> None:
        """Stop holding the coordinator's follow-up polls once removed."""
        await super().async_will_remove_from_hass()
        self.coordinator.untrack_pending(self)

    def _clear_pending(self) -> None:
        if self._pending is not _UNSET:
            LOGGER.debug("%s settled", self.entity_id)
        self._pending = _UNSET
        self.coordinator.untrack_pending(self)

    async def async_command_expecting(
        self, expected: Any, reported: Any, command: Callable[[], Awaitable[None]]
    ) -> None:
        """Run a command and show ``expected`` until the cloud reports a change.

        ``reported`` is what the cloud shows now. The value shows at once and
        is dropped if the command fails, so a rejected change never looks
        applied. Asking for what is already reported shows nothing pending.
        """
        if expected != reported:
            self._pending, self._pending_from = expected, reported
            self._pending_until = time.monotonic() + SETTLE_WINDOW
            self.coordinator.track_pending(self)
        else:
            # Asking for what the cloud already reports, such as undoing a
            # command still landing, ends any earlier wait.
            self._clear_pending()
        self.async_write_ha_state()
        try:
            await self.coordinator.async_command(command)
        except Exception:
            self._clear_pending()
            self.async_write_ha_state()
            raise


class PawportDoorEntity(PawportEntity):
    """An entity belonging to one door."""

    def __init__(
        self, coordinator: PawportCoordinator, door_id: str, description: EntityDescription
    ) -> None:
        """Initialize for one door."""
        super().__init__(coordinator, door_id, description)
        self.door_id = door_id
        door = self.door
        state = door.state if door else None
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, door_id)},
            manufacturer=MANUFACTURER,
            model="Smart Pet Door",
            name=door.name if door else None,
            sw_version=state.firmware_version if state else None,
        )

    @property
    def door(self) -> Door | None:
        """Return this door from the latest poll."""
        return self.coordinator.data.doors.get(self.door_id)

    @property
    def door_state(self) -> DoorState | None:
        """Return this door's live state from the latest poll."""
        door = self.door
        return door.state if door else None

    @property
    def available(self) -> bool:
        """Available while the poll succeeds and the door reports state."""
        return super().available and self.door_state is not None

    async def async_send(
        self, command: str, arguments: dict[str, object], expected: Any, reported: Any
    ) -> None:
        """Send a command to this door and refresh, showing ``expected`` while it lands."""
        await self.async_command_expecting(
            expected,
            reported,
            lambda: self.coordinator.client.send_door_command(self.door_id, command, arguments),
        )


class PawportPetEntity(PawportEntity):
    """An entity belonging to one pet."""

    def __init__(
        self, coordinator: PawportCoordinator, pet_id: str, description: EntityDescription
    ) -> None:
        """Initialize for one pet."""
        super().__init__(coordinator, pet_identifier(pet_id), description)
        self.pet_id = pet_id
        pet = self.pet
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, pet_identifier(pet_id))},
            name=pet.name if pet else None,
            model=pet.species if pet else None,
        )

    @property
    def pet(self) -> Pet | None:
        """Return this pet from the latest poll."""
        return self.coordinator.data.pets.get(self.pet_id)

    @property
    def available(self) -> bool:
        """Available while the poll succeeds and the pet is on the account."""
        return super().available and self.pet is not None


class PawportTagEntity(PawportEntity):
    """An entity belonging to one Smart Pet Tag."""

    def __init__(
        self, coordinator: PawportCoordinator, tag_id: str, description: EntityDescription
    ) -> None:
        """Initialize for one tag."""
        super().__init__(coordinator, tag_identifier(tag_id), description)
        self.tag_id = tag_id
        tag = self.tag
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, tag_identifier(tag_id))},
            manufacturer=MANUFACTURER,
            model="Smart Pet Tag",
            name=tag.name if tag else None,
        )

    @property
    def tag(self) -> Tag | None:
        """Return this tag from the latest poll."""
        return self.coordinator.data.tags.get(self.tag_id)

    @property
    def available(self) -> bool:
        """Available while the poll succeeds and the tag is on the account."""
        return super().available and self.tag is not None


def async_add_new_entities(
    coordinator: PawportCoordinator,
    async_add_entities: AddConfigEntryEntitiesCallback,
    ids: Callable[[Account], Iterable[str]],
    factory: Callable[[str], Iterable[Entity]],
    *,
    remove_gone: tuple[str, Callable[[str], str]] | None = None,
) -> None:
    """Add entities for every object ``ids`` yields, including ones added later.

    Objects that own a device (doors, pets, tags) are cleaned up through the
    device registry. For ones that do not, such as schedules, ``remove_gone``
    names the entity platform and maps an object ID to its entity's unique ID,
    and the entity is removed from the registry once the object disappears.
    """
    known: set[str] = set()

    @callback
    def _add_new() -> None:
        current = set(ids(coordinator.data))
        # While a field is left out of the main read, something missing from it
        # may only be unread, so nothing is removed until it reads in full.
        if remove_gone is not None and not coordinator.client.dropped_fields("authDataGet"):
            platform, unique_id = remove_gone
            registry = er.async_get(coordinator.hass)
            for gone in known - current:
                if entity_id := registry.async_get_entity_id(platform, DOMAIN, unique_id(gone)):
                    registry.async_remove(entity_id)
            known.intersection_update(current)
        new = current - known
        if not new:
            return
        known.update(new)
        async_add_entities(entity for object_id in sorted(new) for entity in factory(object_id))

    _add_new()
    coordinator.config_entry.async_on_unload(coordinator.async_add_listener(_add_new))


def async_add_door_feature_entities[D: EntityDescription](
    coordinator: PawportCoordinator,
    async_add_entities: AddConfigEntryEntitiesCallback,
    descriptions: Iterable[D],
    exists: Callable[[D, DoorState | None], bool],
    factory: Callable[[str, D], Entity],
) -> None:
    """Add an entity per door and description once the door has that feature.

    Like core's ``exists_fn``: a door without, say, a battery gets no battery
    entities at all, and they appear on the poll after one is fitted.
    """
    by_key = {d.key: d for d in descriptions}

    def ids(account: Account) -> list[str]:
        return [
            f"{door_id}/{key}"
            for door_id, door in account.doors.items()
            for key, description in by_key.items()
            if exists(description, door.state)
        ]

    def build(object_id: str) -> list[Entity]:
        door_id, _, key = object_id.rpartition("/")
        return [factory(door_id, by_key[key])]

    async_add_new_entities(coordinator, async_add_entities, ids, build)


def async_add_door_entities(
    coordinator: PawportCoordinator,
    async_add_entities: AddConfigEntryEntitiesCallback,
    factory: Callable[[str], Iterable[Entity]],
) -> None:
    """Add entities for every door, including doors added to the account later."""
    async_add_new_entities(coordinator, async_add_entities, lambda a: a.doors, factory)
