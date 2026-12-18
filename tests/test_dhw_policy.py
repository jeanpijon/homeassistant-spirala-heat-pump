"""The decisions of the hot-water controller, with times injected: no clock, no Home Assistant."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from custom_components.spirala_heat_pump.dhw import HYGIENE, PASSIVE, TOP_UP, Mode, Outcome, Request
from custom_components.spirala_heat_pump.dhw_policy import (
    Config,
    Inputs,
    State,
    begin,
    hygiene_due,
    hygiene_overdue,
    step,
)

TZ = timezone(timedelta(hours=1))
SATURDAY_11 = datetime(2026, 12, 12, 11, 0, tzinfo=TZ)       # 12 December 2026 is a Saturday
MIN = timedelta(minutes=1)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def inputs(tank=46.0, schedule=False, away=False, export=None, battery=None) -> Inputs:
    return Inputs(tank=tank, schedule=schedule, away=away, export=export, battery=battery)


def cfg(**kw) -> Config:
    return Config(**kw)


def run(state, config, now, **kw):
    return step(state, config, now, TZ, inputs(**kw))


def recent() -> State:
    """A tank whose hygiene was done 3 days ago: not due."""
    return State(last_done=SATURDAY_11 - 3 * DAY)


# ----- the schedule ------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "schedule, mode, diff",
    [(True, Mode.COMFORT, 3), (False, Mode.ECO, 8), (None, Mode.ECO, 8)],
)
def test_the_schedule_chooses_comfort_and_a_missing_one_means_eco(schedule, mode, diff):
    result = run(recent(), cfg(schedule_entity="schedule.tuv"), SATURDAY_11 + 8 * HOUR, schedule=schedule)
    assert result.mode is mode
    assert (result.desired.enable, result.desired.setpoint, result.desired.diff) == (1, 50.0, diff)


def test_without_a_schedule_it_is_always_eco_whatever_the_helper_says():
    result = run(recent(), cfg(), SATURDAY_11 + 8 * HOUR, schedule=True)
    assert result.mode is Mode.ECO and result.reason == "no schedule"


def test_a_manual_mode_overrides_the_automation_and_auto_returns():
    state = recent()
    state.choice = "boost"
    assert run(state, cfg(), SATURDAY_11 + 8 * HOUR).desired.setpoint == 57.0
    state.choice = "off"
    assert run(state, cfg(), SATURDAY_11 + 8 * HOUR).desired.enable == 0
    state.choice = "auto"
    assert run(state, cfg(), SATURDAY_11 + 8 * HOUR).mode is Mode.ECO


# ----- away -------------------------------------------------------------------------------------
def test_away_turns_the_hot_water_off_only_after_the_delay():
    state, config = recent(), cfg(away_entity="alarm_control_panel.a")
    t = SATURDAY_11 + 8 * HOUR
    assert run(state, config, t, away=True).mode is Mode.ECO
    assert run(state, config, t + 23 * HOUR + 59 * MIN, away=True).mode is Mode.ECO
    result = run(state, config, t + 24 * HOUR, away=True)
    assert result.mode is Mode.OFF and result.desired.enable == 0 and result.away


def test_an_unavailable_alarm_counts_as_home_but_does_not_forget_when_away_began():
    state, config = recent(), cfg(away_entity="alarm_control_panel.a")
    t = SATURDAY_11 + 8 * HOUR
    run(state, config, t, away=True)
    assert run(state, config, t + 30 * HOUR, away=None).mode is Mode.ECO
    assert state.away_since == t
    assert run(state, config, t + 31 * HOUR, away=True).mode is Mode.OFF


def test_a_short_absence_does_not_start_a_hygiene_cycle_on_return():
    state, config = State(last_done=SATURDAY_11 - 30 * DAY), cfg(away_entity="alarm_control_panel.a")
    t = SATURDAY_11 + 2 * DAY                                  # Monday: not in the hygiene window
    run(state, config, t, away=True)
    result = run(state, config, t + 5 * HOUR, away=False)
    assert state.request is None and state.away_since is None and "home" in result.events


def test_coming_back_after_a_long_absence_starts_hygiene_if_due():
    state, config = State(last_done=SATURDAY_11 - 30 * DAY), cfg(away_entity="alarm_control_panel.a")
    t = SATURDAY_11 + 2 * DAY
    run(state, config, t, away=True)
    run(state, config, t + 3 * DAY, away=True)
    result = run(state, config, t + 3 * DAY + 2 * HOUR, away=False)
    assert state.request.kind == HYGIENE and "hygiene started: back from away" in result.events
    assert result.desired.setpoint == 60.0


def test_no_hygiene_while_away_long_enough_to_be_off():
    state, config = State(), cfg(away_entity="alarm_control_panel.a")
    run(state, config, SATURDAY_11 - 2 * DAY, away=True)
    result = run(state, config, SATURDAY_11, away=True)
    assert state.request is None and result.mode is Mode.OFF


# ----- hygiene ----------------------------------------------------------------------------------
def test_hygiene_starts_on_its_day_inside_its_window_when_due():
    state, config = State(last_done=SATURDAY_11 - 7 * DAY), cfg()
    assert run(state, config, SATURDAY_11 - MIN).desired.setpoint == 50.0
    result = run(state, config, SATURDAY_11)
    assert state.request.kind == HYGIENE and state.request.target == 60.0
    assert result.desired == type(result.desired)(1, 60.0, 2)
    assert state.request.deadline - state.request.started == timedelta(hours=3)


@pytest.mark.parametrize(
    "when",
    [
        SATURDAY_11 + 4 * HOUR,                 # window closed
        SATURDAY_11 + DAY + 8 * HOUR,           # Sunday, but the retry is off
        SATURDAY_11 + 3 * DAY,                  # Tuesday
    ],
)
def test_hygiene_does_not_start_outside_its_window(when):
    state = State(last_done=SATURDAY_11 - 30 * DAY)
    run(state, cfg(hygiene_retry=False), when)
    assert state.request is None


def test_hygiene_is_not_started_when_it_is_not_due():
    state = State(last_done=SATURDAY_11 - 5 * DAY)               # under the 6-day hard minimum
    run(state, cfg(), SATURDAY_11)
    assert state.request is None
    assert not hygiene_due(state, cfg(), SATURDAY_11)
    assert hygiene_due(state, cfg(), SATURDAY_11 + DAY)           # 6 days later


def test_the_interval_option_cannot_go_below_the_hard_minimum_gap():
    state = State(last_done=SATURDAY_11 - 4 * DAY)
    assert not hygiene_due(state, Config.from_options({"dhw_hygiene_interval": 1}), SATURDAY_11)
    assert Config.from_options({"dhw_hygiene_interval": 1}).hygiene_interval == 6 * DAY


def test_a_failed_cycle_is_retried_the_next_day_but_only_once_a_day():
    state, config = State(last_done=SATURDAY_11 - 30 * DAY), cfg()
    run(state, config, SATURDAY_11)
    result = run(state, config, SATURDAY_11 + 3 * HOUR + MIN, tank=58.5)       # the 3 h limit passes
    assert state.request is None and state.last_outcome.result == "failed"
    assert state.last_outcome.max_temp == 58.5 and "failed" in result.events[0]
    run(state, config, SATURDAY_11 + 3 * HOUR + 2 * MIN)                       # still inside the window
    assert state.request is None
    run(state, config, SATURDAY_11 + DAY + MIN)                                # Sunday
    assert state.request is not None and state.request.started == SATURDAY_11 + DAY + MIN


def test_no_retry_next_day_when_retry_is_off():
    state, config = State(last_done=SATURDAY_11 - 30 * DAY), cfg(hygiene_retry=False)
    run(state, config, SATURDAY_11)
    run(state, config, SATURDAY_11 + 3 * HOUR + MIN, tank=58.5)
    run(state, config, SATURDAY_11 + DAY + MIN)
    assert state.request is None


def test_a_finished_cycle_records_when_and_is_not_credited_twice():
    state, config = State(last_done=SATURDAY_11 - 30 * DAY), cfg()
    run(state, config, SATURDAY_11)
    run(state, config, SATURDAY_11 + 20 * MIN, tank=60.3)
    result = run(state, config, SATURDAY_11 + 50 * MIN, tank=60.2)
    assert state.request is None and state.last_done == SATURDAY_11 + 50 * MIN
    assert state.last_outcome.kind == HYGIENE and state.last_outcome.result == "done"
    assert not result.due
    for minutes in range(51, 200, 10):                                         # the tank stays hot
        run(state, config, SATURDAY_11 + minutes * MIN, tank=59.0)
    assert state.last_outcome.kind == HYGIENE


def test_the_pv_element_counts_as_a_hygiene_cycle():
    state, config = State(last_done=SATURDAY_11 - 5 * DAY), cfg()
    t = SATURDAY_11 + 3 * DAY                                                  # Tuesday: nothing scheduled
    run(state, config, t, tank=60.4)
    assert state.last_done == SATURDAY_11 - 5 * DAY
    run(state, config, t + 31 * MIN, tank=60.1)
    assert state.last_done == t + 31 * MIN and state.last_outcome.kind == PASSIVE


def test_no_automatic_cycle_while_the_hot_water_is_switched_off_by_hand():
    state = State(last_done=SATURDAY_11 - 30 * DAY, choice="off")
    result = run(state, cfg(), SATURDAY_11)
    assert state.request is None and result.desired.enable == 0
    state.choice = "auto"
    run(state, cfg(), SATURDAY_11 + MIN)
    assert state.request is not None


def test_no_cycle_starts_without_a_tank_temperature():
    state = State()
    run(state, cfg(), SATURDAY_11, tank=None)
    assert state.request is None


def test_overdue_after_the_interval_plus_three_days_counted_from_first_use_when_never_done():
    config = cfg()
    assert not hygiene_overdue(State(last_done=SATURDAY_11 - 10 * DAY), config, SATURDAY_11)
    assert hygiene_overdue(State(last_done=SATURDAY_11 - 11 * DAY), config, SATURDAY_11)
    assert hygiene_overdue(State(managed_since=SATURDAY_11 - 11 * DAY), config, SATURDAY_11)
    assert not hygiene_overdue(State(), config, SATURDAY_11)


# ----- manual requests --------------------------------------------------------------------------
def test_a_top_up_needs_a_cold_tank_and_a_reading():
    state, config = State(), cfg()
    assert begin(state, config, TOP_UP, SATURDAY_11, None, TZ) == "the tank temperature is unavailable"
    assert begin(state, config, TOP_UP, SATURDAY_11, 50.0, TZ) == "the tank is already at the setpoint"
    assert begin(state, config, TOP_UP, SATURDAY_11, 45.0, TZ) is None
    assert state.request.target == 50.0 and state.request.deadline == SATURDAY_11 + 2 * HOUR
    assert begin(state, config, TOP_UP, SATURDAY_11, 45.0, TZ) == "a charge is already running"


def test_a_manual_hygiene_replaces_a_top_up_but_not_another_hygiene_and_ignores_the_due_date():
    state, config = State(last_done=SATURDAY_11 - DAY), cfg()
    begin(state, config, TOP_UP, SATURDAY_11, 45.0, TZ)
    assert begin(state, config, HYGIENE, SATURDAY_11, 45.0, TZ) is None
    assert state.request.kind == HYGIENE
    assert begin(state, config, HYGIENE, SATURDAY_11, 45.0, TZ) == "a hygiene cycle is already running"


def test_a_running_request_survives_a_restart():
    state, config = State(), cfg()
    begin(state, config, HYGIENE, SATURDAY_11, 50.0, TZ)
    run(state, config, SATURDAY_11 + 10 * MIN, tank=60.2)
    revived = State.from_dict(state.to_dict())
    assert revived.request == state.request and revived.request.reached_at is not None
    result = run(revived, config, SATURDAY_11 + 41 * MIN, tank=60.0)
    assert revived.request is None and result.events and revived.last_done is not None


# ----- PV boost ---------------------------------------------------------------------------------
PV = dict(export_entity="sensor.export")


def test_boost_needs_the_export_held_for_the_duration():
    state, config = recent(), cfg(**PV)
    t = SATURDAY_11 + 5 * HOUR
    assert run(state, config, t, export=5000).mode is Mode.ECO
    assert run(state, config, t + 9 * MIN, export=5000).mode is Mode.ECO
    result = run(state, config, t + 10 * MIN, export=5000)
    assert result.mode is Mode.BOOST and (result.desired.setpoint, result.desired.diff) == (57.0, 2)
    assert result.reason == "PV export 5000 W"


def test_a_dip_below_the_threshold_restarts_the_count():
    state, config = recent(), cfg(**PV)
    t = SATURDAY_11 + 5 * HOUR
    run(state, config, t, export=5000)
    run(state, config, t + 6 * MIN, export=1000)
    assert run(state, config, t + 12 * MIN, export=5000).mode is Mode.ECO


def test_boost_ends_when_the_export_falls_below_half_the_threshold():
    state, config = recent(), cfg(**PV)
    t = SATURDAY_11 + 5 * HOUR
    run(state, config, t, export=5000)
    assert run(state, config, t + 10 * MIN, export=5000).mode is Mode.BOOST
    assert run(state, config, t + 11 * MIN, export=3000).mode is Mode.BOOST      # between half and the threshold
    assert run(state, config, t + 12 * MIN, export=2000).mode is Mode.ECO


def test_boost_with_a_battery_sensor_needs_the_battery_and_an_unavailable_one_means_no_boost():
    state, config = recent(), cfg(battery_entity="sensor.battery", **PV)
    t = SATURDAY_11 + 5 * HOUR
    for battery in (80.0, None):
        run(state, config, t, export=5000, battery=battery)
        assert run(state, config, t + 11 * MIN, export=5000, battery=battery).mode is Mode.ECO
    run(state, config, t + 20 * MIN, export=5000, battery=97.0)
    assert run(state, config, t + 31 * MIN, export=5000, battery=97.0).mode is Mode.BOOST


def test_an_unavailable_export_sensor_means_no_boost():
    state, config = recent(), cfg(**PV)
    t = SATURDAY_11 + 5 * HOUR
    run(state, config, t, export=5000)
    assert run(state, config, t + 30 * MIN, export=None).mode is Mode.ECO


def test_away_beats_boost_and_boost_beats_the_schedule():
    state = recent()
    config = cfg(schedule_entity="schedule.tuv", away_entity="alarm_control_panel.a", **PV)
    t = SATURDAY_11 + 5 * HOUR
    run(state, config, t, away=False, export=5000, schedule=True)
    assert run(state, config, t + 10 * MIN, away=False, export=5000, schedule=True).mode is Mode.BOOST
    run(state, config, t + 11 * MIN, away=True, export=5000, schedule=True)
    assert run(state, config, t + 11 * MIN + 25 * HOUR, away=True, export=5000, schedule=True).mode is Mode.OFF


# ----- configuration and persistence ------------------------------------------------------------
def test_options_are_clamped_into_their_limits():
    c = Config.from_options({
        "dhw_hygiene_temp": 99, "dhw_hygiene_hold": 1, "dhw_hygiene_timeout": 9999,
        "dhw_hygiene_weekday": "someday", "dhw_hygiene_time": "later",
        "dhw_pv_battery_min": 5, "dhw_away_delay": 0,
    })
    assert c.hygiene_temp == 60.0 and c.hygiene_hold == 10 * MIN
    assert c.hygiene_timeout == timedelta(hours=4)
    assert c.hygiene_weekday == 5 and c.hygiene_time.hour == 11
    assert c.battery_min == 50 and c.away_delay == HOUR
    assert Config.from_options({"dhw_hygiene_temp": 30}).hygiene_temp == 55.0


def test_the_timeout_is_always_longer_than_the_hold():
    c = Config.from_options({"dhw_hygiene_hold": 120, "dhw_hygiene_timeout": 60})
    assert c.hygiene_timeout > c.hygiene_hold


def test_state_round_trips_and_garbage_falls_back_to_defaults():
    state = State(choice="comfort", away_since=SATURDAY_11, last_done=SATURDAY_11 - DAY,
                  last_outcome=Outcome(HYGIENE, "done", SATURDAY_11, 60.4), managed_since=SATURDAY_11 - 9 * DAY)
    state.request = Request(TOP_UP, 50.0, timedelta(0), SATURDAY_11, SATURDAY_11 + 2 * HOUR)
    assert State.from_dict(state.to_dict()).to_dict() == state.to_dict()
    broken = State.from_dict({"choice": "lava", "away_since": "yesterday", "request": {"kind": "x"}, "settings": 7})
    assert broken.choice == "auto" and broken.away_since is None and broken.request is None
    assert State.from_dict(None).to_dict() == State().to_dict()
