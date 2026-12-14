"""Base class of the entities that show or drive the hot-water controller."""
from __future__ import annotations

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DEVICE_NAME, DOMAIN, MANUFACTURER
from .controller import DhwController
from .coordinator import SpiralaCoordinator


class DhwEntity(CoordinatorEntity[SpiralaCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: SpiralaCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self.controller: DhwController = coordinator.dhw
        self._attr_unique_id = f"{coordinator.host}-{coordinator.port}-{coordinator.unit_id}-dhw-{key}"
        self._attr_translation_key = f"dhw_{key}"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.controller.add_listener(self._controller_changed))

    @callback
    def _controller_changed(self) -> None:
        self.async_write_ha_state()

    @property
    def device_info(self) -> DeviceInfo:
        serial = self.coordinator.data.get("serial_number") or "unknown"
        model = self.coordinator.data.get("model") or "unknown"
        return DeviceInfo(
            identifiers={(DOMAIN, serial)},
            manufacturer=MANUFACTURER,
            model=model,
            name=DEVICE_NAME,
            suggested_area="Technická místnost",
            serial_number=serial,
        )
