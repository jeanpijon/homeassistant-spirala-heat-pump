"""Every enum value a sensor can show needs a label in each shipped language."""
import json
from pathlib import Path

import pytest

from custom_components.spirala_heat_pump.const import (
    ACTIVE_CIRCUIT_ENUM,
    ERROR_ENUM,
    NOT_RUNNING_ENUM,
)

TRANSLATIONS = Path(__file__).parents[1] / "custom_components" / "spirala_heat_pump" / "translations"
ENUMS = {
    "error_code": ERROR_ENUM,
    "not_running_reason": NOT_RUNNING_ENUM,
    "active_circuit": ACTIVE_CIRCUIT_ENUM,
}


@pytest.mark.parametrize("lang", ["en", "cs"])
@pytest.mark.parametrize("sensor", sorted(ENUMS))
def test_enum_values_are_translated(lang, sensor):
    data = json.loads((TRANSLATIONS / f"{lang}.json").read_text(encoding="utf-8"))
    labels = data["entity"]["sensor"][sensor].get("state", {})
    missing = sorted(set(ENUMS[sensor].values()) - set(labels))
    assert not missing, f"{lang}: {sensor} has no label for {missing}"


@pytest.mark.parametrize("sensor", sorted(ENUMS))
def test_enum_values_are_valid_translation_keys(sensor):
    # hassfest: [a-z0-9-_]+, no leading/trailing hyphen or underscore
    import re
    for value in ENUMS[sensor].values():
        assert re.fullmatch(r"[a-z0-9]([a-z0-9_-]*[a-z0-9])?", value), value


# ----- the hot-water controller's entities, options and messages ---------------------------------
DHW_ENTITIES = {
    "select": ["dhw_mode"],
    "number": ["dhw_setpoint", "dhw_eco_differential", "dhw_comfort_differential", "dhw_boost_setpoint"],
    "button": ["dhw_top_up", "dhw_start_hygiene"],
    "sensor": ["dhw_state", "dhw_last_hygiene"],
    "binary_sensor": ["dhw_hygiene_due"],
}


def load(lang):
    return json.loads((TRANSLATIONS / f"{lang}.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("lang", ["en", "cs"])
def test_every_hot_water_entity_has_a_name(lang):
    entity = load(lang)["entity"]
    for domain, keys in DHW_ENTITIES.items():
        for key in keys:
            assert entity[domain][key]["name"], (domain, key)


@pytest.mark.parametrize("lang", ["en", "cs"])
def test_hot_water_states_are_translated(lang):
    from custom_components.spirala_heat_pump.dhw_policy import CHOICES
    from custom_components.spirala_heat_pump.sensor import DHW_STATES

    entity = load(lang)["entity"]
    assert set(entity["select"]["dhw_mode"]["state"]) == set(CHOICES)
    assert set(entity["sensor"]["dhw_state"]["state"]) == set(DHW_STATES)


@pytest.mark.parametrize("lang", ["en", "cs"])
def test_every_option_of_the_hot_water_step_has_a_label_and_the_selectors_are_translated(lang):
    from custom_components.spirala_heat_pump.config_flow import AWAY_STATES, _dhw_schema
    from custom_components.spirala_heat_pump.dhw_policy import WEEKDAYS

    data = load(lang)
    labels = data["options"]["step"]["dhw"]["data"]
    assert {str(key) for key in _dhw_schema({}).schema} == set(labels)
    assert set(data["selector"]["dhw_weekday"]["options"]) == set(WEEKDAYS)
    assert set(data["selector"]["dhw_away_states"]["options"]) == set(AWAY_STATES)
    assert "dhw_managed" in data["options"]["step"]["init"]["data"]


@pytest.mark.parametrize("lang", ["en", "cs"])
def test_messages_have_the_placeholders_the_code_passes(lang):
    import re

    data = load(lang)
    placeholders = {
        ("issues", "dhw_write_rejected"): {"registers"},
        ("issues", "dhw_schedule_unavailable"): {"entity"},
        ("issues", "dhw_hygiene_overdue"): set(),
        ("exceptions", "dhw_not_started"): {"reason"},
        ("exceptions", "dhw_managed"): set(),
    }
    for (section, key), expected in placeholders.items():
        entry = data[section][key]
        text = entry.get("description") or entry["message"]
        assert set(re.findall(r"\{(\w+)\}", text)) == expected, (section, key)
        if section == "issues":
            assert entry["title"]
