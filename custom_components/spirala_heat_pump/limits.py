"""Hard limits of the hot-water controller.

These are code, not options: options and entities can only move values inside them, whatever
the schedule, the alarm or a PV sensor says. A change here is a release.
"""
from __future__ import annotations

from datetime import timedelta

# Register 20, hot-water setpoint [°C]
DHW_SETPOINT_MIN = 40.0
DHW_SETPOINT_MAX_NORMAL = 55.0    # eco, comfort and a top-up
DHW_SETPOINT_MAX_BOOST = 58.0     # boost: hotter than the everyday setpoint, by hand or on surplus PV
DHW_SETPOINT_MAX_HYGIENE = 60.0   # only while a hygiene request runs
HYGIENE_TEMP_MIN = 55.0

# Register 52, hot-water differential [K]
DHW_DIFF_MIN = 2
DHW_DIFF_MAX = 10

REQUEST_MAX = timedelta(hours=4)          # no charge request may run longer
HYGIENE_MIN_GAP = timedelta(days=6)       # between two automatic hygiene cycles

# Register 18, circuit 1 [°C]. Reserved for the floor-heating supervisor, which does not write it yet.
CIRCUIT_1_SETPOINT_MAX = 40.0


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))
