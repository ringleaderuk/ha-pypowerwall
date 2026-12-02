"""Describe the integration's events for the Activity panel (logbook)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.components.logbook import LOGBOOK_ENTRY_MESSAGE, LOGBOOK_ENTRY_NAME
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .events import (
    EVENT_ALERT,
    EVENT_EXPORT_WINDOW_SET,
    EVENT_EXPORT_WINDOWS_CLEARED,
    EVENT_MAX_BACKUP,
    EVENT_TARIFF_WRITE_FAILED,
    EVENT_TARIFF_WRITTEN,
)

NAME = "Powerwall"


def _time(value: Any) -> str:
    parsed = dt_util.parse_datetime(str(value)) if value else None
    if parsed is None:
        return str(value)
    return dt_util.as_local(parsed).strftime("%d %b %H:%M")


def _pence(price: Any) -> str:
    try:
        return f"{float(price) * 100:.1f}p/kWh"
    except (TypeError, ValueError):
        return str(price)


def _window_set(data: dict[str, Any]) -> str:
    end = _time(data.get("end"))
    start = _time(data.get("start"))
    if start[:6] == end[:6]:
        end = end[7:]
    return f"export window set for {start}–{end} at {_pence(data.get('price'))}"


def _tariff_written(data: dict[str, Any]) -> str:
    windows = data.get("windows", 0)
    plural = "window" if windows == 1 else "windows"
    return f"Tesla tariff updated ({data.get('reason')}, {windows} export {plural})"


def _tariff_write_failed(data: dict[str, Any]) -> str:
    return (
        f"Tesla tariff update failed ({data.get('reason')}), "
        f"retrying in {data.get('retry_minutes')} minutes: {data.get('error')}"
    )


def _alert(data: dict[str, Any]) -> str:
    return f"gateway alert {data.get('alert')} {data.get('state')}"


def _max_backup(data: dict[str, Any]) -> str:
    if data.get("action") == "cancel":
        return "max backup cancelled"
    minutes = round(int(data.get("duration_seconds") or 0) / 60)
    return f"max backup scheduled for {minutes} minutes"


MESSAGES: dict[str, Callable[[dict[str, Any]], str]] = {
    EVENT_EXPORT_WINDOW_SET: _window_set,
    EVENT_EXPORT_WINDOWS_CLEARED: lambda data: "export windows cleared",
    EVENT_TARIFF_WRITTEN: _tariff_written,
    EVENT_TARIFF_WRITE_FAILED: _tariff_write_failed,
    EVENT_ALERT: _alert,
    EVENT_MAX_BACKUP: _max_backup,
}


@callback
def async_describe_events(
    hass: HomeAssistant,
    async_describe_event: Callable[[str, str, Callable[[Event], dict[str, str]]], None],
) -> None:
    for event_type, message in MESSAGES.items():

        @callback
        def _describe(event: Event, message=message) -> dict[str, str]:
            return {LOGBOOK_ENTRY_NAME: NAME, LOGBOOK_ENTRY_MESSAGE: message(event.data)}

        async_describe_event(DOMAIN, event_type, _describe)
