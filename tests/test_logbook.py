"""Tests for the Activity panel descriptions of the integration's events."""

from homeassistant.components.logbook import LOGBOOK_ENTRY_MESSAGE, LOGBOOK_ENTRY_NAME
from homeassistant.core import Event, HomeAssistant

from custom_components.pypowerwall.const import DOMAIN
from custom_components.pypowerwall.events import (
    ALL_EVENTS,
    EVENT_ALERT,
    EVENT_EXPORT_WINDOW_SET,
    EVENT_EXPORT_WINDOWS_CLEARED,
    EVENT_MAX_BACKUP,
    EVENT_TARIFF_WRITE_FAILED,
    EVENT_TARIFF_WRITTEN,
)
from custom_components.pypowerwall.logbook import async_describe_events


async def _describers(hass: HomeAssistant) -> dict:
    await hass.config.async_set_time_zone("Europe/London")
    found = {}

    def _register(domain, event_type, describe):
        assert domain == DOMAIN
        found[event_type] = describe

    async_describe_events(hass, _register)
    return found


async def test_every_event_is_described(hass: HomeAssistant) -> None:
    assert set(await _describers(hass)) == set(ALL_EVENTS)


async def test_messages(hass: HomeAssistant) -> None:
    describe = await _describers(hass)

    def message(event_type, data):
        entry = describe[event_type](Event(event_type, data))
        assert entry[LOGBOOK_ENTRY_NAME] == "Powerwall"
        return entry[LOGBOOK_ENTRY_MESSAGE]

    assert (
        message(
            EVENT_EXPORT_WINDOW_SET,
            {
                "start": "2026-11-27T16:00:00+00:00",
                "end": "2026-11-27T17:00:00+00:00",
                "price": 0.42164,
            },
        )
        == "export window set for 27 Nov 16:00–17:00 at 42.2p/kWh"
    )
    assert (
        message(
            EVENT_EXPORT_WINDOW_SET,
            {"start": "2026-11-27T23:30:00+00:00", "end": "2026-11-28T00:30:00+00:00", "price": 2},
        )
        == "export window set for 27 Nov 23:30–28 Nov 00:30 at 200.0p/kWh"
    )
    assert message(EVENT_EXPORT_WINDOWS_CLEARED, {"count": 2}) == "export windows cleared"
    assert (
        message(EVENT_TARIFF_WRITTEN, {"reason": "daily refresh", "windows": 1})
        == "Tesla tariff updated (daily refresh, 1 export window)"
    )
    assert (
        message(
            EVENT_TARIFF_WRITE_FAILED,
            {"reason": "retry", "retry_minutes": 15, "error": "no rates yet"},
        )
        == "Tesla tariff update failed (retry), retrying in 15 minutes: no rates yet"
    )
    assert (
        message(EVENT_ALERT, {"alert": "BatteryFault", "state": "raised"})
        == "gateway alert BatteryFault raised"
    )
    assert (
        message(EVENT_MAX_BACKUP, {"action": "schedule", "duration_seconds": 7200})
        == "max backup scheduled for 120 minutes"
    )
    assert message(EVENT_MAX_BACKUP, {"action": "cancel"}) == "max backup cancelled"
