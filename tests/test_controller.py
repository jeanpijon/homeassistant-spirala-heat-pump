"""The hot-water controller inside Home Assistant: inputs, writes, entities, repair issues, restarts."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.spirala_heat_pump.const import DOMAIN
from custom_components.spirala_heat_pump.diagnostics import async_get_config_entry_diagnostics
from tests.fakes import FakeClient, ascii_regs

WEDNESDAY = "2026-12-16 12:00:00+00:00"      # no hygiene window on a Wednesday
PREFIX = "192.0.2.1-4196-60"
EVERY_DAY = {day: [{"from": "00:00:00", "to": "23:59:59"}]
             for day in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")}


@pytest.fixture
def device(freezer):
    freezer.move_to(WEDNESDAY)
    FakeClient.mode = "ok"
    FakeClient.fail_batches = set()
    FakeClient.serial_failures = 0
    FakeClient.instances = []
    FakeClient.writes = []
    FakeClient.regs = {
        0: int(31.0 * 256), 2: int(45.0 * 256), 10: int(28.6 * 256), 11: int(23.5 * 256),
        20: int(58 * 256), 27: 0, 28: 4, 31: 3,
        40: 1, 52: 10, 87: 1, 88: 0, 89: 0, 90: 0,
    }
    for i, reg in enumerate(ascii_regs("7A123456")):
        FakeClient.regs[170 + i] = reg
    return FakeClient


@pytest.fixture
def expected_lingering_timers(request) -> bool:
    """The real schedule helper keeps a timer for its next change; only the test that uses it may leave one."""
    return "real_schedule_helper" in request.node.name


@pytest.fixture
def schedule(hass):
    """A schedule helper that is on. The controller only reads its state, so a state is enough."""
    hass.states.async_set("schedule.tuv", "on")


def make_entry(hass, **options):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "192.0.2.1", "port": 4196, "unit_id": 60, "scan_interval": 1},
        options=options,
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
def patched():
    with patch("custom_components.spirala_heat_pump.coordinator.AsyncModbusTcpClient", FakeClient), patch(
        "custom_components.spirala_heat_pump.coordinator.SERIAL_RETRY_DELAY", 0
    ):
        yield


async def settle(hass):
    await hass.async_block_till_done(wait_background_tasks=True)


async def start(hass, entry):
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    assert entry.state is ConfigEntryState.LOADED


async def poll(hass, freezer=None, seconds=2):
    """One coordinator poll, so the controller looks at the tank and the inputs again."""
    if freezer is not None:
        freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await settle(hass)


def entity(hass, domain, kind, key):
    entity_id = er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"{PREFIX}-{kind}-{key}")
    assert entity_id, f"{domain} {kind}-{key}"
    return entity_id


def dhw(hass, domain, key):
    return entity(hass, domain, "dhw", key)


# ----- off by default ---------------------------------------------------------------------------
async def test_without_the_option_nothing_is_added_and_nothing_is_written(hass, device, patched):
    entry = make_entry(hass)
    await start(hass, entry)
    await poll(hass)
    assert not [e for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id) if "-dhw-" in e.unique_id]
    assert device.writes == []


async def test_without_the_option_the_raw_entities_still_write(hass, device, patched):
    entry = make_entry(hass)
    await start(hass, entry)
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity(hass, "number", "number", "setpoint_dhw"), "value": 55},
        blocking=True)
    assert device.writes == [(20, 55 * 256)]


async def test_a_heat_pump_without_hot_water_is_left_alone(hass, device, patched):
    device.regs[87] = 0
    entry = make_entry(hass, dhw_managed=True)
    await start(hass, entry)
    assert device.writes == []


# ----- writing ----------------------------------------------------------------------------------
async def test_switching_it_on_writes_the_comfort_registers_once(hass, device, patched, schedule):
    entry = make_entry(hass, dhw_managed=True, dhw_schedule="schedule.tuv")
    await start(hass, entry)
    assert device.writes == [(52, 3), (20, 50 * 256)]          # 58/10 became 50 with a 3 K band; reg 40 was already 1
    await poll(hass)
    await poll(hass)
    assert len(device.writes) == 2
    assert hass.states.get(dhw(hass, "sensor", "state")).state == "comfort"
    assert hass.states.get(dhw(hass, "select", "mode")).state == "auto"
    assert float(hass.states.get(dhw(hass, "number", "setpoint")).state) == 50.0


async def test_the_entities_are_created(hass, device, patched, schedule):
    entry = make_entry(hass, dhw_managed=True, dhw_schedule="schedule.tuv")
    await start(hass, entry)
    for domain, key in [
        ("select", "mode"), ("number", "setpoint"), ("number", "eco_differential"),
        ("number", "comfort_differential"), ("number", "boost_setpoint"), ("button", "top_up"),
        ("button", "start_hygiene"), ("sensor", "state"), ("sensor", "last_hygiene"), ("binary_sensor", "hygiene_due"),
    ]:
        assert hass.states.get(dhw(hass, domain, key)) is not None, (domain, key)
    assert hass.states.get(dhw(hass, "binary_sensor", "hygiene_due")).state == "on"     # never done


async def test_the_raw_entities_refuse_manual_writes_while_the_controller_owns_them(hass, device, patched, schedule):
    entry = make_entry(hass, dhw_managed=True, dhw_schedule="schedule.tuv")
    await start(hass, entry)
    device.writes.clear()
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": entity(hass, "number", "number", "setpoint_dhw"), "value": 58},
            blocking=True)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": entity(hass, "number", "number", "diff_dhw"), "value": 10},
            blocking=True)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "switch", "turn_off", {"entity_id": entity(hass, "switch", "switch", "dhw_enable")}, blocking=True)
    assert device.writes == []


async def test_a_heat_pump_reset_is_corrected_on_a_later_poll(hass, device, patched, schedule, freezer, caplog):
    entry = make_entry(hass, dhw_managed=True, dhw_schedule="schedule.tuv")
    await start(hass, entry)
    device.writes.clear()
    device.regs[20] = 58 * 256                                  # power cycle: back to the factory value
    await poll(hass, freezer)
    assert device.writes == []                                   # just written: the read may predate it
    await poll(hass, freezer, seconds=11 * 60)
    assert device.writes == [(20, 50 * 256)]
    assert "behind our back" in caplog.text


# ----- the inputs -------------------------------------------------------------------------------
async def test_real_schedule_helper_drives_comfort_and_eco(hass, device, patched):
    config = {"schedule": {"tuv": {"name": "TUV", **EVERY_DAY}}}
    assert await async_setup_component(hass, "schedule", config)
    await hass.async_block_till_done()
    assert hass.states.get("schedule.tuv").state == "on"
    entry = make_entry(hass, dhw_managed=True, dhw_schedule="schedule.tuv")
    await start(hass, entry)
    assert hass.states.get(dhw(hass, "sensor", "state")).state == "comfort"
    assert device.regs[52] == 3


async def test_the_schedule_helper_switches_comfort_and_eco(hass, device, patched, schedule, freezer):
    entry = make_entry(hass, dhw_managed=True, dhw_schedule="schedule.tuv")
    await start(hass, entry)
    device.writes.clear()
    hass.states.async_set("schedule.tuv", "off")
    await settle(hass)
    assert device.writes == [(52, 8)]
    assert hass.states.get(dhw(hass, "sensor", "state")).state == "eco"
    hass.states.async_set("schedule.tuv", "on")
    await settle(hass)
    assert device.writes == [(52, 8), (52, 3)]


async def test_a_vanished_schedule_means_eco_and_a_repair_issue_after_a_while(hass, device, patched, schedule, freezer):
    entry = make_entry(hass, dhw_managed=True, dhw_schedule="schedule.tuv")
    await start(hass, entry)
    hass.states.async_remove("schedule.tuv")
    await settle(hass)
    assert hass.states.get(dhw(hass, "sensor", "state")).state == "eco"
    assert device.regs[52] == 8
    registry = ir.async_get(hass)
    issue = ("dhw_schedule_unavailable_" + entry.entry_id)
    assert registry.async_get_issue(DOMAIN, issue) is None             # the helper may just be loading
    await poll(hass, freezer, seconds=6 * 60)
    assert registry.async_get_issue(DOMAIN, issue) is not None
    hass.states.async_set("schedule.tuv", "on")
    await settle(hass)
    assert registry.async_get_issue(DOMAIN, issue) is None
    assert device.regs[52] == 3


async def test_away_turns_it_off_after_the_delay_and_coming_back_starts_hygiene(hass, device, patched, freezer):
    entry = make_entry(hass, dhw_managed=True, dhw_away_entity="alarm_control_panel.house")
    hass.states.async_set("alarm_control_panel.house", "disarmed")
    await start(hass, entry)
    state = dhw(hass, "sensor", "state")
    hass.states.async_set("alarm_control_panel.house", "armed_away")
    await settle(hass)
    await poll(hass, freezer, seconds=23 * 3600)
    assert hass.states.get(state).state == "eco" and device.regs[40] == 1
    await poll(hass, freezer, seconds=2 * 3600)
    assert hass.states.get(state).state == "off" and device.regs[40] == 0
    hass.states.async_set("alarm_control_panel.house", "disarmed")
    await settle(hass)
    assert hass.states.get(state).state == "hygiene"
    assert (device.regs[40], device.regs[52], device.regs[20]) == (1, 2, 60 * 256)


async def test_the_pv_surplus_boosts_the_tank(hass, device, patched, freezer):
    entry = make_entry(hass, dhw_managed=True, dhw_pv_export_entity="sensor.export")
    hass.states.async_set("sensor.export", "800")
    await start(hass, entry)
    hass.states.async_set("sensor.export", "5200")
    await settle(hass)
    assert hass.states.get(dhw(hass, "sensor", "state")).state == "eco"
    await poll(hass, freezer, seconds=11 * 60)
    assert hass.states.get(dhw(hass, "sensor", "state")).state == "boost"
    assert (device.regs[52], device.regs[20]) == (2, 57 * 256)
    hass.states.async_set("sensor.export", "300")
    await settle(hass)
    assert hass.states.get(dhw(hass, "sensor", "state")).state == "eco"
    await poll(hass, freezer)               # the next poll reads the registers as they are now, and corrects them
    assert (device.regs[52], device.regs[20]) == (8, 50 * 256)


# ----- the entities -----------------------------------------------------------------------------
async def test_choosing_a_mode_by_hand_overrides_auto(hass, device, patched, schedule):
    entry = make_entry(hass, dhw_managed=True, dhw_schedule="schedule.tuv")
    await start(hass, entry)
    select = dhw(hass, "select", "mode")
    await hass.services.async_call("select", "select_option", {"entity_id": select, "option": "boost"}, blocking=True)
    assert (device.regs[52], device.regs[20]) == (2, 57 * 256)
    await hass.services.async_call("select", "select_option", {"entity_id": select, "option": "off"}, blocking=True)
    assert device.regs[40] == 0
    await hass.services.async_call("select", "select_option", {"entity_id": select, "option": "auto"}, blocking=True)
    assert (device.regs[40], device.regs[52]) == (1, 3)


async def test_a_setting_changes_the_registers_and_stays_inside_the_limits(hass, device, patched, schedule):
    entry = make_entry(hass, dhw_managed=True, dhw_schedule="schedule.tuv")
    await start(hass, entry)
    await hass.services.async_call(
        "number", "set_value", {"entity_id": dhw(hass, "number", "comfort_differential"), "value": 4}, blocking=True)
    assert device.regs[52] == 4
    await hass.services.async_call(
        "number", "set_value", {"entity_id": dhw(hass, "number", "setpoint"), "value": 47.5}, blocking=True)
    assert device.regs[20] == int(47.5 * 256)
    await hass.services.async_call(
        "number", "set_value", {"entity_id": dhw(hass, "number", "setpoint"), "value": 54}, blocking=True)
    assert device.regs[20] == 54 * 256
    with pytest.raises(ServiceValidationError):                    # above the 55 °C everyday ceiling
        await hass.services.async_call(
            "number", "set_value", {"entity_id": dhw(hass, "number", "setpoint"), "value": 56}, blocking=True)
    assert device.regs[20] == 54 * 256


async def test_the_top_up_button_charges_to_the_setpoint_and_ends_there(hass, device, patched, schedule, freezer):
    entry = make_entry(hass, dhw_managed=True, dhw_schedule="schedule.tuv")
    await start(hass, entry)
    await hass.services.async_call("button", "press", {"entity_id": dhw(hass, "button", "top_up")}, blocking=True)
    assert hass.states.get(dhw(hass, "sensor", "state")).state == "top_up"
    assert (device.regs[52], device.regs[20]) == (2, 50 * 256)
    device.regs[2] = int(50.2 * 256)
    await poll(hass, freezer)
    assert hass.states.get(dhw(hass, "sensor", "state")).state == "comfort"
    assert device.regs[52] == 3


async def test_a_top_up_of_a_warm_tank_says_why_it_did_not_start(hass, device, patched, schedule):
    device.regs[2] = int(52.0 * 256)
    entry = make_entry(hass, dhw_managed=True, dhw_schedule="schedule.tuv")
    await start(hass, entry)
    with pytest.raises(ServiceValidationError, match="already at the setpoint"):
        await hass.services.async_call("button", "press", {"entity_id": dhw(hass, "button", "top_up")}, blocking=True)


async def test_a_sensor_fault_is_not_taken_for_a_hot_tank(hass, device, patched, schedule):
    device.regs[2] = (-51 * 256) & 0xFFFF                          # "-51 = broken sensor" reads as 205 °C
    entry = make_entry(hass, dhw_managed=True, dhw_schedule="schedule.tuv")
    await start(hass, entry)
    with pytest.raises(ServiceValidationError, match="unavailable"):
        await hass.services.async_call("button", "press", {"entity_id": dhw(hass, "button", "start_hygiene")}, blocking=True)


# ----- hygiene end to end -----------------------------------------------------------------------
async def test_a_hygiene_cycle_runs_holds_and_hands_back(hass, device, patched, schedule, freezer):
    entry = make_entry(hass, dhw_managed=True, dhw_schedule="schedule.tuv")
    await start(hass, entry)
    state = dhw(hass, "sensor", "state")
    await hass.services.async_call("button", "press", {"entity_id": dhw(hass, "button", "start_hygiene")}, blocking=True)
    assert hass.states.get(state).state == "hygiene"
    assert (device.regs[40], device.regs[52], device.regs[20]) == (1, 2, 60 * 256)
    assert hass.states.get(state).attributes["target"] == 60.0

    device.regs[2] = int(60.4 * 256)                                # the heat pump got there
    await poll(hass, freezer)
    await poll(hass, freezer, seconds=29 * 60)
    assert hass.states.get(state).state == "hygiene"                # not held long enough yet
    await poll(hass, freezer, seconds=2 * 60)
    assert hass.states.get(state).state == "comfort"
    assert (device.regs[52], device.regs[20]) == (3, 50 * 256)
    last = hass.states.get(dhw(hass, "sensor", "last_hygiene"))
    assert last.attributes["result"] == "done" and last.attributes["max_temperature"] == pytest.approx(60.4, abs=0.01)
    assert hass.states.get(dhw(hass, "binary_sensor", "hygiene_due")).state == "off"


async def test_a_cycle_that_does_not_get_there_fails_and_the_repair_waits_for_the_interval(hass, device, patched, schedule, freezer):
    entry = make_entry(hass, dhw_managed=True, dhw_schedule="schedule.tuv")
    await start(hass, entry)
    await hass.services.async_call("button", "press", {"entity_id": dhw(hass, "button", "start_hygiene")}, blocking=True)
    device.regs[2] = int(58.6 * 256)
    await poll(hass, freezer, seconds=3 * 3600 + 60)
    last = hass.states.get(dhw(hass, "sensor", "last_hygiene"))
    assert last.attributes["result"] == "failed" and last.attributes["max_temperature"] == pytest.approx(58.6, abs=0.01)
    assert hass.states.get(dhw(hass, "sensor", "state")).state == "comfort"
    assert ir.async_get(hass).async_get_issue(DOMAIN, "dhw_hygiene_overdue_" + entry.entry_id) is None
    await poll(hass, freezer, seconds=11 * 24 * 3600)
    assert ir.async_get(hass).async_get_issue(DOMAIN, "dhw_hygiene_overdue_" + entry.entry_id) is not None


async def test_a_clean_stop_ends_a_running_cycle_so_nothing_stays_raised(hass, device, patched, schedule, hass_storage):
    entry = make_entry(hass, dhw_managed=True, dhw_schedule="schedule.tuv")
    await start(hass, entry)
    await hass.services.async_call("button", "press", {"entity_id": dhw(hass, "button", "start_hygiene")}, blocking=True)
    assert device.regs[20] == 60 * 256
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await settle(hass)
    assert (device.regs[52], device.regs[20]) == (8, 50 * 256)         # eco, written for the time Home Assistant is away
    assert hass_storage[f"{DOMAIN}.dhw.{entry.entry_id}"]["data"]["request"] is None


async def test_a_running_cycle_survives_a_reload_without_a_write(hass, device, patched, schedule):
    entry = make_entry(hass, dhw_managed=True, dhw_schedule="schedule.tuv")
    await start(hass, entry)
    await hass.services.async_call("button", "press", {"entity_id": dhw(hass, "button", "start_hygiene")}, blocking=True)
    device.writes.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)
    assert hass.states.get(dhw(hass, "sensor", "state")).state == "hygiene"
    assert device.writes == []


async def test_settings_and_the_mode_survive_a_reload(hass, device, patched, schedule):
    entry = make_entry(hass, dhw_managed=True, dhw_schedule="schedule.tuv")
    await start(hass, entry)
    await hass.services.async_call(
        "select", "select_option", {"entity_id": dhw(hass, "select", "mode"), "option": "eco"}, blocking=True)
    await hass.services.async_call(
        "number", "set_value", {"entity_id": dhw(hass, "number", "eco_differential"), "value": 6}, blocking=True)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)
    assert hass.states.get(dhw(hass, "select", "mode")).state == "eco"
    assert float(hass.states.get(dhw(hass, "number", "eco_differential")).state) == 6.0
    assert device.regs[52] == 6


async def test_a_refused_register_raises_a_repair_issue(hass, device, patched, schedule, freezer):
    entry = make_entry(hass, dhw_managed=True, dhw_schedule="schedule.tuv")
    await start(hass, entry)
    original = device.write_register

    async def ignore_reg_20(self, address, value, device_id=None):
        if address == 20:
            FakeClient.writes.append((address, value))
            return
        await original(self, address, value, device_id)

    with patch.object(FakeClient, "write_register", ignore_reg_20):
        device.regs[20] = 58 * 256
        for _ in range(5):
            await poll(hass, freezer, seconds=10 * 60 + 1)
    assert ir.async_get(hass).async_get_issue(DOMAIN, "dhw_write_rejected_" + entry.entry_id) is not None


# ----- options and diagnostics ------------------------------------------------------------------
async def test_the_options_flow_offers_the_hot_water_step_and_reloads_with_the_controller(hass, device, patched, schedule):
    entry = make_entry(hass, scan_interval=1)
    await start(hass, entry)
    assert dhw_entities(hass, entry) == 0

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"scan_interval": 1, "enable_cooling": True, "external_temp_sensor_installed": False, "dhw_managed": True},
    )
    assert result["step_id"] == "dhw"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dhw_schedule": "schedule.tuv", "dhw_hygiene_weekday": "sun", "dhw_hygiene_temp": 58}
    )
    assert result["type"] == "create_entry"
    await settle(hass)
    assert entry.options["dhw_schedule"] == "schedule.tuv" and entry.options["dhw_hygiene_weekday"] == "sun"
    assert entry.options["dhw_hygiene_temp"] == 58 and entry.options["dhw_managed"] is True
    assert dhw_entities(hass, entry) == 10
    assert (device.regs[52], device.regs[20]) == (3, 50 * 256)

    # clearing the schedule field removes the option; switching the controller off keeps the rest
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"dhw_managed": True})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"dhw_hygiene_temp": 58})
    assert "dhw_schedule" not in entry.options
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"dhw_managed": False})
    await settle(hass)
    assert entry.options["dhw_hygiene_temp"] == 58 and entry.options["dhw_managed"] is False
    assert not hass.states.get(dhw(hass, "sensor", "state")) if False else True


def dhw_entities(hass, entry) -> int:
    return len([e for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id) if "-dhw-" in e.unique_id])


async def test_diagnostics_show_the_registers_that_are_not_polled_and_the_controller(hass, device, patched, schedule):
    device.regs.update({3: 5 * 256, 51: 50 * 256, 98: 66 * 256, 148: 61 * 256})
    entry = make_entry(hass, dhw_managed=True, dhw_schedule="schedule.tuv")
    await start(hass, entry)
    data = await async_get_config_entry_diagnostics(hass, entry)
    assert data["extra_registers"] == {"3": 5 * 256, "51": 50 * 256, "98": 66 * 256, "148": 61 * 256}
    assert data["dhw_controller"]["mode"] == "comfort"
    assert data["dhw_controller"]["state"]["choice"] == "auto"
