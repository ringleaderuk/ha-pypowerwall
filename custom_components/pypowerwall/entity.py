"""Base entity for pypowerwall."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import PowerwallDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)


def write_failed(result: Any) -> bool:
    """Whether a pypowerwall setter's result means the write didn't happen.

    pypowerwall logs and returns None or False rather than raising, and v1r's
    operation write returns {"error": ...}.
    """
    if result is None or result is False:
        return True
    return isinstance(result, dict) and any(key in result for key in ("error", "ERROR"))


class PowerwallEntity(CoordinatorEntity[PowerwallDataUpdateCoordinator]):
    """Base entity tying sensors to the Powerwall gateway device."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: PowerwallDataUpdateCoordinator) -> None:
        super().__init__(coordinator)
        # The DIN identifies the physical gateway and can't change for the lifetime
        # of a config entry, so it's fixed at init time -- unlike device_info below,
        # which is derived live so it reflects the latest poll.
        self._din = coordinator.config_entry.unique_id or coordinator.data.din

    async def async_write(self, change: str, setter: Callable[..., Any], *args: Any) -> None:
        """Run a pypowerwall setter, failing the action if the Powerwall didn't take it.

        change describes it for the log, e.g. "grid charging on". The refresh runs
        either way, so the entity shows what the Powerwall actually has.
        """
        result = await self.hass.async_add_executor_job(setter, *args)
        await self.coordinator.async_request_refresh()
        if write_failed(result):
            _LOGGER.warning("The Powerwall did not accept %s: %r", change, result)
            raise HomeAssistantError(f"The Powerwall did not accept {change}: {result!r}")
        _LOGGER.info("Powerwall set: %s", change)

    @property
    def din(self) -> str:
        """The Powerwall gateway's DIN, fixed for the lifetime of this entity."""
        return self._din

    @property
    def device_info(self) -> DeviceInfo:
        """Device info, derived live from the coordinator's latest data.

        Computed on each access (rather than cached once in __init__) so that a
        firmware update or site rename is reflected on the HA device page without
        requiring a reload of the config entry.
        """
        return DeviceInfo(
            identifiers={(DOMAIN, self._din)},
            manufacturer=MANUFACTURER,
            name=self.coordinator.data.site_name or "Powerwall",
            model="Powerwall Gateway",
            sw_version=self.coordinator.data.version,
            serial_number=self._din,
        )
