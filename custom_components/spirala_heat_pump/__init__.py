from __future__ import annotations

import logging
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN, PLATFORMS
from .controller import DhwController
from .coordinator import SpiralaCoordinator

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    return True

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coordinator = SpiralaCoordinator(hass, entry)
    try:
        await coordinator.async_config_entry_first_refresh()
        hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
        if {**entry.data, **entry.options}.get("dhw_managed"):
            if coordinator.data.get("enable_dhw"):
                # Entities are created from coordinator.dhw, so the controller comes first.
                coordinator.dhw = DhwController(hass, entry, coordinator)
                await coordinator.dhw.async_start()
            else:
                _LOGGER.warning("The hot-water controller is on, but the heat pump reports no hot-water circuit")
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        # A retried setup builds a new client each time; leaving this one open would pile up
        # connections on the RS485 gateway, which only accepts a few.
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        if coordinator.dhw is not None:
            await coordinator.dhw.async_stop()
        await coordinator.async_close()
        raise
    # An option such as the schedule helper or the hygiene day takes effect through a reload.
    entry.async_on_unload(entry.add_update_listener(_async_options_changed))
    return True

async def _async_options_changed(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)

async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator: SpiralaCoordinator = hass.data[DOMAIN].pop(entry.entry_id)
        if coordinator.dhw is not None:
            await coordinator.dhw.async_stop()
        await coordinator.async_close()
    return unload_ok
