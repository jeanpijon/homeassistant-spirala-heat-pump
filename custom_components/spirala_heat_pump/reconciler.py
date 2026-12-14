"""The single writer of the controlled registers.

Level-triggered: every poll it compares what the registers should hold with what they hold and
writes only the difference. One rule then covers start-up, a Modbus outage, a heat-pump reset that
loses a setpoint, a change at the heat pump's panel and a write that did not take.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from pymodbus.exceptions import ModbusException

_LOGGER = logging.getLogger(__name__)

SETTLE = timedelta(seconds=15)           # a poll that is already on its way may still show the value from before our write
THROTTLE = timedelta(minutes=10)         # the value we wrote is not there: someone changed it, or it was refused
RETRY_AFTER_ERROR = timedelta(seconds=30)
REJECTED_AFTER = 3                       # attempts that did not end in a matching register


@dataclass
class _Attempt:
    raw: int
    at: datetime
    ok: bool


class Reconciler:
    def __init__(self, write: Callable[[int, int], Awaitable[None]]) -> None:
        self._write = write
        self._last: dict[int, _Attempt] = {}
        self._failures: dict[int, int] = {}

    @property
    def rejected(self) -> list[int]:
        """Registers that still do not hold what we keep writing."""
        return sorted(addr for addr, n in self._failures.items() if n >= REJECTED_AFTER)

    async def run(
        self, current: Mapping[int, int], wanted: Mapping[int, int], now: datetime, *, force: bool = False
    ) -> list[tuple[int, int]]:
        """Write the registers that differ. A new wanted value goes out at once, a repeat is throttled.

        ``force`` writes every wanted register, whatever was read (for the last write before shutdown).
        """
        written: list[tuple[int, int]] = []
        for addr, raw in wanted.items():
            have = current.get(addr)
            last = self._last.get(addr)
            if not force:
                if have is None:
                    continue                               # not readable right now
                if last is not None and last.ok and now - last.at < SETTLE:
                    have = last.raw                        # the read may predate our write: trust what we wrote
                if have == raw:
                    self._failures.pop(addr, None)
                    continue
                if last is not None and last.raw == raw:
                    if now - last.at < (THROTTLE if last.ok else RETRY_AFTER_ERROR):
                        continue                           # refused or changed behind our back: not on every poll
                    self._failures[addr] = self._failures.get(addr, 0) + 1
                    if last.ok:
                        _LOGGER.warning(
                            "Register %d reads %s, but %s was written at %s: changed behind our back, or refused",
                            addr, have, raw, last.at.isoformat(timespec="seconds"),
                        )
            try:
                await self._write(addr, raw)
            except (ModbusException, OSError, TimeoutError) as exc:
                self._last[addr] = _Attempt(raw, now, False)
                _LOGGER.warning("Writing register %d failed: %s", addr, exc)
                continue
            self._last[addr] = _Attempt(raw, now, True)
            _LOGGER.info("Register %d: %s -> %s", addr, have, raw)
            written.append((addr, raw))
        return written
