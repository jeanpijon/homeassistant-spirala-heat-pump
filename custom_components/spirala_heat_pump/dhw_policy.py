"""Hot-water decisions: which mode applies, when a charge starts. Pure logic with injected times.

The controller calls ``step`` on every poll and on every change of an input entity. The schedule
helper only says when comfort is wanted. Hygiene, the hard limits and the safe values for an
unavailable input are decided here.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Any

from .dhw import (
    HYGIENE,
    PASSIVE,
    TOP_UP,
    TOP_UP_TIMEOUT,
    Desired,
    Hold,
    Mode,
    Outcome,
    Request,
    Settings,
    advance,
    desired,
)
from .limits import HYGIENE_MIN_GAP, HYGIENE_TEMP_MIN, REQUEST_MAX, DHW_SETPOINT_MAX_HYGIENE, clamp

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
HYGIENE_WINDOW = timedelta(hours=4)        # an automatic cycle may start this long after its start time
OVERDUE_SLACK = timedelta(days=3)
CHOICES = ("auto", "eco", "comfort", "boost", "off")


def _number(options: Mapping[str, Any], key: str, default: float, low: float, high: float) -> float:
    try:
        value = float(options.get(key, default))
    except (TypeError, ValueError):
        value = default
    return clamp(value, low, high)


@dataclass(frozen=True)
class Config:
    """The options of the controller, already inside their limits."""

    schedule_entity: str | None = None
    hygiene_temp: float = 60.0
    hygiene_hold: timedelta = timedelta(minutes=30)
    hygiene_timeout: timedelta = timedelta(hours=3)
    hygiene_interval: timedelta = timedelta(days=7)
    hygiene_weekday: int = 5                      # Monday is 0
    hygiene_time: time = time(11, 0)
    hygiene_retry: bool = True                    # try again the next day if the cycle failed
    away_entity: str | None = None
    away_states: tuple[str, ...] = ("armed_away",)
    away_delay: timedelta = timedelta(hours=24)
    export_entity: str | None = None
    export_threshold: float = 4500.0
    export_duration: timedelta = timedelta(minutes=10)
    battery_entity: str | None = None
    battery_min: float = 95.0

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> Config:
        hold = _number(options, "dhw_hygiene_hold", 30, 10, 120)
        timeout = _number(options, "dhw_hygiene_timeout", 180, hold + 30, REQUEST_MAX.total_seconds() / 60)
        weekday = options.get("dhw_hygiene_weekday", "sat")
        try:
            at = time.fromisoformat(str(options.get("dhw_hygiene_time", "11:00:00")))
        except ValueError:
            at = time(11, 0)
        away_states = options.get("dhw_away_states") or ["armed_away"]
        return cls(
            schedule_entity=options.get("dhw_schedule") or None,
            hygiene_temp=_number(options, "dhw_hygiene_temp", 60, HYGIENE_TEMP_MIN, DHW_SETPOINT_MAX_HYGIENE),
            hygiene_hold=timedelta(minutes=hold),
            hygiene_timeout=timedelta(minutes=timeout),
            hygiene_interval=timedelta(days=_number(options, "dhw_hygiene_interval", 7, 6, 14)),
            hygiene_weekday=WEEKDAYS.index(weekday) if weekday in WEEKDAYS else 5,
            hygiene_time=at.replace(microsecond=0),
            hygiene_retry=bool(options.get("dhw_hygiene_retry", True)),
            away_entity=options.get("dhw_away_entity") or None,
            away_states=tuple(away_states),
            away_delay=timedelta(hours=_number(options, "dhw_away_delay", 24, 1, 168)),
            export_entity=options.get("dhw_pv_export_entity") or None,
            export_threshold=_number(options, "dhw_pv_threshold", 4500, 500, 20000),
            export_duration=timedelta(minutes=_number(options, "dhw_pv_duration", 10, 1, 120)),
            battery_entity=options.get("dhw_pv_battery_entity") or None,
            battery_min=_number(options, "dhw_pv_battery_min", 95, 50, 100),
        )

    def input_entities(self) -> list[str]:
        return [e for e in (self.schedule_entity, self.away_entity, self.export_entity, self.battery_entity) if e]


@dataclass
class State:
    """What survives a restart (``to_dict``) and what does not (the last three fields)."""

    choice: str = "auto"
    settings: Settings = field(default_factory=Settings)
    request: Request | None = None
    away_since: datetime | None = None
    last_done: datetime | None = None            # last successful hygiene, by request or passive
    last_outcome: Outcome | None = None          # last hygiene attempt or credit, done or failed
    last_attempt_day: date | None = None         # one automatic attempt per day
    managed_since: datetime | None = None
    pv_since: datetime | None = None
    pv_active: bool = False
    passive: Hold = field(default_factory=Hold)

    def to_dict(self) -> dict[str, Any]:
        return {
            "choice": self.choice,
            "settings": self.settings.to_dict(),
            "request": self.request.to_dict() if self.request else None,
            "away_since": self.away_since.isoformat() if self.away_since else None,
            "last_done": self.last_done.isoformat() if self.last_done else None,
            "last_outcome": self.last_outcome.to_dict() if self.last_outcome else None,
            "last_attempt_day": self.last_attempt_day.isoformat() if self.last_attempt_day else None,
            "managed_since": self.managed_since.isoformat() if self.managed_since else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> State:
        data = data if isinstance(data, Mapping) else {}

        def moment(key: str) -> datetime | None:
            try:
                return datetime.fromisoformat(data[key]) if data.get(key) else None
            except (TypeError, ValueError):
                return None

        try:
            attempt = date.fromisoformat(data["last_attempt_day"]) if data.get("last_attempt_day") else None
        except (TypeError, ValueError):
            attempt = None
        choice = data.get("choice")
        return cls(
            choice=choice if choice in CHOICES else "auto",
            settings=Settings.from_dict(data.get("settings") or {}),
            request=Request.from_dict(data["request"]) if data.get("request") else None,
            away_since=moment("away_since"),
            last_done=moment("last_done"),
            last_outcome=Outcome.from_dict(data.get("last_outcome")),
            last_attempt_day=attempt,
            managed_since=moment("managed_since"),
        )


@dataclass(frozen=True)
class Inputs:
    """None means unavailable. For each input the safe value is the one that costs comfort, not energy."""

    tank: float | None
    schedule: bool | None        # True: a comfort block is active
    away: bool | None            # True: the alarm is in an away state
    export: float | None         # grid export [W]
    battery: float | None        # [%]


@dataclass(frozen=True)
class Step:
    mode: Mode
    desired: Desired
    reason: str
    due: bool
    overdue: bool
    away: bool
    events: tuple[str, ...]
    dirty: bool                  # something that is stored changed


def _away_elapsed(state: State, cfg: Config, now: datetime) -> bool:
    return state.away_since is not None and now >= state.away_since + cfg.away_delay


def away_now(state: State, cfg: Config, now: datetime, inp: Inputs) -> bool:
    """Away for longer than the delay. An alarm that is unavailable counts as not away."""
    return inp.away is not None and _away_elapsed(state, cfg, now)


def hygiene_due(state: State, cfg: Config, now: datetime) -> bool:
    """Never under the hard minimum gap, whatever the configured interval."""
    if state.last_done is None:
        return True
    return now - state.last_done >= max(HYGIENE_MIN_GAP, cfg.hygiene_interval - timedelta(days=1))


def hygiene_overdue(state: State, cfg: Config, now: datetime) -> bool:
    since = state.last_done or state.managed_since
    return since is not None and now - since > cfg.hygiene_interval + OVERDUE_SLACK


def _in_hygiene_window(cfg: Config, now: datetime, tz: tzinfo) -> bool:
    local = now.astimezone(tz)
    days = {cfg.hygiene_weekday}
    if cfg.hygiene_retry:
        days.add((cfg.hygiene_weekday + 1) % 7)
    if local.weekday() not in days:
        return False
    start = datetime.combine(local.date(), cfg.hygiene_time, tz)
    return start <= local < start + HYGIENE_WINDOW


def begin(state: State, cfg: Config, kind: str, now: datetime, tank: float | None, tz: tzinfo) -> str | None:
    """Start a charge request. Returns why it did not start, or None when it did."""
    if tank is None:
        return "the tank temperature is unavailable"
    if kind == TOP_UP:
        if state.request is not None:
            return "a charge is already running"
        target = state.settings.sanitized().setpoint
        if tank >= target:
            return "the tank is already at the setpoint"
        state.request = Request(TOP_UP, target, timedelta(0), now, now + TOP_UP_TIMEOUT)
        return None
    if state.request is not None and state.request.kind == HYGIENE:
        return "a hygiene cycle is already running"
    timeout = min(cfg.hygiene_timeout, REQUEST_MAX)
    state.request = Request(HYGIENE, cfg.hygiene_temp, cfg.hygiene_hold, now, now + timeout)
    state.last_attempt_day = now.astimezone(tz).date()
    return None


def _record(state: State, outcome: Outcome, events: list[str]) -> None:
    events.append(f"{outcome.kind} {outcome.result} (max {outcome.max_temp} °C)")
    if outcome.kind in (HYGIENE, PASSIVE):
        state.last_outcome = outcome
        if outcome.result == "done":
            state.last_done = outcome.at
    if outcome.kind == HYGIENE and outcome.result == "done":
        state.passive.latched = True         # the tank is still hot: do not credit the same heat twice


def _pv_boost(state: State, cfg: Config, now: datetime, inp: Inputs) -> bool:
    if not cfg.export_entity or inp.export is None:
        state.pv_since = None
        state.pv_active = False
        return False
    if state.pv_active:
        if inp.export < cfg.export_threshold / 2:
            state.pv_active = False
            state.pv_since = None
        return state.pv_active
    battery_ok = not cfg.battery_entity or (inp.battery is not None and inp.battery >= cfg.battery_min)
    if inp.export >= cfg.export_threshold and battery_ok:
        if state.pv_since is None:
            state.pv_since = now
        if now - state.pv_since >= cfg.export_duration:
            state.pv_active = True
    else:
        state.pv_since = None
    return state.pv_active


def _auto_mode(state: State, cfg: Config, now: datetime, tz: tzinfo, inp: Inputs, away: bool) -> tuple[Mode, str]:
    if away:
        return Mode.OFF, f"away since {state.away_since.astimezone(tz):%d.%m. %H:%M}"
    if _pv_boost(state, cfg, now, inp):
        return Mode.BOOST, f"PV export {inp.export:.0f} W"
    if cfg.schedule_entity is None:
        return Mode.ECO, "no schedule"
    if inp.schedule is None:
        return Mode.ECO, "schedule unavailable"
    return (Mode.COMFORT, "schedule: comfort") if inp.schedule else (Mode.ECO, "schedule: eco")


def step(state: State, cfg: Config, now: datetime, tz: tzinfo, inp: Inputs) -> Step:
    before = state.to_dict()
    events: list[str] = []
    if state.managed_since is None:
        state.managed_since = now

    returned = False
    if inp.away is True:
        if state.away_since is None:
            state.away_since = now
            events.append("away")
    elif inp.away is False and state.away_since is not None:
        returned = _away_elapsed(state, cfg, now)
        state.away_since = None
        events.append("home")

    if state.request is not None:
        state.request, outcome = advance(state.request, inp.tank, now)
        if outcome is not None:
            _record(state, outcome, events)
    elif state.passive.update(inp.tank, cfg.hygiene_temp, cfg.hygiene_hold, now):
        _record(state, Outcome(PASSIVE, "done", now, inp.tank), events)

    away = away_now(state, cfg, now, inp)
    due = hygiene_due(state, cfg, now)
    # A request overrides every mode, so it must not start behind the back of someone who turned the hot water off.
    if state.request is None and due and not away and state.choice != "off" and inp.tank is not None:
        local_day = now.astimezone(tz).date()
        if returned:
            if begin(state, cfg, HYGIENE, now, inp.tank, tz) is None:
                events.append("hygiene started: back from away")
        elif state.last_attempt_day != local_day and _in_hygiene_window(cfg, now, tz):
            if begin(state, cfg, HYGIENE, now, inp.tank, tz) is None:
                events.append("hygiene started: due")

    if state.choice == "auto":
        mode, reason = _auto_mode(state, cfg, now, tz, inp, away)
    else:
        mode, reason = Mode(state.choice), "set by hand"
        _pv_boost(state, cfg, now, inp)      # keep the timer honest, so auto continues where it should
    if state.request is not None:
        reason = f"{state.request.kind.replace('_', '-')} to {state.request.target:g} °C"
    return Step(
        mode=mode,
        desired=desired(mode, state.settings, state.request),
        reason=reason,
        due=due,
        overdue=hygiene_overdue(state, cfg, now),
        away=away,
        events=tuple(events),
        dirty=state.to_dict() != before,
    )
