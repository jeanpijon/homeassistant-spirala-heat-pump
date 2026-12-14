from __future__ import annotations

from homeassistant.components.button import ButtonEntity

from .const import DOMAIN
from .coordinator import SpiralaCoordinator
from .dhw_entity import DhwEntity


class DhwTopUpButton(DhwEntity, ButtonEntity):
    """One charge of the tank to the normal setpoint, now."""

    _attr_icon = "mdi:water-boiler-auto"

    def __init__(self, coordinator: SpiralaCoordinator) -> None:
        super().__init__(coordinator, "top_up")

    async def async_press(self) -> None:
        await self.controller.async_top_up()


class DhwHygieneButton(DhwEntity, ButtonEntity):
    """One charge to the hygiene temperature, held for the hold time."""

    _attr_icon = "mdi:bacteria-outline"

    def __init__(self, coordinator: SpiralaCoordinator) -> None:
        super().__init__(coordinator, "start_hygiene")

    async def async_press(self) -> None:
        await self.controller.async_start_hygiene()


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator: SpiralaCoordinator = hass.data[DOMAIN][entry.entry_id]
    if coordinator.dhw is not None:
        async_add_entities([DhwTopUpButton(coordinator), DhwHygieneButton(coordinator)])
