"""The writer: only differences, a new value at once, a repeat throttled, a refusal noticed."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from pymodbus.exceptions import ModbusIOException

from custom_components.spirala_heat_pump.reconciler import REJECTED_AFTER, THROTTLE, Reconciler

T0 = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)


class Device:
    def __init__(self):
        self.regs = {40: 1, 52: 10, 20: 58 * 256}
        self.writes = []
        self.fail = False

    async def write(self, address, value):
        if self.fail:
            raise ModbusIOException("no answer")
        self.writes.append((address, value))
        self.regs[address] = value


WANTED = {40: 1, 52: 8, 20: 50 * 256}


async def test_writes_only_the_registers_that_differ():
    device = Device()
    device.regs[40] = 1
    reconciler = Reconciler(device.write)
    assert await reconciler.run(device.regs, WANTED, T0) == [(52, 8), (20, 12800)]
    assert await reconciler.run(device.regs, WANTED, T0 + timedelta(seconds=1)) == []


async def test_a_new_wanted_value_goes_out_at_once_even_right_after_a_write():
    device = Device()
    reconciler = Reconciler(device.write)
    await reconciler.run(device.regs, WANTED, T0)
    changed = {**WANTED, 52: 2}
    assert await reconciler.run(device.regs, changed, T0 + timedelta(seconds=2)) == [(52, 2)]


async def test_a_quick_change_of_mind_is_not_lost_to_a_read_that_predates_the_first_write():
    device = Device()
    reconciler = Reconciler(device.write)
    before = dict(device.regs)                                   # what a poll that started before the write shows
    await reconciler.run(before, {52: 8}, T0)
    assert await reconciler.run(before, {52: 10}, T0 + timedelta(seconds=1)) == [(52, 10)]
    assert device.regs[52] == 10


async def test_a_read_that_predates_our_write_is_not_taken_for_drift(caplog):
    device = Device()
    reconciler = Reconciler(device.write)
    await reconciler.run(device.regs, WANTED, T0)
    stale = {40: 1, 52: 10, 20: 58 * 256}                        # the poll that was already in flight
    assert await reconciler.run(stale, WANTED, T0 + timedelta(seconds=1)) == []
    assert "behind our back" not in caplog.text


async def test_a_change_at_the_panel_is_written_back_once_per_throttle_interval(caplog):
    device = Device()
    reconciler = Reconciler(device.write)
    await reconciler.run(device.regs, WANTED, T0)
    device.regs[20] = 58 * 256                                    # somebody edits the panel
    assert await reconciler.run(device.regs, WANTED, T0 + THROTTLE - timedelta(seconds=1)) == []
    assert await reconciler.run(device.regs, WANTED, T0 + THROTTLE) == [(20, 12800)]
    assert "behind our back" in caplog.text


async def test_a_register_that_never_takes_the_value_is_reported_as_rejected():
    device = Device()

    async def refuse(address, value):                              # accepted on the wire, ignored by the unit
        device.writes.append((address, value))

    reconciler = Reconciler(refuse)
    now = T0
    for _ in range(REJECTED_AFTER + 1):
        await reconciler.run(device.regs, {20: 12800}, now)
        now += THROTTLE
    assert reconciler.rejected == [20]
    device.regs[20] = 12800
    await reconciler.run(device.regs, {20: 12800}, now)
    assert reconciler.rejected == []


async def test_a_failed_write_is_retried_soon_and_does_not_raise():
    device = Device()
    device.fail = True
    reconciler = Reconciler(device.write)
    assert await reconciler.run(device.regs, WANTED, T0) == []
    assert await reconciler.run(device.regs, WANTED, T0 + timedelta(seconds=10)) == []
    device.fail = False
    assert await reconciler.run(device.regs, WANTED, T0 + timedelta(seconds=31)) == [(52, 8), (20, 12800)]


async def test_an_unreadable_register_is_left_alone():
    device = Device()
    reconciler = Reconciler(device.write)
    assert await reconciler.run({}, WANTED, T0) == []
    assert device.writes == []


async def test_force_writes_every_wanted_register_whatever_was_read():
    device = Device()
    reconciler = Reconciler(device.write)
    await reconciler.run(device.regs, WANTED, T0)
    stale = dict(device.regs)                                    # a poll that predates the write shows the values from before
    assert await reconciler.run(stale, WANTED, T0 + timedelta(seconds=5), force=True) == [(40, 1), (52, 8), (20, 12800)]
