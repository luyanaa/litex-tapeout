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

from migen import ClockDomain, ClockDomainsRenamer, Module, Signal  # noqa: E402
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


def test_a_cancel_command_tears_down_the_request():
    dut = _ControlTop()

    def bench():
        yield from _settle(10)
        yield dut.command.eq((1 << 0) | (1 << 3))
        yield dut.strobe.eq(1)
        yield
        yield dut.strobe.eq(0)
        yield from _settle()
        assert (yield dut.ctrl.request.test_mode) == 1
        assert (yield dut.ctrl.request.mode) == MODE_SCAN

        # bit 16 is a cancel and takes precedence over every request bit.
        yield dut.command.eq((1 << 16) | (1 << 0) | (1 << 3))
        yield dut.strobe.eq(1)
        yield
        yield dut.strobe.eq(0)
        yield from _settle()
        assert (yield dut.ctrl.request.test_mode) == 0
        assert (yield dut.ctrl.request.mode) == MODE_IDLE
        assert (yield dut.ctrl.request.scan_session) == 0
        assert (yield dut.ctrl.request.scan_enable) == 0
        assert (yield dut.ctrl.cpu_hold_request) == 0
        assert (yield dut.ctrl.cancel_sticky) == 1

    run_simulation(dut, bench(), clocks={"sys": 10, "jtag": 10})


def test_a_control_word_crosses_as_one_stable_word():
    dut = _ControlTop()

    def bench():
        # The link needs a link-ready handshake before it accepts commands.
        yield from _settle(10)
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
        yield from _settle(10)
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
        yield from _settle(10)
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
        # Capture is a level owned by the ATE; it remains asserted until the
        # host writes a new command.  scan_clk supplies the single pulse.
        assert all(seen_capture[3:]), seen_capture
        assert (yield dut.ctrl.request.capture_request) == 1

    run_simulation(dut, bench(), clocks={"sys": 10, "jtag": 10})


def test_the_tap_register_payload_must_be_sampled_on_its_update_edge():
    """The TAP register, not a synthetic command port, drives the CDC.

    ``JtagDataRegister.update_value`` is itself a register updated on the same
    TCK edge as ``update``.  A CDC that samples it sees the previous command;
    the payload must come from ``shift_value``.  This fixture shifts a real
    command into the register and checks that exactly one Update-DR reaches
    the system-domain request.
    """

    class Top(Module):
        def __init__(self):
            from litex_tapeout.ip.test_access import JtagDataRegister
            self.clock_domains.cd_jtag = ClockDomain()
            self.submodules.reg = ClockDomainsRenamer("jtag")(
                JtagDataRegister(32))
            self.submodules.ctrl = TestControlCDC(
                self.reg.shift_value, self.reg.update)

    dut = Top()

    def bench():
        yield from _settle(10)
        yield dut.reg.shift.eq(0)
        yield dut.reg.update.eq(0)
        yield dut.reg.tdi.eq(0)
        yield
        # TDI is LSB-first: the first bit shifted in ends up at bit 0 after
        # 32 shifts.  Put the request bit on the first shift, then fill the
        # upper bits with zero.
        yield dut.reg.shift.eq(1)
        yield dut.reg.tdi.eq(1)  # bit 0: request session
        yield
        for bit in range(31):
            yield dut.reg.shift.eq(1)
            yield dut.reg.tdi.eq(0)
            yield
        yield dut.reg.shift.eq(0)
        yield
        yield dut.reg.update.eq(1)
        yield
        yield dut.reg.update.eq(0)
        yield from _settle(20)
        assert (yield dut.ctrl.request.test_mode) == 1
        assert (yield dut.ctrl.last_accepted_sequence) == 1
        assert (yield dut.ctrl.busy) == 0

    run_simulation(dut, bench(), clocks={"sys": 10, "jtag": 10})


def test_a_system_reset_does_not_replay_the_previous_command():
    class Top(Module):
        def __init__(self):
            self.clock_domains.cd_sys = ClockDomain()
            self.clock_domains.cd_jtag = ClockDomain()
            self.sys_rst = Signal()
            self.comb += self.cd_sys.rst.eq(self.sys_rst)
            self.command = Signal(32)
            self.strobe = Signal()
            self.submodules.ctrl = TestControlCDC(self.command, self.strobe)

    dut = Top()

    def bench():
        yield dut.sys_rst.eq(0)
        yield from _settle(10)
        yield dut.command.eq((1 << 0) | (1 << 3))
        yield dut.strobe.eq(1)
        yield
        yield dut.strobe.eq(0)
        yield from _settle(15)
        assert (yield dut.ctrl.request.test_mode) == 1
        assert (yield dut.ctrl.last_accepted_sequence) == 1

        # Reset only SYS.  The TAP side keeps its old toggle unless the link
        # protocol clears it; without this reset the SYS side could apply the
        # old destructive command again when the request toggle is observed.
        yield dut.sys_rst.eq(1)
        yield from _settle(8)
        assert (yield dut.ctrl.request.test_mode) == 0
        assert (yield dut.ctrl.link_reset) == 1
        yield dut.sys_rst.eq(0)
        yield from _settle(20)
        assert (yield dut.ctrl.link_ready) == 1
        assert (yield dut.ctrl.request.test_mode) == 0
        assert (yield dut.ctrl.last_accepted_sequence) == 0

        # A fresh command after the reset is accepted exactly once.
        yield dut.command.eq(1 << 0)
        yield dut.strobe.eq(1)
        yield
        yield dut.strobe.eq(0)
        yield from _settle(20)
        assert (yield dut.ctrl.request.test_mode) == 1
        assert (yield dut.ctrl.last_accepted_sequence) == 1

    run_simulation(dut, bench(), clocks={"sys": 10, "jtag": 10})


def test_a_tck_reset_drops_the_link_without_replaying_the_command():
    dut = _ControlTop()

    def bench():
        yield from _settle(10)
        yield dut.command.eq((1 << 0))
        yield dut.strobe.eq(1)
        yield
        yield dut.strobe.eq(0)
        yield from _settle()
        assert (yield dut.ctrl.request.test_mode) == 1

        yield dut.cd_jtag.rst.eq(1)
        yield from _settle(12)
        assert (yield dut.ctrl.link_ready) == 0
        assert (yield dut.ctrl.link_reset) == 1
        assert (yield dut.ctrl.request.test_mode) == 0

        yield dut.cd_jtag.rst.eq(0)
        yield from _settle(20)
        assert (yield dut.ctrl.link_ready) == 1
        assert (yield dut.ctrl.link_reset) == 0
        assert (yield dut.ctrl.request.test_mode) == 0

        # A fresh command after link recovery is accepted exactly once.
        yield dut.command.eq((1 << 0) | (1 << 3))
        yield dut.strobe.eq(1)
        yield
        yield dut.strobe.eq(0)
        yield from _settle()
        assert (yield dut.ctrl.request.test_mode) == 1
        assert (yield dut.ctrl.request.mode) == MODE_SCAN
        assert (yield dut.ctrl.last_accepted_sequence) == 1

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

    # The status mailbox has to work when the two clocks are unrelated, not
    # only when sys and jtag happen to have the same period.
    run_simulation(dut, bench(), clocks={"sys": 10, "jtag": 21})


def test_a_status_change_during_a_transfer_is_sent_after_the_ack():
    class Top(Module):
        def __init__(self):
            self.clock_domains.cd_jtag = ClockDomain()
            self.status = Signal(16)
            self.submodules.stat = TestStatusCDC(self.status)

    dut = Top()

    def bench():
        yield dut.status.eq(1)
        yield from _settle(20)
        assert (yield dut.stat.status_word) == 1
        # Change while the link is transferring BUSY.  The latest value must
        # be retained and transferred after the acknowledgement rather than
        # being cleared by the same edge that sent the old snapshot.
        yield dut.status.eq(2)
        yield from _settle(30)
        assert (yield dut.stat.status_word) == 2

    run_simulation(dut, bench(), clocks={"sys": 10, "jtag": 10})
