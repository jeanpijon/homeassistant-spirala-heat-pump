from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from pymodbus.exceptions import ModbusException

from .const import DOMAIN

# Not polled: registers 3 (outdoor temperature, if a sensor is wired), 51 (the panel's hot-water setpoint),
# 98 and 148 (the heat pump's own limits on the hot-water outlet temperature).
EXTRA_REGISTERS = (3, 51, 98, 148)


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    extra: dict[str, int | str] = {}
    for address in EXTRA_REGISTERS:
        try:
            rr = await coordinator.client.read_holding_registers(address, count=1, device_id=coordinator.unit_id)
            extra[str(address)] = "error" if rr.isError() else rr.registers[0]
        except (ModbusException, OSError, TimeoutError) as exc:
            extra[str(address)] = f"unreadable: {exc}"
    return {
        "host": coordinator.host,
        "port": coordinator.port,
        "unit_id": coordinator.unit_id,
        "last_data": coordinator.data,
        "extra_registers": extra,
        "dhw_controller": coordinator.dhw.diagnostics() if coordinator.dhw is not None else None,
    }
