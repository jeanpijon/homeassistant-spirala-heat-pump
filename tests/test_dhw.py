"""The hot-water registers for each mode, and how a charge request ends. Pure, no Home Assistant."""
from __future__ import annotations

import itertools
from datetime import datetime, timedelta, timezone

import pytest

from custom_components.spirala_heat_pump import limits
from custom_components.spirala_heat_pump.dhw import (
    HYGIENE,
    TOP_UP,
    Desired,
    Hold,
    Mode,
    Request,
    Settings,
    advance,
    desired,
    registers,
)

T0 = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
MIN = timedelta(minutes=1)


def hygiene(target=60.0, hold=30, timeout=180) -> Request:
    return Request(HYGIENE, target, timedelta(minutes=hold), T0, T0 + timedelta(minutes=timeout))


def top_up(target=50.0) -> Request:
    return Request(TOP_UP, target, timedelta(0), T0, T0 + timedelta(hours=2))


# ----- desired ----------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "mode, expected",
    [
        (Mode.ECO, Desired(1, 50.0, 8)),
        (Mode.COMFORT, Desired(1, 50.0, 3)),
        (Mode.BOOST, Desired(1, 57.0, 2)),
        (Mode.OFF, Desired(0, None, None)),
    ],
)
def test_each_mode_has_its_registers(mode, expected):
    assert desired(mode, Settings(), None) == expected


def test_a_request_overrides_every_mode_and_starts_the_heat_pump_at_once():
    for mode in Mode:
        assert desired(mode, Settings(), hygiene()) == Desired(1, 60.0, 2)
        assert desired(mode, Settings(), top_up()) == Desired(1, 50.0, 2)


def test_registers_are_raw_values_in_write_order():
    assert registers(Desired(1, 50.0, 8)) == {40: 1, 52: 8, 20: 12800}
    assert list(registers(Desired(1, 57.5, 2))) == [40, 52, 20]
    assert registers(Desired(0, None, None)) == {40: 0}


def test_no_combination_leaves_the_hard_limits():
    extreme = [-5, 0, 40, 50, 60, 99]
    for mode, sp, diff, boost, request in itertools.product(
        Mode, extreme, [0, 1, 2, 10, 50], extreme, [None, hygiene(99), hygiene(10), top_up(99), top_up(-3)]
    ):
        want = desired(mode, Settings(sp, diff, diff, boost), request)
        if want.setpoint is None:
            continue
        assert limits.DHW_SETPOINT_MIN <= want.setpoint <= limits.DHW_SETPOINT_MAX_HYGIENE
        assert limits.DHW_DIFF_MIN <= want.diff <= limits.DHW_DIFF_MAX
        if request is None and mode is not Mode.BOOST:
            assert want.setpoint <= limits.DHW_SETPOINT_MAX_NORMAL
        if request is None:
            assert want.setpoint <= limits.DHW_SETPOINT_MAX_BOOST
        if request is not None and request.kind == TOP_UP:
            assert want.setpoint <= limits.DHW_SETPOINT_MAX_NORMAL


def test_the_everyday_setpoint_goes_up_to_55_and_boost_stays_above_it():
    assert Settings(setpoint=54.0).sanitized().setpoint == 54.0
    assert Settings(setpoint=60.0).sanitized().setpoint == 55.0
    assert Settings(boost_setpoint=50.0).sanitized().boost_setpoint == 55.0
    assert Settings(boost_setpoint=70.0).sanitized().boost_setpoint == 58.0
    assert desired(Mode.COMFORT, Settings(setpoint=54.0), None) == Desired(1, 54.0, 3)
    assert desired(Mode.ECO, Settings(setpoint=54.0), None) == Desired(1, 54.0, 8)


def test_settings_survive_a_round_trip_and_garbage_falls_back_to_defaults():
    s = Settings(48.5, 6, 4, 57.0)
    assert Settings.from_dict(s.to_dict()) == s
    assert Settings.from_dict({"setpoint": "hot"}) == Settings()


# ----- requests ---------------------------------------------------------------------------------
def test_a_top_up_is_done_when_the_tank_reaches_the_target():
    request, outcome = advance(top_up(), 46.0, T0 + 10 * MIN)
    assert outcome is None and request.max_temp == 46.0
    request, outcome = advance(request, 50.1, T0 + 40 * MIN)
    assert request is None
    assert (outcome.kind, outcome.result, outcome.max_temp) == (TOP_UP, "done", 50.1)


def test_hygiene_needs_the_temperature_held_for_the_hold_time():
    request, outcome = advance(hygiene(), 58.0, T0)
    assert request.reached_at is None
    request, outcome = advance(request, 60.2, T0 + 20 * MIN)
    assert request.reached_at == T0 + 20 * MIN
    request, outcome = advance(request, 58.5, T0 + 49 * MIN)        # inside the heat pump's band
    assert outcome is None and request.reached_at == T0 + 20 * MIN
    request, outcome = advance(request, 59.0, T0 + 50 * MIN)
    assert request is None and outcome.result == "done" and outcome.max_temp == 60.2


def test_hygiene_starts_counting_again_when_the_tank_falls_out_of_the_band():
    request, _ = advance(hygiene(), 60.1, T0)
    request, _ = advance(request, 56.9, T0 + 10 * MIN)
    assert request.reached_at is None
    request, outcome = advance(request, 60.3, T0 + 20 * MIN)
    assert request.reached_at == T0 + 20 * MIN and outcome is None


def test_a_request_that_never_gets_there_fails_at_its_deadline_with_the_best_temperature():
    request = hygiene(timeout=180)
    for minutes, temp in ((10, 52.0), (60, 58.7), (120, 58.9)):
        request, outcome = advance(request, temp, T0 + minutes * MIN)
        assert outcome is None
    request, outcome = advance(request, 58.4, T0 + 181 * MIN)
    assert request is None
    assert (outcome.result, outcome.max_temp) == ("failed", 58.9)


def test_an_unavailable_tank_cannot_finish_a_request_but_the_deadline_still_ends_it():
    request, outcome = advance(hygiene(), None, T0 + 60 * MIN)
    assert outcome is None and request.max_temp is None
    request, outcome = advance(request, None, T0 + 181 * MIN)
    assert request is None and outcome.result == "failed" and outcome.max_temp is None


def test_request_round_trips_through_the_store():
    request, _ = advance(hygiene(), 60.4, T0 + 5 * MIN)
    assert Request.from_dict(request.to_dict()) == request
    assert Request.from_dict({"kind": "hygiene"}) is None


# ----- passive credit ---------------------------------------------------------------------------
def test_hold_counts_once_per_heating_and_again_only_after_cooling():
    hold, hold_time = Hold(), timedelta(minutes=30)
    assert not hold.update(60.5, 60.0, hold_time, T0)
    assert hold.update(60.1, 60.0, hold_time, T0 + 30 * MIN)
    assert not hold.update(60.4, 60.0, hold_time, T0 + 90 * MIN)     # still hot: not credited twice
    assert not hold.update(55.0, 60.0, hold_time, T0 + 200 * MIN)    # cooled: armed again
    assert not hold.update(60.2, 60.0, hold_time, T0 + 300 * MIN)
    assert hold.update(60.2, 60.0, hold_time, T0 + 331 * MIN)
