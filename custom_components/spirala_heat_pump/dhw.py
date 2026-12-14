"""Hot-water (DHW) controller: what the heat pump's registers should hold. Pure logic, no Home Assistant.

The heat pump stays the inner loop: it starts a hot-water run when the tank is below
``setpoint - differential`` and stops at the setpoint. This module only decides those numbers.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from .const import DIFF_REGS, MODE_TOGGLE_REGS, SETPOINT_REGS
from .limits import (
    DHW_DIFF_MAX,
    DHW_DIFF_MIN,
    DHW_SETPOINT_MAX_BOOST,
    DHW_SETPOINT_MAX_HYGIENE,
    DHW_SETPOINT_MAX_NORMAL,
    DHW_SETPOINT_MIN,
    clamp,
)


class Mode(StrEnum):
    ECO = "eco"
    COMFORT = "comfort"
    BOOST = "boost"
    OFF = "off"


TOP_UP = "top_up"        # one charge to the normal setpoint
HYGIENE = "hygiene"      # one charge to the hygiene temperature, held for a while
PASSIVE = "passive"      # hygiene credit for a tank that something else (the PV element) heated

# While a request runs the heat pump must start at once, whatever the tank had cooled to: with the
# everyday 8 K differential a charge to 50 °C would not start before the tank fell to 42 °C.
REQUEST_DIFF = 2
BOOST_DIFF = 2
TOP_UP_TIMEOUT = timedelta(hours=2)
# The heat pump re-heats at setpoint minus its 2 K differential: 1 K of margin for the sensor.
HOLD_BAND = 3.0


@dataclass(frozen=True)
class Settings:
    """The numbers the user can change, always inside the hard limits."""

    setpoint: float = 50.0
    eco_diff: int = 8
    comfort_diff: int = 3
    boost_setpoint: float = 55.0

    def sanitized(self) -> Settings:
        return Settings(
            setpoint=clamp(self.setpoint, DHW_SETPOINT_MIN, DHW_SETPOINT_MAX_NORMAL),
            eco_diff=int(clamp(round(self.eco_diff), DHW_DIFF_MIN, DHW_DIFF_MAX)),
            comfort_diff=int(clamp(round(self.comfort_diff), DHW_DIFF_MIN, DHW_DIFF_MAX)),
            boost_setpoint=clamp(self.boost_setpoint, DHW_SETPOINT_MAX_NORMAL, DHW_SETPOINT_MAX_BOOST),
        )

    def to_dict(self) -> dict[str, Any]:
        return {"setpoint": self.setpoint, "eco_diff": self.eco_diff,
                "comfort_diff": self.comfort_diff, "boost_setpoint": self.boost_setpoint}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Settings:
        base = cls()
        if not isinstance(data, dict):
            return base
        try:
            return cls(
                setpoint=float(data.get("setpoint", base.setpoint)),
                eco_diff=int(data.get("eco_diff", base.eco_diff)),
                comfort_diff=int(data.get("comfort_diff", base.comfort_diff)),
                boost_setpoint=float(data.get("boost_setpoint", base.boost_setpoint)),
            ).sanitized()
        except (TypeError, ValueError):
            return base


@dataclass(frozen=True)
class Desired:
    """Registers 40 (enable), 20 (setpoint) and 52 (differential). None leaves a register alone."""

    enable: int
    setpoint: float | None
    diff: int | None


@dataclass(frozen=True)
class Request:
    """One charge of the tank: ends when the target is reached and held, or at the deadline."""

    kind: str                       # TOP_UP or HYGIENE
    target: float
    hold: timedelta
    started: datetime
    deadline: datetime
    reached_at: datetime | None = None
    max_temp: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "target": self.target, "hold": self.hold.total_seconds(),
            "started": self.started.isoformat(), "deadline": self.deadline.isoformat(),
            "reached_at": self.reached_at.isoformat() if self.reached_at else None,
            "max_temp": self.max_temp,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Request | None:
        try:
            return cls(
                kind=data["kind"], target=float(data["target"]), hold=timedelta(seconds=data["hold"]),
                started=datetime.fromisoformat(data["started"]), deadline=datetime.fromisoformat(data["deadline"]),
                reached_at=datetime.fromisoformat(data["reached_at"]) if data.get("reached_at") else None,
                max_temp=data.get("max_temp"),
            )
        except (KeyError, TypeError, ValueError):
            return None


@dataclass(frozen=True)
class Outcome:
    kind: str                       # HYGIENE, PASSIVE or TOP_UP
    result: str                     # "done" or "failed"
    at: datetime
    max_temp: float | None

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "result": self.result, "at": self.at.isoformat(), "max_temp": self.max_temp}

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> Outcome | None:
        try:
            return cls(data["kind"], data["result"], datetime.fromisoformat(data["at"]), data.get("max_temp"))
        except (KeyError, TypeError, ValueError):
            return None


def desired(mode: Mode, settings: Settings, request: Request | None) -> Desired:
    """The registers for a mode; a running request overrides every mode."""
    s = settings.sanitized()
    if request is not None:
        ceiling = DHW_SETPOINT_MAX_HYGIENE if request.kind == HYGIENE else DHW_SETPOINT_MAX_NORMAL
        return Desired(1, clamp(request.target, DHW_SETPOINT_MIN, ceiling), REQUEST_DIFF)
    if mode is Mode.OFF:
        return Desired(0, None, None)
    if mode is Mode.BOOST:
        return Desired(1, s.boost_setpoint, BOOST_DIFF)
    if mode is Mode.COMFORT:
        return Desired(1, s.setpoint, s.comfort_diff)
    return Desired(1, s.setpoint, s.eco_diff)


@dataclass
class Hold:
    """The tank has reached a temperature and has to stay near it for a while."""

    reached_at: datetime | None = None
    latched: bool = False           # completed once: count again only after the tank has cooled

    def update(self, temp: float | None, target: float, hold: timedelta, now: datetime) -> bool:
        """True in the update where the hold is completed."""
        if temp is None:
            return False
        if self.latched:
            if temp < target - HOLD_BAND:
                self.latched = False
            return False
        if self.reached_at is None:
            if temp >= target:
                self.reached_at = now
        elif temp < target - HOLD_BAND:
            self.reached_at = None          # fell back before the hold was over
        if self.reached_at is not None and now - self.reached_at >= hold:
            self.reached_at = None
            self.latched = True
            return True
        return False


def advance(request: Request, temp: float | None, now: datetime) -> tuple[Request | None, Outcome | None]:
    """One look at the tank: the request goes on, or ends as done or failed."""
    max_temp = request.max_temp
    if temp is not None:
        max_temp = temp if max_temp is None else max(max_temp, temp)
    tracker = Hold(request.reached_at)
    done = tracker.update(temp, request.target, request.hold, now)
    if done:
        return None, Outcome(request.kind, "done", now, max_temp)
    if now >= request.deadline:
        return None, Outcome(request.kind, "failed", now, max_temp)
    return replace(request, reached_at=tracker.reached_at, max_temp=max_temp), None


def registers(wanted: Desired) -> dict[int, int]:
    """Register address -> raw value, in the order they are written."""
    out = {MODE_TOGGLE_REGS["dhw_enable"]: wanted.enable}
    if wanted.diff is not None:
        out[DIFF_REGS["diff_dhw"]] = wanted.diff
    if wanted.setpoint is not None:
        out[SETPOINT_REGS["setpoint_dhw"]] = int(round(wanted.setpoint * 256))
    return out
