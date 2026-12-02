"""Keep the site's Tesla tariff in step with Octopus rates and export windows.

Enabled by choosing the Octopus Energy integration's import and export
day-rate event entities in the integration options. From then on Home
Assistant owns the tariff Tesla holds: it is rebuilt from those rates plus any
export windows (tariff_builder.py) and written when the rates change, when a
window is added or cleared, and once a day, which also drops windows whose
date has passed.

Tariff writes go through Tesla's cloud. Cloud and FleetAPI entries use their
own client; a v1r entry, whose own connection is LAN only, uses the Fleet API
config file in /config/pypowerwall (or, failing that, a Cloud sign-in file
there). Fleet API tokens refresh normally; the Cloud sign-in only refreshes
while it keeps being used (pypowerwall's cloud/AUTH.md, RCA-8).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
from datetime import datetime, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    AUTH_CACHE_FILENAMES,
    CLOUD_LOGIN_AUTH_DIR,
    CONF_AUTHPATH,
    CONF_CONN_TYPE,
    CONF_TARIFF_EXPORT_RATES,
    CONF_TARIFF_IMPORT_RATES,
    CONN_TYPE_CLOUD,
    CONN_TYPE_FLEETAPI,
    CONN_TYPE_TEDAPI_V1R,
    DOMAIN,
    TARIFF_CONTROL_CONN_TYPES,
)
from .coordinator import async_connect_powerwall
from .events import (
    EVENT_EXPORT_WINDOW_SET,
    EVENT_EXPORT_WINDOWS_CLEARED,
    EVENT_TARIFF_WRITE_FAILED,
    EVENT_TARIFF_WRITTEN,
    async_fire,
)
from .tariff_builder import (
    ExportWindow,
    TariffBuildError,
    bands_from_rates,
    build_tariff,
    windows_by_date,
)

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
FIRST_SYNC_SECONDS = 60
RATES_CHANGED_DELAY_SECONDS = 30
RETRY_SECONDS = 15 * 60
MAX_WINDOW_LENGTH = timedelta(hours=24)
MAX_WINDOW_AHEAD = timedelta(days=7)
OPTIMIZATION_STRATEGY = "economics"
ISSUE_TARIFF_SIGN_IN = "tariff_sign_in_failed"

REASON_STARTUP = "startup"
REASON_RATES_CHANGED = "rates changed"
REASON_DAILY = "daily refresh"
REASON_RETRY = "retry"
REASON_WINDOW_SET = "export window set"
REASON_WINDOWS_CLEARED = "export windows cleared"
REASON_ACTION = "update_tariff action"


def tariff_manager_enabled(entry: ConfigEntry) -> bool:
    return (
        entry.data[CONF_CONN_TYPE] in TARIFF_CONTROL_CONN_TYPES
        and bool(entry.options.get(CONF_TARIFF_IMPORT_RATES))
        and bool(entry.options.get(CONF_TARIFF_EXPORT_RATES))
    )


def _aware(value: datetime) -> datetime:
    """Times without a zone are Home Assistant local time, as the UI's date pickers send."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt_util.get_default_time_zone())
    return dt_util.as_utc(value)


def _zone(name: str | None) -> tzinfo:
    if name:
        try:
            return ZoneInfo(name)
        except (ValueError, KeyError):
            _LOGGER.debug("Unknown site time zone %r, using Home Assistant's", name)
    return dt_util.get_default_time_zone()


def _site_info(pw: Any) -> dict[str, Any]:
    client = getattr(pw, "client", None)
    info: Any = None
    if hasattr(client, "get_site_config"):
        response = client.get_site_config(force=True)
        info = response.get("response") if isinstance(response, dict) else None
    elif hasattr(client, "fleet"):
        info = client.fleet.get_site_info(force=True)
    return info if isinstance(info, dict) else {}


def _write(pw: Any, tariff: dict[str, Any]) -> None:
    result = pw.set_tariff(
        {"optimization_strategy": OPTIMIZATION_STRATEGY, "tariff_content_v2": tariff}
    )
    if not result or (isinstance(result, dict) and result.get("ERROR")):
        raise HomeAssistantError(f"Tesla did not accept the tariff: {result!r}")


def _digest(tariff: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(tariff, sort_keys=True).encode()).hexdigest()


class TariffManager:
    """Owns the Tesla tariff for one config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.tariff_manager.{entry.entry_id}"
        )
        self._windows: list[ExportWindow] = []
        self._written: str | None = None
        self._timezone: str | None = None
        self._lock = asyncio.Lock()
        self._unsubs: list[CALLBACK_TYPE] = []
        self._pending: CALLBACK_TYPE | None = None
        self._failures = 0

    @property
    def windows(self) -> list[ExportWindow]:
        return list(self._windows)

    @property
    def _issue_id(self) -> str:
        return f"{ISSUE_TARIFF_SIGN_IN}_{self.entry.entry_id}"

    async def async_start(self) -> None:
        stored = await self._store.async_load() or {}
        self._windows = [
            ExportWindow(
                start=datetime.fromisoformat(window["start"]),
                end=datetime.fromisoformat(window["end"]),
                price=float(window["price"]),
            )
            for window in stored.get("windows", [])
        ]
        self._written = stored.get("written")
        self._timezone = stored.get("timezone")
        self._unsubs = [
            async_track_time_change(self.hass, self._async_daily, hour=0, minute=5, second=0),
            async_track_state_change_event(
                self.hass,
                [
                    self.entry.options[CONF_TARIFF_IMPORT_RATES],
                    self.entry.options[CONF_TARIFF_EXPORT_RATES],
                ],
                self._async_rates_changed,
            ),
        ]
        self._schedule(FIRST_SYNC_SECONDS, force=False, reason=REASON_STARTUP)

    @callback
    def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs = []
        if self._pending is not None:
            self._pending()
            self._pending = None

    @callback
    def _schedule(self, delay: float, force: bool, reason: str) -> None:
        if self._pending is not None:
            self._pending()

        async def _run(_now: datetime) -> None:
            self._pending = None
            # async_sync has logged the failure and scheduled the retry.
            with contextlib.suppress(HomeAssistantError):
                await self.async_sync(force=force, reason=reason)

        self._pending = async_call_later(self.hass, delay, _run)

    async def _async_daily(self, _now: datetime) -> None:
        self._schedule(0, force=True, reason=REASON_DAILY)

    @callback
    def _async_rates_changed(self, _event: Event) -> None:
        self._schedule(RATES_CHANGED_DELAY_SECONDS, force=False, reason=REASON_RATES_CHANGED)

    def _rates(self, option: str) -> list[dict[str, Any]]:
        entity_id = self.entry.options[option]
        state = self.hass.states.get(entity_id)
        rates = state.attributes.get("rates") if state is not None else None
        if not rates:
            raise HomeAssistantError(f"{entity_id} has no rates yet")
        return list(rates)

    def _build(self, zone: tzinfo) -> dict[str, Any]:
        try:
            return build_tariff(
                bands_from_rates(self._rates(CONF_TARIFF_IMPORT_RATES), zone),
                bands_from_rates(self._rates(CONF_TARIFF_EXPORT_RATES), zone),
                windows_by_date(self._windows, zone),
            )
        except TariffBuildError as err:
            raise HomeAssistantError(f"Could not build the tariff: {err}") from err

    async def _async_save(self) -> None:
        await self._store.async_save(
            {
                "windows": [
                    {"start": w.start.isoformat(), "end": w.end.isoformat(), "price": w.price}
                    for w in self._windows
                ],
                "written": self._written,
                "timezone": self._timezone,
            }
        )

    async def _async_client(self) -> Any:
        conn_type = self.entry.data[CONF_CONN_TYPE]
        if conn_type != CONN_TYPE_TEDAPI_V1R:
            return self.entry.runtime_data.pw
        authpath = self.entry.data.get(CONF_AUTHPATH) or self.hass.config.path(
            CLOUD_LOGIN_AUTH_DIR
        )
        mode: str | None = None
        for candidate in (CONN_TYPE_FLEETAPI, CONN_TYPE_CLOUD):
            if await self.hass.async_add_executor_job(
                os.path.isfile, os.path.join(authpath, AUTH_CACHE_FILENAMES[candidate])
            ):
                mode = candidate
                _LOGGER.debug(
                    "Tariff writes use the %s sign-in in %s",
                    "Fleet API" if mode == CONN_TYPE_FLEETAPI else "Cloud",
                    authpath,
                )
                break
        if mode is None:
            raise HomeAssistantError(
                "Tariff writes go through Tesla's cloud, but there is no "
                f"{AUTH_CACHE_FILENAMES[CONN_TYPE_FLEETAPI]} (Fleet API) or "
                f"{AUTH_CACHE_FILENAMES[CONN_TYPE_CLOUD]} (Cloud) in {authpath}"
            )
        try:
            pw = await async_connect_powerwall(self.hass, mode, {CONF_AUTHPATH: authpath})
        except ConfigEntryNotReady as err:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_TARIFF_SIGN_IN,
                translation_placeholders={"title": self.entry.title, "path": authpath},
            )
            raise HomeAssistantError(f"Could not connect to Tesla's cloud: {err}") from err
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)
        return pw

    async def async_sync(self, force: bool = False, reason: str = REASON_ACTION) -> None:
        """Write the tariff if it differs from the last one written, or always when forced.

        A failure is logged, fired as an event and retried after RETRY_SECONDS,
        then raised to the caller.
        """
        try:
            written = await self._async_sync(force)
        except HomeAssistantError as err:
            self._failures += 1
            _LOGGER.warning(
                "Could not update the Tesla tariff (%s), retrying in %d minutes: %s",
                reason,
                RETRY_SECONDS // 60,
                err,
            )
            async_fire(
                self.hass,
                self.entry,
                EVENT_TARIFF_WRITE_FAILED,
                {
                    "reason": reason,
                    "error": str(err),
                    "retry_minutes": RETRY_SECONDS // 60,
                    "failures": self._failures,
                },
            )
            self._schedule(RETRY_SECONDS, force=force, reason=REASON_RETRY)
            raise
        if self._failures:
            _LOGGER.info(
                "The Tesla tariff is up to date again after %d failed attempts", self._failures
            )
            self._failures = 0
        if not written:
            _LOGGER.debug("Tesla tariff unchanged (%s), not rewritten", reason)
            return
        _LOGGER.info(
            "Wrote the Tesla tariff (%s, %d export windows)", reason, len(self._windows)
        )
        async_fire(
            self.hass,
            self.entry,
            EVENT_TARIFF_WRITTEN,
            {"reason": reason, "windows": len(self._windows)},
        )

    async def _async_sync(self, force: bool) -> bool:
        """True if a tariff was written, False if Tesla already had it."""
        async with self._lock:
            now = dt_util.utcnow()
            pruned = [w for w in self._windows if w.end > now]
            if len(pruned) != len(self._windows):
                _LOGGER.debug(
                    "Dropped %d ended export windows", len(self._windows) - len(pruned)
                )
            changed = len(pruned) != len(self._windows)
            self._windows = pruned

            # Rates are split into bands by the site's local day, so until the site's
            # time zone is known (first run) nothing can be built before asking Tesla.
            if self._timezone is not None and not force:
                tariff = self._build(_zone(self._timezone))
                if _digest(tariff) == self._written:
                    if changed:
                        await self._async_save()
                    return False

            pw = await self._async_client()
            try:
                info = await self.hass.async_add_executor_job(_site_info, pw)
            except Exception as err:  # noqa: BLE001 - pypowerwall raises assorted network errors
                raise HomeAssistantError(f"Could not read the site from Tesla: {err}") from err
            din = self.entry.unique_id
            if info.get("id") and din and info["id"] != din:
                raise HomeAssistantError(
                    f"The Tesla account's site is gateway {info['id']}, not this entry's {din}"
                )
            site_zone = info.get("installation_time_zone")
            if site_zone and site_zone != self._timezone:
                _LOGGER.info("The Powerwall site's time zone is %s", site_zone)
                self._timezone = site_zone
            tariff = self._build(_zone(self._timezone))
            if not force and _digest(tariff) == self._written:
                await self._async_save()
                return False

            try:
                await self.hass.async_add_executor_job(_write, pw, tariff)
            except HomeAssistantError:
                raise
            except Exception as err:  # noqa: BLE001 - pypowerwall raises assorted network errors
                raise HomeAssistantError(f"Could not write the tariff to Tesla: {err}") from err
            # Only written once Tesla has accepted it, so a failed write is retried
            # rather than mistaken for the tariff already being in place.
            self._written = _digest(tariff)
            await self._async_save()
            return True

    async def async_add_window(self, start: datetime | None, end: datetime, price: float) -> None:
        now = dt_util.utcnow()
        start = _aware(start) if start else now
        end = _aware(end)
        if end <= start or end <= now:
            raise HomeAssistantError("The export window must end after it starts and in the future")
        if end - start > MAX_WINDOW_LENGTH:
            raise HomeAssistantError("The export window can be at most 24 hours long")
        if end - now > MAX_WINDOW_AHEAD:
            raise HomeAssistantError("The export window must end within the next 7 days")
        self._windows = [w for w in self._windows if w.end > now]
        if any(w.start < end and start < w.end for w in self._windows):
            raise HomeAssistantError("The export window overlaps one already set")
        self._windows.append(ExportWindow(start, end, price))
        self._windows.sort(key=lambda w: w.start)
        await self._async_save()
        _LOGGER.info(
            "Export window set for %s to %s at %s/kWh",
            dt_util.as_local(start).isoformat(timespec="minutes"),
            dt_util.as_local(end).isoformat(timespec="minutes"),
            price,
        )
        async_fire(
            self.hass,
            self.entry,
            EVENT_EXPORT_WINDOW_SET,
            {"start": start.isoformat(), "end": end.isoformat(), "price": price},
        )
        await self.async_sync(force=True, reason=REASON_WINDOW_SET)

    async def async_clear_windows(self) -> None:
        count = len(self._windows)
        self._windows = []
        await self._async_save()
        _LOGGER.info("Cleared %d export windows", count)
        async_fire(self.hass, self.entry, EVENT_EXPORT_WINDOWS_CLEARED, {"count": count})
        await self.async_sync(force=True, reason=REASON_WINDOWS_CLEARED)
