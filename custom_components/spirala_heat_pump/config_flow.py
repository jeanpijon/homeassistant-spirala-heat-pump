from __future__ import annotations

import socket
from typing import Any
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResult
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TimeSelector,
)

from .const import DOMAIN, DEFAULT_PORT, DEFAULT_UNIT_ID, DEFAULT_SCAN_SECS
from .dhw_policy import WEEKDAYS

STEP_USER_DATA_SCHEMA = vol.Schema({
    vol.Required("host"): str,
    vol.Optional("port", default=DEFAULT_PORT): int,
    vol.Optional("unit_id", default=DEFAULT_UNIT_ID): int,
    vol.Optional("scan_interval", default=DEFAULT_SCAN_SECS): int,
    vol.Optional("enable_cooling", default=True): bool,
    # vol.Optional("enable_dhw", default=True): bool,
    # vol.Optional("has_circuit_2", default=False): bool,
    vol.Optional("external_temp_sensor_installed", default=False): bool,
})

class SpiralaConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input["host"]
            try:
                socket.gethostbyname(host)
            except socket.gaierror:
                errors["host"] = "cannot_connect"
            if not errors:
                await self.async_set_unique_id(f"{host}:{user_input['port']}:{user_input['unit_id']}")
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=f"Spirála @ {host}", data=user_input)
        return self.async_show_form(step_id="user", data_schema=STEP_USER_DATA_SCHEMA, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry):
        return SpiralaOptionsFlow()

AWAY_STATES = ["armed_away", "armed_night", "armed_home", "armed_vacation", "armed_custom_bypass"]
# Options that hold an entity: clearing the field in the form removes the option.
DHW_ENTITY_OPTIONS = ("dhw_schedule", "dhw_away_entity", "dhw_pv_export_entity", "dhw_pv_battery_entity")


def _box(low: float, high: float, step: float, unit: str) -> NumberSelector:
    return NumberSelector(NumberSelectorConfig(
        min=low, max=high, step=step, unit_of_measurement=unit, mode=NumberSelectorMode.BOX))


def _dhw_schema(d: dict[str, Any]) -> vol.Schema:
    def entity(key: str, **config: Any) -> tuple[vol.Marker, EntitySelector]:
        return vol.Optional(key, description={"suggested_value": d.get(key)}), EntitySelector(EntitySelectorConfig(**config))

    fields = [
        entity("dhw_schedule", domain="schedule"),
        (vol.Optional("dhw_hygiene_temp", default=d.get("dhw_hygiene_temp", 60.0)), _box(55, 60, 0.5, "°C")),
        (vol.Optional("dhw_hygiene_hold", default=d.get("dhw_hygiene_hold", 30)), _box(10, 120, 5, "min")),
        (vol.Optional("dhw_hygiene_timeout", default=d.get("dhw_hygiene_timeout", 180)), _box(40, 240, 10, "min")),
        (vol.Optional("dhw_hygiene_interval", default=d.get("dhw_hygiene_interval", 7)), _box(6, 14, 1, "d")),
        (vol.Optional("dhw_hygiene_weekday", default=d.get("dhw_hygiene_weekday", "sat")),
         SelectSelector(SelectSelectorConfig(options=list(WEEKDAYS), translation_key="dhw_weekday",
                                             mode=SelectSelectorMode.DROPDOWN))),
        (vol.Optional("dhw_hygiene_time", default=d.get("dhw_hygiene_time", "11:00:00")), TimeSelector()),
        (vol.Optional("dhw_hygiene_retry", default=d.get("dhw_hygiene_retry", True)), BooleanSelector()),
        entity("dhw_away_entity", domain="alarm_control_panel"),
        (vol.Optional("dhw_away_states", default=d.get("dhw_away_states", ["armed_away"])),
         SelectSelector(SelectSelectorConfig(options=AWAY_STATES, multiple=True, translation_key="dhw_away_states",
                                             mode=SelectSelectorMode.DROPDOWN))),
        (vol.Optional("dhw_away_delay", default=d.get("dhw_away_delay", 24)), _box(1, 168, 1, "h")),
        entity("dhw_pv_export_entity", domain="sensor", device_class="power"),
        (vol.Optional("dhw_pv_threshold", default=d.get("dhw_pv_threshold", 4500)), _box(500, 20000, 100, "W")),
        (vol.Optional("dhw_pv_duration", default=d.get("dhw_pv_duration", 10)), _box(1, 120, 1, "min")),
        entity("dhw_pv_battery_entity", domain="sensor", device_class="battery"),
        (vol.Optional("dhw_pv_battery_min", default=d.get("dhw_pv_battery_min", 95)), _box(50, 100, 1, "%")),
    ]
    return vol.Schema({key: selector for key, selector in fields})


class SpiralaOptionsFlow(config_entries.OptionsFlow):
    def __init__(self) -> None:
        self._options: dict[str, Any] = {}

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        data = {**self.config_entry.data, **(self.config_entry.options or {})}
        schema = vol.Schema({
            vol.Optional("scan_interval", default=data.get("scan_interval", DEFAULT_SCAN_SECS)): int,
            vol.Optional("enable_cooling", default=data.get("enable_cooling", True)): bool,
            # vol.Optional("enable_dhw", default=data.get("enable_dhw", True)): bool,
            # vol.Optional("has_circuit_2", default=data.get("has_circuit_2", False)): bool,
            vol.Optional("external_temp_sensor_installed", default=data.get("external_temp_sensor_installed", False)): bool,
            vol.Optional("dhw_managed", default=data.get("dhw_managed", False)): bool,
        })
        if user_input is not None:
            # Keep the hot-water options while the controller is switched off, so switching it on again finds them.
            self._options = {**(self.config_entry.options or {}), **user_input}
            if user_input.get("dhw_managed"):
                return await self.async_step_dhw()
            return self.async_create_entry(title="Options", data=self._options)
        return self.async_show_form(step_id="init", data_schema=schema)

    async def async_step_dhw(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            options = {**self._options, **user_input}
            for key in DHW_ENTITY_OPTIONS:
                if key not in user_input:
                    options.pop(key, None)
            return self.async_create_entry(title="Options", data=options)
        return self.async_show_form(step_id="dhw", data_schema=_dhw_schema(self._options))
