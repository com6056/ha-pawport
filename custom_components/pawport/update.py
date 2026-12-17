"""Firmware update status for Pawport doors and tags.

Read-only on purpose: a firmware push from an unofficial client is a risk
worth leaving to the Pawport app.
"""

from __future__ import annotations

from homeassistant.components.update import UpdateDeviceClass, UpdateEntity, UpdateEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PawportConfigEntry
from .entity import (
    PawportDoorEntity,
    PawportTagEntity,
    async_add_door_entities,
    async_add_new_entities,
)
from .models import TagFirmware

PARALLEL_UPDATES = 0

DESCRIPTION = UpdateEntityDescription(
    key="firmware",
    device_class=UpdateDeviceClass.FIRMWARE,
    entity_category=EntityCategory.DIAGNOSTIC,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PawportConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up door and tag firmware status."""
    coordinator = entry.runtime_data
    async_add_door_entities(
        coordinator,
        async_add_entities,
        lambda door_id: [PawportFirmware(coordinator, door_id, DESCRIPTION)],
    )
    async_add_new_entities(
        coordinator,
        async_add_entities,
        # Only once a tag reports a version, so no entity reads unknown forever.
        lambda a: [
            t for t, f in (a.tag_firmware or {}).items() if t in a.tags and f.version is not None
        ],
        lambda tag_id: [PawportTagFirmware(coordinator, tag_id, DESCRIPTION)],
    )


class PawportFirmware(PawportDoorEntity, UpdateEntity):
    """Whether newer door firmware is available; install it from the Pawport app."""

    @property
    def installed_version(self) -> str | None:
        """Return the running firmware version."""
        state = self.door_state
        return state.firmware_version if state else None

    @property
    def latest_version(self) -> str | None:
        """Return the newest firmware Pawport offers for this door."""
        state = self.door_state
        return (state.latest_firmware_version or state.firmware_version) if state else None


class PawportTagFirmware(PawportTagEntity, UpdateEntity):
    """Whether newer tag firmware is available; install it from the Pawport app."""

    @property
    def firmware(self) -> TagFirmware | None:
        """Return this tag's firmware from the latest diagnostics query."""
        return (self.coordinator.data.tag_firmware or {}).get(self.tag_id)

    @property
    def available(self) -> bool:
        """Unavailable while the tag firmware query is not answering."""
        return super().available and self.firmware is not None

    @property
    def installed_version(self) -> str | None:
        """Return the running firmware version."""
        firmware = self.firmware
        return firmware.version if firmware else None

    @property
    def latest_version(self) -> str | None:
        """Return the newest firmware Pawport offers for this tag."""
        firmware = self.firmware
        return (firmware.latest_version or firmware.version) if firmware else None
