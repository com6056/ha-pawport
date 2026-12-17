"""The Pawport integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import PawportClient
from .const import CONF_AUTH_TOKEN, DOMAIN, ISSUE_FIELD_DROPPED
from .coordinator import PawportCoordinator
from .entity import device_identifiers, tag_identifier

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.COVER,
    Platform.LIGHT,
    Platform.LOCK,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.UPDATE,
]

type PawportConfigEntry = ConfigEntry[PawportCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: PawportConfigEntry) -> bool:
    """Set up Pawport from a config entry."""
    client = PawportClient(async_get_clientsession(hass), entry.data[CONF_AUTH_TOKEN])
    coordinator = PawportCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    _clear_old_issues(hass, entry)
    coordinator.sync_issues()
    # A device missing from a read that left a field out may only be unread.
    if not client.dropped_fields("authDataGet"):
        _remove_stale_devices(hass, entry, device_identifiers(coordinator.data))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    @callback
    def _sync_firmware() -> None:
        _sync_firmware_versions(hass, coordinator)

    _sync_firmware()
    entry.async_on_unload(coordinator.async_add_listener(_sync_firmware))
    return True


def _sync_firmware_versions(hass: HomeAssistant, coordinator: PawportCoordinator) -> None:
    """Keep each device's firmware version current.

    Entities set it only when they are created, so without this a firmware
    update showed the old version on the device page until a restart.
    """
    account = coordinator.data
    versions: dict[str, str | None] = {
        door_id: door.state.firmware_version
        for door_id, door in account.doors.items()
        if door.state
    }
    for tag_id, firmware in (account.tag_firmware or {}).items():
        versions[tag_identifier(tag_id)] = firmware.version
    registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(registry, coordinator.config_entry.entry_id):
        for domain, identifier in device.identifiers:
            version = versions.get(identifier) if domain == DOMAIN else None
            if version and device.sw_version != version:
                registry.async_update_device(device.id, sw_version=version)


async def async_unload_entry(hass: HomeAssistant, entry: PawportConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: PawportConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Allow removing a door, pet, or tag the account no longer has.

    Not while a field is left out of the main read: something missing from it
    may only be unread.
    """
    if entry.runtime_data.client.dropped_fields("authDataGet"):
        return False
    current = device_identifiers(entry.runtime_data.data)
    return not any(
        identifier[0] == DOMAIN and identifier[1] in current for identifier in device.identifiers
    )


def _clear_old_issues(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop this entry's repair issues; each start reads every field afresh."""
    prefix = f"{ISSUE_FIELD_DROPPED}{entry.entry_id}_"
    registry = ir.async_get(hass)
    for domain, issue_id in list(registry.issues):
        if domain == DOMAIN and issue_id.startswith(prefix):
            ir.async_delete_issue(hass, DOMAIN, issue_id)


async def async_remove_entry(hass: HomeAssistant, entry: PawportConfigEntry) -> None:
    """Remove the entry's repair issues along with it."""
    _clear_old_issues(hass, entry)


def _remove_stale_devices(
    hass: HomeAssistant, entry: PawportConfigEntry, current: set[str]
) -> None:
    """Remove devices for doors, pets, and tags no longer on the account."""
    registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        ids = {i[1] for i in device.identifiers if i[0] == DOMAIN}
        if ids and not ids & current:
            registry.async_remove_device(device.id)
