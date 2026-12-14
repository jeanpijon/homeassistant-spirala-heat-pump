"""Home Assistant side of the hot-water controller.

Gathers the inputs, runs the pure policy (``dhw_policy.step``) on every poll and on every change of
an input entity, persists the state, lets the reconciler write the registers and raises repair
issues. All decisions are in ``dhw_policy``; nothing here depends on an automation.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import dhw_policy as policy
from .const import DOMAIN
from .coordinator import SpiralaCoordinator
from .dhw import HYGIENE, TOP_UP, Mode, desired, registers
from .reconciler import Reconciler

_LOGGER = logging.getLogger(__name__)

SAVE_DELAY = 30                       # s: a running request changes its record on every poll
SCHEDULE_GRACE = timedelta(minutes=5)  # the helper may load after this integration at start-up


class DhwController:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, coordinator: SpiralaCoordinator) -> None:
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self.cfg = policy.Config.from_options({**entry.data, **entry.options})
        self.state = policy.State()
        self.last: policy.Step | None = None
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.dhw.{entry.entry_id}")
        self._reconciler = Reconciler(coordinator.async_write_register)
        self._lock = asyncio.Lock()
        self._queued = False
        self._listeners: set[Callable[[], None]] = set()
        self._unsubs: list[CALLBACK_TYPE] = []
        self._unsub_stop: CALLBACK_TYPE | None = None
        self._save_pending = False
        self._issues: set[str] = set()
        self._schedule_missing_since: datetime | None = None
        self._fingerprint: Any = None

    # ----- lifecycle --------------------------------------------------------------------------
    async def async_start(self) -> None:
        self.state = policy.State.from_dict(await self._store.async_load())
        for key in ("dhw_hygiene_overdue", "dhw_write_rejected", "dhw_schedule_unavailable"):
            ir.async_delete_issue(self.hass, DOMAIN, self._issue_id(key))     # the conditions raise them again
        self._unsubs.append(self.coordinator.async_add_listener(self._request_step))
        entities = self.cfg.input_entities()
        if entities:
            self._unsubs.append(async_track_state_change_event(self.hass, entities, self._request_step))
        self._unsub_stop = self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._async_on_stop)
        self._request_step()

    async def async_stop(self) -> None:
        while self._unsubs:
            self._unsubs.pop()()
        if self._unsub_stop is not None:        # a fired one-time listener must not be removed again
            self._unsub_stop()
            self._unsub_stop = None
        await self._save_now()

    async def _async_on_stop(self, _event: Any) -> None:
        """Home Assistant is stopping cleanly: end a charge or a boost, so nothing stays raised."""
        self._unsub_stop = None
        async with self._lock:
            raised = self.state.request is not None or (self.last is not None and self.last.mode is Mode.BOOST)
            self.state.request = None
            self.state.pv_active = False
            self.state.pv_since = None
            if raised and self.coordinator.last_update_success and self.coordinator.data:
                wanted = registers(desired(Mode.ECO, self.state.settings, None))
                await self._reconciler.run(self.coordinator.data, wanted, dt_util.utcnow(), force=True)
            await self._save_now()

    # ----- persistence ------------------------------------------------------------------------
    def _save_soon(self, delay: float) -> None:
        """One delayed write at a time: a running request changes the record on every poll, and a store
        that is pushed back by every change would not write until the request is over."""
        if not self._save_pending:
            self._save_pending = True
            self._store.async_delay_save(self._data_to_save, delay)

    def _data_to_save(self) -> dict[str, Any]:
        self._save_pending = False
        return self.state.to_dict()

    async def _save_now(self) -> None:
        self._save_pending = False
        await self._store.async_save(self.state.to_dict())

    # ----- steps ------------------------------------------------------------------------------
    @callback
    def _request_step(self, _event: Any = None) -> None:
        if self._queued:
            return
        self._queued = True
        self.entry.async_create_background_task(self.hass, self.async_step(), f"{DOMAIN} dhw step")

    async def async_step(self) -> None:
        async with self._lock:
            self._queued = False
            await self._step()

    async def _step(self) -> None:
        now = dt_util.utcnow()
        inp = self._inputs()
        result = policy.step(self.state, self.cfg, now, dt_util.get_default_time_zone(), inp)
        self.last = result
        for event in result.events:
            _LOGGER.info("Hot water: %s", event)
        if result.dirty:
            self._save_soon(SAVE_DELAY)
        if self.coordinator.last_update_success and self.coordinator.data:
            written = await self._reconciler.run(self.coordinator.data, registers(result.desired), now)
            if written:
                await self.coordinator.async_request_refresh()
        self._update_issues(result, inp, now)
        self._notify(result)

    async def _command(self, change: Callable[[], str | None]) -> None:
        """Apply a change from an entity under the lock, then step at once."""
        async with self._lock:
            refused = change()
            await self._step()
        if refused:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="dhw_not_started",
                translation_placeholders={"reason": refused},
            )

    # ----- inputs -----------------------------------------------------------------------------
    def _read(self, entity_id: str | None) -> str | None:
        if not entity_id:
            return None
        st = self.hass.states.get(entity_id)
        if st is None or st.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        return st.state

    def _number(self, entity_id: str | None) -> float | None:
        value = self._read(entity_id)
        try:
            return float(value) if value is not None else None
        except ValueError:
            return None

    def _tank(self) -> float | None:
        """The tank temperature, or None. Sensor faults read as about 200 °C, so they are not trusted."""
        if not (self.coordinator.last_update_success and self.coordinator.data):
            return None
        temp = self.coordinator.data.get("dhw_tank_temp")
        return temp if temp is not None and 0 < temp < 100 else None

    def _inputs(self) -> policy.Inputs:
        schedule = self._read(self.cfg.schedule_entity)
        away = self._read(self.cfg.away_entity)
        return policy.Inputs(
            tank=self._tank(),
            schedule=None if schedule is None else schedule == STATE_ON,
            away=None if away is None else away in self.cfg.away_states,
            export=self._number(self.cfg.export_entity),
            battery=self._number(self.cfg.battery_entity),
        )

    # ----- commands from the entities ---------------------------------------------------------
    async def async_set_choice(self, choice: str) -> None:
        def change() -> None:
            self.state.choice = choice
            self._save_soon(2)
        await self._command(change)

    async def async_set_setting(self, key: str, value: float) -> None:
        def change() -> None:
            self.state.settings = replace(self.state.settings, **{key: value}).sanitized()
            self._save_soon(2)
        await self._command(change)

    async def async_top_up(self) -> None:
        await self._command(lambda: policy.begin(
            self.state, self.cfg, TOP_UP, dt_util.utcnow(), self._tank(), dt_util.get_default_time_zone()))

    async def async_start_hygiene(self) -> None:
        def change() -> str | None:
            now = dt_util.utcnow()
            if not policy.hygiene_due(self.state, self.cfg, now):
                _LOGGER.info("Hot water: hygiene started by hand, earlier than due")
            return policy.begin(self.state, self.cfg, HYGIENE, now, self._tank(), dt_util.get_default_time_zone())
        await self._command(change)

    # ----- entities ---------------------------------------------------------------------------
    @callback
    def add_listener(self, update: Callable[[], None]) -> CALLBACK_TYPE:
        self._listeners.add(update)
        return lambda: self._listeners.discard(update)

    def _notify(self, result: policy.Step) -> None:
        s = self.state
        fingerprint = (
            result.mode, result.reason, result.due, s.choice, s.settings,
            s.request.kind if s.request else None, s.last_outcome,
        )
        if fingerprint == self._fingerprint:
            return
        self._fingerprint = fingerprint
        for update in list(self._listeners):
            update()

    def diagnostics(self) -> dict[str, Any]:
        return {"state": self.state.to_dict(), "config": repr(self.cfg),
                "mode": self.last.mode.value if self.last else None, "reason": self.last.reason if self.last else None}

    # ----- repair issues ----------------------------------------------------------------------
    def _issue_id(self, key: str) -> str:
        return f"{key}_{self.entry.entry_id}"

    def _set_issue(self, key: str, active: bool, placeholders: dict[str, str] | None = None) -> None:
        if active and key not in self._issues:
            self._issues.add(key)
            ir.async_create_issue(
                self.hass, DOMAIN, self._issue_id(key), is_fixable=False, severity=ir.IssueSeverity.WARNING,
                translation_key=key, translation_placeholders=placeholders or {},
            )
        elif not active and key in self._issues:
            self._issues.discard(key)
            ir.async_delete_issue(self.hass, DOMAIN, self._issue_id(key))

    def _update_issues(self, result: policy.Step, inp: policy.Inputs, now: datetime) -> None:
        self._set_issue("dhw_hygiene_overdue", result.overdue)
        rejected = self._reconciler.rejected
        self._set_issue("dhw_write_rejected", bool(rejected), {"registers": ", ".join(map(str, rejected))})
        missing = self.cfg.schedule_entity is not None and inp.schedule is None
        if not missing:
            self._schedule_missing_since = None
        elif self._schedule_missing_since is None:
            self._schedule_missing_since = now
        gone = missing and self._schedule_missing_since is not None and now - self._schedule_missing_since >= SCHEDULE_GRACE
        self._set_issue("dhw_schedule_unavailable", gone, {"entity": self.cfg.schedule_entity or ""})
