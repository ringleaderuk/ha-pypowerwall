"""Tests for the events and log lines the integration produces outside entity states."""

import logging
from unittest.mock import patch

import pytest
from conftest import DIN, make_fake_pw
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events

from custom_components.pypowerwall.const import (
    CONF_CONN_TYPE,
    CONF_GW_PWD,
    CONF_RSA_KEY_PATH,
    CONN_TYPE_TEDAPI_V1R,
    DOMAIN,
)
from custom_components.pypowerwall.events import EVENT_ALERT, EVENT_MAX_BACKUP

CONNECT_TARGET = "custom_components.pypowerwall.coordinator.pypowerwall.Powerwall"
V1R_ENTRY_DATA = {
    CONF_CONN_TYPE: CONN_TYPE_TEDAPI_V1R,
    "host": "192.168.91.1",
    CONF_GW_PWD: "secret",
    CONF_RSA_KEY_PATH: "/key.pem",
}


async def _setup_entry(hass: HomeAssistant, pw) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=V1R_ENTRY_DATA)
    entry.add_to_hass(hass)
    with patch(CONNECT_TARGET, return_value=pw):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def test_alerts_raised_and_cleared_fire_events(hass: HomeAssistant) -> None:
    pw = make_fake_pw(alerts=["SystemConnectedToGrid"])
    entry = await _setup_entry(hass, pw)
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    events = async_capture_events(hass, EVENT_ALERT)

    pw.alerts.return_value = ["SystemConnectedToGrid", "BatteryFault"]
    await entry.runtime_data.async_refresh()
    pw.alerts.return_value = ["BatteryFault"]
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert [(e.data["alert"], e.data["state"]) for e in events] == [
        ("BatteryFault", "raised"),
        ("SystemConnectedToGrid", "cleared"),
    ]
    assert events[0].data["device_id"] == device.id


async def test_alerts_active_at_startup_are_not_events(hass: HomeAssistant) -> None:
    events = async_capture_events(hass, EVENT_ALERT)
    await _setup_entry(hass, make_fake_pw(alerts=["BatteryFault"]))
    await hass.async_block_till_done()
    assert events == []


async def test_setting_changes_are_logged(hass: HomeAssistant, caplog) -> None:
    pw = make_fake_pw(battery_mode="self_consumption", grid_status="UP")
    entry = await _setup_entry(hass, pw)
    caplog.set_level(logging.INFO, logger="custom_components.pypowerwall")

    pw.get_mode.return_value = "autonomous"
    pw.grid_status.return_value = "DOWN"
    await entry.runtime_data.async_refresh()

    assert "battery mode changed: self_consumption -> autonomous" in caplog.text
    assert "Grid status changed: UP -> DOWN" in caplog.text


async def test_max_backup_fires_events(hass: HomeAssistant) -> None:
    await _setup_entry(hass, make_fake_pw())
    events = async_capture_events(hass, EVENT_MAX_BACKUP)

    await hass.services.async_call(
        DOMAIN, "schedule_max_backup", {"duration_seconds": 3600}, blocking=True
    )
    await hass.services.async_call(DOMAIN, "cancel_max_backup", {}, blocking=True)
    await hass.async_block_till_done()

    assert [e.data["action"] for e in events] == ["schedule", "cancel"]
    assert events[0].data["duration_seconds"] == 3600


async def test_refused_max_backup_fails_the_action(hass: HomeAssistant) -> None:
    pw = make_fake_pw()
    pw.schedule_max_backup.return_value = False
    await _setup_entry(hass, pw)
    events = async_capture_events(hass, EVENT_MAX_BACKUP)

    with pytest.raises(HomeAssistantError, match="max backup"):
        await hass.services.async_call(DOMAIN, "schedule_max_backup", {}, blocking=True)
    assert events == []
