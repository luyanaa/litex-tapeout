"""Cycle-level tests for the JTAG command and status CDC.

These are the properties the TAP-to-policy bridge must keep:

* a command is one stable word, not a per-bit 2FF of a changing bus;
* a second command while the first is outstanding is rejected;
* release clears the session, the CPU hold request and all owners;
* status is a held snapshot in the TCK domain, not a live multi-bit bus.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from migen import ClockDomain, Module, Signal  # noqa: E402
from migen.sim import run_simulation  # noqa: E402

from litex_tapeout.ip.test_access import (  # noqa: E402
    MODE_IDLE,
    MODE_SCAN,
    TestControlCDC,
    TestStatusCDC,
)


def _settle(cycles=20):
    for _ in range(cycles):
        yield


class _ControlTop(Module):
    def __init__(self):
        self.clock_domains.cd_jtag = ClockDomain()
        self.command = Signal(32)
        self.strobe = Signal()
        self.submodules.ctrl = TestControlCDC(self.command, self.strobe)


def test_a_control_word_crosses_as_one_stable_word():
    dut = _ControlTop()

    def bench():
        # bit 0: session, bit 2: CPU hold, bit 3: internal scan.
        yield dut.command.eq((1 << 0) | (1 << 2) | (1 << 3))
        yield dut.strobe.eq(1)
        yield
        yield dut.strobe.eq(0)
        yield from _settle()
        assert (yield dut.ctrl.request.test_mode) == 1
        assert (yield dut.ctrl.request.mode) == MODE_SCAN
        assert (yield dut.ctrl.request.scan_session) == 1
        assert (yield dut.ctrl.request.scan_enable) == 1
        assert (yield dut.ctrl.request.scan_clock_enable) == 1
        assert (yield dut.ctrl.cpu_hold_request) == 1
        assert (yield dut.ctrl.busy) == 0

    run_simulation(dut, bench(), clocks={"sys": 10, "jtag": 10})


def test_a_second_command_while_busy_is_rejected_and_release_clears():
    dut = _ControlTop()

    def bench():
        yield dut.command.eq((1 << 0) | (1 << 3))
        yield dut.strobe.eq(1)
        yield
        # The first command is still in flight.  A release word must not
        # overwrite the held payload or change the request.
        yield dut.command.eq((1 << 1))
        yield
        yield dut.strobe.eq(0)
        yield from _settle()
        assert (yield dut.ctrl.request.test_mode) == 1
        assert (yield dut.ctrl.request.mode) == MODE_SCAN
        assert (yield dut.ctrl.busy) == 0

        # Now the link is idle, so the release is accepted.
        yield dut.strobe.eq(1)
        yield
        yield dut.strobe.eq(0)
        yield from _settle()
        assert (yield dut.ctrl.request.test_mode) == 0
        assert (yield dut.ctrl.request.mode) == MODE_IDLE
        assert (yield dut.ctrl.request.scan_enable) == 0
        assert (yield dut.ctrl.cpu_hold_request) == 0

    run_simulation(dut, bench(), clocks={"sys": 10, "jtag": 10})


def test_a_scan_capture_word_keeps_the_scan_session():
    dut = _ControlTop()

    def bench():
        # bit 0 session, bit 3 scan session, bit 13 capture request.
        yield dut.command.eq((1 << 0) | (1 << 3) | (1 << 13))
        yield dut.strobe.eq(1)
        yield
        yield dut.strobe.eq(0)
        seen_capture = []
        for _ in range(20):
            yield
            seen_capture.append((yield dut.ctrl.request.capture_request))
        assert (yield dut.ctrl.request.test_mode) == 1
        assert (yield dut.ctrl.request.mode) == MODE_SCAN
        assert (yield dut.ctrl.request.scan_session) == 1
        assert (yield dut.ctrl.request.scan_enable) == 0
        assert (yield dut.ctrl.request.scan_clock_enable) == 0
        assert sum(seen_capture) == 1, seen_capture

    run_simulation(dut, bench(), clocks={"sys": 10, "jtag": 10})


def test_status_is_a_held_snapshot_in_the_tck_domain():
    class Top(Module):
        def __init__(self):
            self.clock_domains.cd_jtag = ClockDomain()
            self.status = Signal(16)
            self.submodules.stat = TestStatusCDC(self.status)

    dut = Top()

    def bench():
        yield dut.status.eq(0x1234)
        yield from _settle(30)
        assert (yield dut.stat.status_word) == 0x1234
        yield dut.status.eq(0xabcd)
        yield from _settle(30)
        assert (yield dut.stat.status_word) == 0xabcd

    run_simulation(dut, bench(), clocks={"sys": 10, "jtag": 10})
