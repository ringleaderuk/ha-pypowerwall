"""Events the integration fires for things that aren't entity state changes.

Each event carries the Powerwall's device_id, so it shows on the device's
Activity (see logbook.py) and can trigger automations, for example a
notification when a tariff write fails or the gateway raises an alert.
"""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN

EVENT_EXPORT_WINDOW_SET = f"{DOMAIN}_export_window_set"
EVENT_EXPORT_WINDOWS_CLEARED = f"{DOMAIN}_export_windows_cleared"
EVENT_TARIFF_WRITTEN = f"{DOMAIN}_tariff_written"
EVENT_TARIFF_WRITE_FAILED = f"{DOMAIN}_tariff_write_failed"
EVENT_ALERT = f"{DOMAIN}_alert"
EVENT_MAX_BACKUP = f"{DOMAIN}_max_backup"

ALL_EVENTS = (
    EVENT_EXPORT_WINDOW_SET,
    EVENT_EXPORT_WINDOWS_CLEARED,
    EVENT_TARIFF_WRITTEN,
    EVENT_TARIFF_WRITE_FAILED,
    EVENT_ALERT,
    EVENT_MAX_BACKUP,
)


@callback
def device_id(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    """The entry's Powerwall device, looked up within the entry so it can't be ambiguous."""
    identifier = (DOMAIN, entry.unique_id)
    for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
        if identifier in device.identifiers:
            return device.id
    return None


@callback
def async_fire(
    hass: HomeAssistant, entry: ConfigEntry, event_type: str, data: dict[str, Any] | None = None
) -> None:
    hass.bus.async_fire(
        event_type,
        {
            "device_id": device_id(hass, entry),
            "entry_id": entry.entry_id,
            **(data or {}),
        },
    )
