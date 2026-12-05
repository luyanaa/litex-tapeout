"""Tests for the test-mode policy layer and the JTAG DR plumbing.

These are deliberately migen simulations, not SoC netlist greps: the failure
modes are "the CPU is held by the wrong term", "two owners are enabled at the
same time", "a disabled loader still drives CYC", and "TDO comes from the wrong
DR".  Those are protocol properties and have to be exercised cycle by cycle.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from migen import Module, Signal  # noqa: E402
from migen.sim import run_simulation  # noqa: E402
from litex.gen.fhdl import verilog  # noqa: E402

from litex_tapeout.ip.loader import FRAME_SYNC, CMD_WRITE  # noqa: E402
from litex_tapeout.ip.test_access import (  # noqa: E402
    AnalogTestAccess,
    JtagDRRouter,
    JtagDataRegister,
    JtagInstructionRegister,
    LoaderAccess,
    MODE_ANALOG,
    MODE_IDLE,
    MODE_LOADER,
    MODE_MBIST,
    MODE_SCAN,
    ScanClockControl,
    TestModeController,
    TestRequest,
    TestStatus,
    TestStatusCSR,
)


def _step(dut, cycles=2):
    for _ in range(cycles):
        yield


def _enter_active(dut):
    # IDLE -> QUIESCE -> ACQUIRE -> ACTIVE
    yield from _step(dut, 5)


def test_the_cpu_hold_does_not_include_scan_reset():
    dut = TestModeController(with_loader=False)

    def bench():
        yield dut.request.test_mode.eq(1)
        yield dut.request.mode.eq(MODE_SCAN)
        yield dut.request.scan_session.eq(1)
        yield dut.request.scan_enable.eq(1)
        yield dut.request.scan_clock_enable.eq(1)
        yield dut.request.scan_reset.eq(1)
        yield dut.scan_clk_in.eq(1)
        yield from _enter_active(dut)
        assert (yield dut.cpu_hold) == 1
        assert (yield dut.scan_reset) == 1
        assert (yield dut.scan_enable) == 1
        assert (yield dut.scan_clk) == 1
        assert (yield dut.scan_clock_enable) == 1

        # Releasing the scan reset must not release the CPU, and releasing the
        # CPU must also release the scan reset.
        yield dut.request.scan_reset.eq(0)
        yield
        assert (yield dut.cpu_hold) == 1
        assert (yield dut.scan_reset) == 0

        yield dut.request.test_mode.eq(0)
        # The scan session is still selected on this cycle, so ownership is
        # held even though the transport dropped test_mode.  Release the
        # session explicitly to let the controller drain.
        yield
        assert (yield dut.cpu_hold) == 1
        assert (yield dut.test_mode) == 1
        yield dut.request.scan_session.eq(0)
        yield dut.request.scan_enable.eq(0)
        yield dut.request.scan_clock_enable.eq(0)
        yield from _step(dut, 5)
        assert (yield dut.cpu_hold) == 0
        assert (yield dut.scan_reset) == 0
        assert (yield dut.scan_enable) == 0
        assert (yield dut.scan_clk) == 0

    run_simulation(dut, bench())


def test_an_independent_cpu_hold_request_is_not_a_test_session():
    dut = TestModeController(with_loader=False)

    def bench():
        yield dut.request.test_mode.eq(0)
        yield dut.cpu_hold_request.eq(1)
        yield
        assert (yield dut.cpu_hold) == 1
        assert (yield dut.test_mode) == 0
        assert (yield dut.scan_reset) == 0
        assert (yield dut.scan_enable) == 0

        yield dut.cpu_hold_request.eq(0)
        yield
        assert (yield dut.cpu_hold) == 0

    run_simulation(dut, bench())


def test_a_one_cycle_mbist_start_is_latched_until_active():
    dut = TestModeController(with_loader=False)

    def bench():
        # The JTAG transport presents mbist_start for one sys cycle.  It must
        # survive QUIESCE/ACQUIRE and produce exactly one start pulse.
        yield dut.request.test_mode.eq(1)
        yield dut.request.mode.eq(MODE_MBIST)
        yield dut.request.mbist_start.eq(1)
        yield
        yield dut.request.mbist_start.eq(0)
        pulses = 0
        for _ in range(14):
            yield
            if (yield dut.mbist_start):
                pulses += 1
        assert pulses == 1, f"expected one latched MBIST start, got {pulses}"
        assert (yield dut.mbist_session) == 1
        assert (yield dut.mbist_run) == 1

    run_simulation(dut, bench(), clocks={"sys": 10})


def test_a_conflicting_request_enables_nobody():
    dut = TestModeController(with_loader=True)

    def bench():
        # Scan mode with an MBIST command is the exact "two owners" case.
        yield dut.request.test_mode.eq(1)
        yield dut.request.mode.eq(MODE_SCAN)
        yield dut.request.scan_session.eq(1)
        yield dut.request.scan_enable.eq(1)
        yield dut.request.mbist_start.eq(1)
        yield from _enter_active(dut)
        assert (yield dut.conflict) == 1
        assert (yield dut.mbist_start) == 0
        assert (yield dut.loader.flush) == 1
        assert (yield dut.cpu_hold) == 1, "test mode must still hold the CPU"

        # A valid scan request is not a conflict.
        yield dut.request.mbist_start.eq(0)
        yield
        assert (yield dut.conflict) == 0
        assert (yield dut.scan_enable) == 1

        # A loader enable outside loader mode is another conflict.
        yield dut.request.mode.eq(MODE_MBIST)
        yield dut.request.scan_enable.eq(0)
        yield dut.request.loader_enable.eq(1)
        yield
        assert (yield dut.conflict) == 1
        assert (yield dut.loader.flush) == 1

    run_simulation(dut, bench())


def test_mbist_session_and_start_are_separate():
    dut = TestModeController(with_loader=False)

    def bench():
        yield dut.request.test_mode.eq(1)
        yield dut.request.mode.eq(MODE_MBIST)
        yield dut.request.mbist_start.eq(1)
        yield from _enter_active(dut)
        assert (yield dut.cpu_hold) == 1
        assert (yield dut.mbist_session) == 1
        assert (yield dut.mbist_start) == 1

        # The start command can be deasserted without ending the test session.
        yield dut.request.mbist_start.eq(0)
        yield
        assert (yield dut.cpu_hold) == 1
        assert (yield dut.mbist_session) == 1
        assert (yield dut.mbist_start) == 0

        # Loading or scanning also keeps the session, but cannot start MBIST.
        yield dut.request.mode.eq(MODE_SCAN)
        yield dut.request.scan_session.eq(1)
        yield dut.request.scan_enable.eq(1)
        yield
        assert (yield dut.mbist_session) == 1
        assert (yield dut.mbist_start) == 0

    run_simulation(dut, bench())


def test_a_scan_capture_pulse_survives_sce_low_but_a_loader_does_not():
    dut = TestModeController(with_loader=True)

    def bench():
        yield dut.request.test_mode.eq(1)
        yield dut.request.mode.eq(MODE_SCAN)
        yield dut.request.scan_session.eq(1)
        yield dut.request.scan_enable.eq(1)
        yield dut.request.scan_clock_enable.eq(1)
        yield dut.scan_clk_in.eq(1)
        yield from _enter_active(dut)
        assert (yield dut.scan_clk) == 1
        assert (yield dut.scan_session) == 1

        # Capture: session is still owned, SCE and chain shift enable are low,
        # but the capture request is allowed to issue one clock pulse.
        yield dut.request.scan_enable.eq(0)
        yield dut.request.scan_clock_enable.eq(0)
        yield dut.request.capture_request.eq(1)
        yield
        assert (yield dut.scan_clk) == 1
        assert (yield dut.scan_clock_enable) == 1
        assert (yield dut.scan_session) == 1

        # A stale loader request must not steal the design during capture.
        yield dut.request.loader_enable.eq(1)
        yield
        assert (yield dut.conflict) == 1
        assert (yield dut.scan_clk) == 0
        assert (yield dut.scan_clock_enable) == 0
        assert (yield dut.loader.flush) == 1

        yield dut.request.loader_enable.eq(0)
        yield dut.request.capture_request.eq(0)
        yield
        assert (yield dut.conflict) == 0
        assert (yield dut.scan_clk) == 0
        assert (yield dut.scan_session) == 1

    run_simulation(dut, bench())


def test_a_conflicting_scan_request_cannot_run_the_scan_clock():
    dut = TestModeController(with_loader=True)

    def bench():
        yield dut.request.test_mode.eq(1)
        yield dut.request.mode.eq(MODE_SCAN)
        yield dut.request.scan_session.eq(1)
        yield dut.request.scan_enable.eq(1)
        yield dut.request.scan_clock_enable.eq(1)
        yield dut.request.loader_enable.eq(1)
        yield dut.scan_clk_in.eq(1)
        yield from _enter_active(dut)
        assert (yield dut.conflict) == 1
        assert (yield dut.scan_session) == 0
        assert (yield dut.scan_enable) == 0
        assert (yield dut.scan_clock_enable) == 0
        assert (yield dut.scan_clk) == 0
        assert (yield dut.loader.flush) == 1

    run_simulation(dut, bench())


def test_a_mbist_run_holds_ownership_after_the_start_pulse():
    dut = TestModeController(with_loader=True)

    def bench():
        yield dut.request.test_mode.eq(1)
        yield dut.request.mode.eq(MODE_MBIST)
        yield dut.request.mbist_start.eq(1)
        yield dut.mbist_busy.eq(0)
        yield from _enter_active(dut)
        assert (yield dut.status.mode) == MODE_MBIST

        # The direct-pad start pulse is gone, but the March engine is still
        # busy.  A new loader mode request must not steal the SoC.
        yield dut.request.mbist_start.eq(0)
        yield dut.mbist_busy.eq(1)
        yield dut.request.mode.eq(MODE_LOADER)
        yield
        assert (yield dut.status.mode) == MODE_MBIST
        assert (yield dut.mbist_session) == 1
        assert (yield dut.loader.flush) == 1

        # Drain is complete: the next owner can be granted.
        yield dut.mbist_busy.eq(0)
        yield dut.mbist_done.eq(1)
        yield dut.request.loader_enable.eq(1)
        yield from _step(dut, 7)
        assert (yield dut.status.mode) == MODE_LOADER
        assert (yield dut.loader.flush) == 0

    run_simulation(dut, bench())


def test_a_test_session_is_held_until_the_owner_drains():
    dut = TestModeController(with_loader=False)

    def bench():
        yield dut.request.test_mode.eq(1)
        yield dut.request.mode.eq(MODE_MBIST)
        yield dut.request.mbist_start.eq(1)
        yield from _enter_active(dut)
        assert (yield dut.test_mode) == 1
        assert (yield dut.mbist_session) == 1

        # The transport drops test_mode while the March engine is still
        # running.  The CPU must stay held and ownership must stay MBIST.
        yield dut.request.test_mode.eq(0)
        yield dut.request.mbist_start.eq(0)
        yield dut.mbist_busy.eq(1)
        yield
        yield
        assert (yield dut.test_mode) == 1
        assert (yield dut.cpu_hold) == 1
        assert (yield dut.status.mode) == MODE_MBIST

        # DRAIN: the engine reports completion; only then does the session
        # release.
        yield dut.mbist_busy.eq(0)
        yield dut.mbist_done.eq(1)
        yield
        yield
        assert (yield dut.mbist_done) == 1
        yield from _step(dut, 5)
        assert (yield dut.test_mode) == 0
        assert (yield dut.cpu_hold) == 0

    run_simulation(dut, bench())


def test_the_controller_waits_for_bus_quiesce_and_sram_grant():
    quiesce = Signal(reset=0)
    grant = Signal(reset=0)
    dut = TestModeController(with_loader=False,
                             quiesce_ack=quiesce,
                             mbist_grant=grant)

    def bench():
        yield dut.request.test_mode.eq(1)
        yield dut.request.mode.eq(MODE_MBIST)
        yield dut.request.mbist_start.eq(1)
        yield from _step(dut, 6)
        # QUIESCE must not hand the array over while a functional transaction
        # can still be accepted, and ACQUIRE must not enter ACTIVE before the
        # SRAM wrapper has granted the BIST port.
        assert (yield dut.mbist_acquire) == 1
        assert (yield dut.mbist_start) == 0
        assert (yield dut.scan_clk) == 0
        yield quiesce.eq(1)
        yield from _step(dut, 2)
        assert (yield dut.mbist_start) == 0
        yield grant.eq(1)
        yield from _step(dut, 3)
        assert (yield dut.mbist_start) == 1

    run_simulation(dut, bench())


def test_a_low_restore_ack_keeps_the_session_held_after_drain():
    restore = Signal(reset=0)
    dut = TestModeController(with_loader=False, restore_ack=restore)

    def bench():
        yield dut.request.test_mode.eq(1)
        yield dut.request.mode.eq(MODE_SCAN)
        yield dut.request.scan_session.eq(1)
        yield from _enter_active(dut)
        yield dut.request.test_mode.eq(0)
        yield dut.request.scan_session.eq(0)
        yield from _step(dut, 8)
        # DRAIN has completed, but RESTORE has not been acknowledged by the
        # memory/clock-mux side, so the CPU must stay held.
        assert (yield dut.test_mode) == 1
        assert (yield dut.session_active) == 1
        yield restore.eq(1)
        yield from _step(dut, 3)
        assert (yield dut.test_mode) == 0
        assert (yield dut.session_active) == 0

    run_simulation(dut, bench())


def test_scan_clock_reset_and_enable_are_off_when_mbist_owns_the_design():
    dut = TestModeController(with_loader=False)

    def bench():
        yield dut.request.test_mode.eq(1)
        yield dut.request.mode.eq(MODE_MBIST)
        yield dut.request.mbist_start.eq(1)
        yield dut.request.scan_clock_enable.eq(1)
        yield dut.request.scan_reset.eq(1)
        yield dut.request.scan_enable.eq(1)
        yield dut.scan_clk_in.eq(1)
        yield from _enter_active(dut)
        assert (yield dut.conflict) == 1, \
            "scan enables in MBIST mode must be rejected"
        assert (yield dut.scan_clk) == 0
        assert (yield dut.scan_clock_enable) == 0
        assert (yield dut.scan_enable) == 0
        assert (yield dut.scan_reset) == 0
        assert (yield dut.mbist_start) == 0

        # Drop the scan enables: the MBIST owner can now start, and the
        # scan clock stays off because the owner is still MBIST.
        yield dut.request.scan_clock_enable.eq(0)
        yield dut.request.scan_reset.eq(0)
        yield dut.request.scan_enable.eq(0)
        yield from _step(dut, 2)
        assert (yield dut.conflict) == 0
        assert (yield dut.mbist_start) == 1
        assert (yield dut.scan_clk) == 0
        assert (yield dut.scan_reset) == 0

    run_simulation(dut, bench())


def test_the_status_csr_latches_the_one_cycle_outcome_strobes():
    status = TestStatus()
    dut = TestStatusCSR(status)

    def bench():
        yield status.test_mode.eq(1)
        yield status.mode.eq(MODE_MBIST)
        yield status.mbist_busy.eq(1)
        yield status.mbist_done.eq(1)
        yield
        yield
        value = (yield dut._status.status)
        assert value & (1 << 12), f"done sticky bit missing: {value:#06x}"
        assert value & (1 << 4), f"live busy bit missing: {value:#06x}"
        assert ((value >> 9) & 0x7) == MODE_MBIST

        yield status.mbist_done.eq(0)
        yield status.mbist_busy.eq(0)
        yield
        yield
        value = (yield dut._status.status)
        assert value & (1 << 12), "done sticky bit must survive the strobe"
        assert not (value & (1 << 4)), "busy must remain live"

        yield status.mbist_failed.eq(1)
        yield
        yield
        value = (yield dut._status.status)
        assert value & (1 << 13), f"failed sticky bit missing: {value:#06x}"

    run_simulation(dut, bench())


def test_the_optional_ihp_icg_elaborates_to_the_library_cell():
    dut = ScanClockControl(use_icg=True)
    output = verilog.convert(
        dut,
        ios={dut.scan_clk_in, dut.test_mode, dut.scan_enable,
             dut.scan_reset, dut.scan_clock_enable, dut.scan_clk,
             dut.scan_enable_out, dut.scan_reset_out},
        name="scan_clock_icg_probe",
    )
    source = output.main_source
    assert "sg13cmos5l_slgcp_1" in source, source
    assert "i_SCE" not in source or "1'd0" in source


def test_the_loader_is_flushed_when_it_is_not_granted():
    dut = LoaderAccess()

    def bench():
        yield dut.enable.eq(0)
        yield dut.source.valid.eq(1)
        yield dut.source.data.eq(FRAME_SYNC)
        yield
        assert (yield dut.flush) == 1
        assert (yield dut.bus.cyc) == 0
        assert (yield dut.bus.stb) == 0

        yield dut.enable.eq(1)
        yield dut.source.data.eq(CMD_WRITE)
        yield
        assert (yield dut.flush) == 0

    run_simulation(dut, bench())


def test_analog_access_is_zero_outside_test_mode():
    dut = AnalogTestAccess()

    def bench():
        yield dut.enable.eq(1)
        yield dut.select.eq(0b1010)
        yield
        assert (yield dut.analog_enable) == 0
        assert (yield dut.analog_select) == 0

        yield dut.test_mode.eq(1)
        yield
        assert (yield dut.analog_enable) == 1
        assert (yield dut.analog_select) == 0b1010

        yield dut.enable.eq(0)
        yield
        assert (yield dut.analog_enable) == 0
        assert (yield dut.analog_select) == 0

    run_simulation(dut, bench())


class _JtagDut(Module):
    def __init__(self):
        self.instruction = Signal(4)
        self.reg = JtagDataRegister(8)
        self.router = JtagDRRouter(self.instruction, {1: self.reg})
        self.submodules += self.router


def test_jtag_router_captures_shifts_and_updates_the_selected_dr():
    dut = _JtagDut()

    def bench():
        yield dut.reg.capture_value.eq(0xA5)
        yield dut.instruction.eq(1)
        yield dut.router.capture.eq(1)
        yield
        yield dut.router.capture.eq(0)
        yield
        assert (yield dut.reg.shift_value) == 0xA5
        assert (yield dut.router.tdo) == 1  # LSB of 0xA5

        yield dut.router.tdi.eq(1)
        yield dut.router.shift.eq(1)
        yield
        yield dut.router.shift.eq(0)
        yield
        assert (yield dut.reg.shift_value) == 0xD2  # 0xA5 >> 1 with TDI at bit 7

        yield dut.router.update.eq(1)
        yield
        yield dut.router.update.eq(0)
        yield
        assert (yield dut.reg.update_value) == 0xD2

        # An unknown instruction falls back to bypass: TDI on TDO and no
        # update pulse to the selected DR.
        yield dut.instruction.eq(7)
        yield dut.router.update.eq(1)
        yield
        assert (yield dut.router.tdo) == 1

    run_simulation(dut, bench())


def test_instruction_register_shifts_lsb_first_and_only_updates_on_update():
    dut = JtagInstructionRegister(width=4)

    def bench():
        yield dut.shift.eq(1)
        for bit in (1, 0, 1, 0):
            yield dut.tdi.eq(bit)
            yield
        yield dut.shift.eq(0)
        yield
        yield dut.update.eq(1)
        yield
        yield
        # The IR reset value is 1 (IDCODE), so the first bit sent after reset
        # is the reset LSB; the LSB-first sequence 1,0,1,0 becomes 0b0101.
        assert (yield dut.instruction) == 0b0101
        yield dut.update.eq(0)
        yield

        # An unselected shift does not change the instruction; reset does.
        yield dut.shift.eq(1)
        yield dut.tdi.eq(1)
        yield
        yield dut.shift.eq(0)
        yield
        assert (yield dut.instruction) == 0b0101
        yield dut.reset.eq(1)
        yield
        yield
        yield dut.reset.eq(0)
        yield
        assert (yield dut.instruction) == 1
        assert (yield dut.tdo) == 1

    run_simulation(dut, bench())
