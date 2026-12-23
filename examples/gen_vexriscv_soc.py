#!/usr/bin/env python3
"""Generate a minimal VexRiscv LiteX SoC for the IHP SG13CMOS5L ASIC flow.

No software image is built here: Linux-on-LiteX-VexRISCV boot and the RISC-V
toolchain are a separate phase.  The SoC still contains the real VexRiscv
core, UART, timer, CSR bridge, and two 1024x32 IHP SRAM macros, which is enough
to exercise RTL synthesis, macro integration, place-and-route, and the
signoff checks.
"""

import os
import sys
from functools import reduce
from operator import or_
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from migen import Cat, ClockDomain, Constant, If, Mux, Signal
from migen.fhdl.decorators import ClockDomainsRenamer
from migen.genlib.resetsync import AsyncResetSynchronizer
from migen.fhdl.bitcontainer import log2_int
from litex import get_data_mod
from litex.build.generic_platform import Pins, Subsignal
from litex.soc.integration.soc import SoCCore, SoCRegion
from litex.soc.cores.cpu.vexriscv.core import CPU_VARIANTS
from litex.soc.cores.uart import RS232PHY

from litex_tapeout.build import ASICPlatform
from litex_tapeout.ip.asic_dft import (
    ASICDftEndpoint,
    ASICJTAGTAP,
    add_asic_jtagbone,
    MODE_IDLE,
    MODE_LOADER,
    MODE_MBIST,
    MODE_SCAN,
    TestModeController,
    TestRequest,
    TestStatusCSR,
)
from litex_tapeout.ip.test_access import TestControlCDC, TestStatusCDC
from litex_tapeout.ip.clocking import (
    ActivityHold, IntegratedClockGate, uart_wake_window,
    blackbox_verilog as clocking_blackbox_verilog)
from litex_tapeout.ip.ihp_sram import WishboneSRAM, blackbox_verilog
from litex_tapeout.ip.sky130_sram import (
    Sky130WishboneSRAM,
    blackbox_verilog as sky130_sram_blackbox_verilog)
from litex_tapeout.ip.gf180_sram import (
    Gf180WishboneSRAM,
    blackbox_verilog as gf180_sram_blackbox_verilog)
from litex_tapeout.ip.mbist import MbistCSR
from litex_tapeout.pdk import DEFAULT_PROCESS


VARIANT = "minimal"

#: System clock and console baud rate.  Both feed the clock-gating wake window,
#: which has to be at least one UART frame long (``uart_wake_window``).
SYS_CLK_FREQ = int(50e6)
UART_BAUDRATE = 115200


#: Test-clock period, in ns, used as a first-pass constraint only.
#:
#: A March run is paced by the tester, not by the system PLL: the real number
#: comes from the ATE/JTAG interface contract, and a slower clock costs test time
#: while a faster one costs shift-power and IR drop.  25 MHz is a placeholder that
#: makes the domain real enough to constrain and to time.
BIST_CLOCK_PERIOD_NS = 40

#: Arrival budget for the quasi-static MBIST result snapshot into the sys
#: domain.  The snapshot is copied only after ``run_done`` has crossed a 2-FF
#: synchroniser, so the real requirement on that bus is bit-to-bit skew.  A
#: 2 ns combinational budget cannot cover the fail/error reduction cone (4.9 ns
#: after CTS) and is not a protocol requirement; 15 ns still guarantees the
#: bus settles inside one 20 ns sys period before the snapshot registers load.
BIST_TO_SYS_MAX_DELAY_NS = 15.0

#: Design-wide transition (slew) limit, in ns.  It has to be in the SDC: the
#: flow's ``MAX_TRANSITION_CONSTRAINT`` is only applied by LibreLane's fallback
#: SDC, and this design supplies its own, so the variable alone is inert.
#: Without a limit the resizer works to the Liberty maximum, which for
#: sg13cmos5l is the slowest index of its own delay tables (2.5074 ns).
#: The consequence is not cosmetic.  A shared-bus select net driven from one
#: arbiter flop fanned out across the die came back from repair design as a
#: 24-deep chain of sg13cmos5l_buf_1 repeaters, ~0.46 ns each at the slow
#: corner, and the path needed 23.2 ns in a 20 ns period with slews up to
#: 2.09 ns.  0.5 ns is 2.5 % of the 20 ns sys period and stays inside the
#: 0.0186-2.5074 ns index range the delay tables actually characterise.
#: ``flow/ihp130/vexriscv/config.yaml`` must carry the same number for the
#: chip-level STA script; ``tests/test_vexriscv_soc.py`` compares the two.
#:
#: ``LITEX_TAPEOUT_MAX_TRANSITION_NS`` overrides it for a transition sweep.  A
#: sweep point is only meaningful if the SDC and the flow's
#: ``MAX_TRANSITION_CONSTRAINT`` move together, so the override has to be given
#: to both (the harness passes ``--override MAX_TRANSITION_CONSTRAINT=<v>``).
#: The range is bounded by the cell library: its delay tables are characterised
#: from 0.0186 to 2.5074 ns, and a limit outside that range is not a policy
#: choice any more.
DEFAULT_MAX_TRANSITION_NS = 0.5

#: Per-process transition policy: (default ns, validated range of the cell
#: library's characterised input-slew index in ns).  sg13cmos5l's tables run
#: 0.0186-2.5074 ns and the design uses 0.5 ns (2.5 % of the 20 ns period).
#: sky130_fd_sc_hd's dominant table grid runs 0.01-1.5 ns; 0.75 ns is the
#: PDK's own LibreLane ceiling and half the table maximum.  The flow config
#: for each process carries the same default as the generator emits into the
#: SDC, because LibreLane only applies MAX_TRANSITION_CONSTRAINT inside its
#: fallback SDC and this design ships its own.
TRANSITION_POLICY = {
    "ihp-sg13cmos5l": (0.5, 0.0186, 2.5074),
    "ihp-sg13g2": (0.5, 0.0186, 2.5074),
    "sky130A": (0.75, 0.01, 1.5),
    # gf180mcu fd_sc_mcu7t5v0 delay tables index slews 0.02-4.0 ns (measured
    # on the tt_025C_5v00 lib); the PDK's own LibreLane config pins
    # MAX_TRANSITION_CONSTRAINT at 3 ns.
    "gf180mcuD": (3.0, 0.02, 4.0),
}


def _max_transition_ns(process):
    default, low, high = TRANSITION_POLICY.get(
        process, TRANSITION_POLICY[DEFAULT_PROCESS])
    raw = os.environ.get("LITEX_TAPEOUT_MAX_TRANSITION_NS")
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        raise SystemExit(
            "LITEX_TAPEOUT_MAX_TRANSITION_NS must be a number of ns, "
            f"got {raw!r}")
    if not low <= value <= high:
        raise SystemExit(
            f"LITEX_TAPEOUT_MAX_TRANSITION_NS must stay inside the {process} "
            f"cell library's characterised range {low}-{high} ns, got {value}")
    return value


MAX_TRANSITION_NS = _max_transition_ns(
    os.environ.get("LITEX_TAPEOUT_PDK", DEFAULT_PROCESS))

#: The SRAM macro's own pin slew limit is 0.380 ns (fast) / 0.476 ns (typ), i.e.
#: tighter than MAX_TRANSITION_NS, and this OpenSTA's ``set_max_transition``
#: only takes a design or a clock -- a pin-level constraint is rejected with
#: "unsupported object type Pin".  ``litex_tapeout.ip.ihp_sram`` therefore puts a
#: real buffer cell against every functional macro pin (see MACRO_COLLAR_CELL):
#: that is what keeps the macro inside its characterisation tables.


class VexRiscvSoC(SoCCore):
    def __init__(self, platform, clk, rst, with_mbist=False, test_mode=None,
                 mbist_start=None, bist_clk=None, with_dft=False,
                 test_reset=None, scan_enable=None,
                 scan_capture=None, scan_in=None, scan_out=None, loader_pads=None,
                 jtag_pads=None, process=DEFAULT_PROCESS):
        self.process = process
        if process != DEFAULT_PROCESS:
            unsupported = [
                name for name, active in (
                    ("with_mbist", with_mbist), ("with_dft", with_dft))
                if active]
            if unsupported:
                raise ValueError(
                    f"{process} has no scan insertion or MBIST binding yet; "
                    f"{', '.join(unsupported)} must stay off (the IHP macro's "
                    "BIST port and the scan-flow cell mapping are both "
                    "process-specific)")
            if jtag_pads is not None:
                raise ValueError(
                    f"{process} has no ASIC JTAG integration yet; the TAP "
                    "clocking cells are process-specific")
        self.clock_domains.cd_sys = ClockDomain()
        self.comb += [
            self.cd_sys.clk.eq(clk),
            self.cd_sys.rst.eq(rst),
        ]
        # A March run does not have to happen at the system frequency.  The IHP
        # macro muxes *its own* clock (`CLK_MUX = A_BIST_CLK` while `A_BIST_EN`),
        # so the engine, the array and A_DOUT all move to the test clock together
        # and the read latency is counted in BIST cycles.  Without a test clock
        # pad the engine stays on `sys`, which is the single-clock design this SoC
        # used to be.
        self.mbist_bist_clock_domain = None
        if with_mbist and bist_clk is not None:
            self.mbist_bist_clock_domain = "bist"
            self.clock_domains.cd_bist = ClockDomain()
            self.comb += [
                self.cd_bist.clk.eq(bist_clk),
            ]
            # The test clock may be stopped while the system clock keeps running.
            # A direct rst connection would deassert asynchronously in a domain
            # that has no edge to sample it; the synchroniser asserts rst
            # asynchronously and releases it on two edges of the test clock.
            self.specials += AsyncResetSynchronizer(self.cd_bist, rst)
        # ---- clock gating ---------------------------------------------------
        # The console UART and the whole DFT/test-access logic are idle in
        # functional mode, so both move to a gated system clock.  The gate is a
        # real sg13cmos5l_slgcp_1 cell: SCE is the scan/test bypass, so scan
        # shift, capture and every test mode keep the ungated clock and the
        # gated flops stay on the scan chain; GATE is forced open while the
        # reset pad is asserted, because a gated domain cannot release a
        # synchronous reset without a clock edge.
        self.clock_gate_test_enable = Signal(name="clock_gate_test_enable")
        self.comb += self.clock_gate_test_enable.eq(
            test_mode if test_mode is not None else Constant(0))
        self.dft_activity = Signal(name="dft_activity")
        self.uart_activity = Signal(name="uart_activity")
        self.dft_csr_activity = Signal(name="dft_csr_activity")
        self.uart_csr_activity = Signal(name="uart_csr_activity")
        self.dft_gate_enable = Signal(name="dft_gate_enable")
        self.uart_gate_enable = Signal(name="uart_gate_enable")
        self.clock_domains.cd_dft = ClockDomain("dft")
        self.clock_domains.cd_uart = ClockDomain("uart")
        for cd in (self.cd_dft, self.cd_uart):
            self.comb += cd.rst.eq(rst)
        self.submodules.dft_activity_hold = ActivityHold()
        self.submodules.uart_activity_hold = ActivityHold()
        # The wake below is level based, so the counter only has to outlast the
        # frame nobody can signal: the byte the PHY is still shifting after the
        # FIFO drains, and the high run inside a received frame.  That makes the
        # window depend on the baud rate, so check it instead of assuming it.
        uart_wake_window(self.uart_activity_hold.count.nbits,
                         SYS_CLK_FREQ, UART_BAUDRATE)
        self.comb += [
            self.dft_activity_hold.activity.eq(self.dft_activity),
            self.uart_activity_hold.activity.eq(self.uart_activity),
            self.dft_gate_enable.eq(self.dft_activity_hold.active | rst),
            self.uart_gate_enable.eq(self.uart_activity_hold.active | rst),
        ]
        self.submodules.icg_dft = IntegratedClockGate(
            self.cd_sys, self.cd_dft, self.dft_gate_enable,
            self.clock_gate_test_enable, name="icg_dft", process=process)
        self.submodules.icg_uart = IntegratedClockGate(
            self.cd_sys, self.cd_uart, self.uart_gate_enable,
            self.clock_gate_test_enable, name="icg_uart", process=process)
        #: CSR banks whose registers live on a gated clock.  A write to one of
        #: them has to open its gate in the same cycle or the write is lost.
        self.gated_csr_banks = {"uart", "mbist_rom", "mbist_ram", "test_status"}
        # IBus can hold CYC across classic transfers; arbitrate at completion.
        SoCCore.__init__(self, platform, SYS_CLK_FREQ,
            bus_interconnect="shared", bus_arbiter="transaction",
            cpu_type="vexriscv", cpu_variant=VARIANT,
            integrated_rom_size=0, integrated_sram_size=0,
            uart_name="serial", uart_baudrate=UART_BAUDRATE,
            ident="")

        # LiteX drives the reset vector through a Signal with a reset value.
        # ASICPlatform emits no initializers, so use a constant instead.
        self.cpu.cpu_params["i_externalResetVector"] = Constant(0, 32)

        # ---- test access -----------------------------------------------------
        # The pads are asynchronous to the SoC.  test_mode and mbist_start are
        # two-flop synchronised before they gate anything: a start pin that is
        # sampled on its own edge could otherwise start a March run on a
        # metastable value.  with_dft reuses the endpoint's synchronisers.
        self.dft = None
        # The SRAM DFT collar's shift enable.  It is the owner-qualified scan
        # enable, so the bypass registers can only be loaded in a real scan
        # session; when it is low they hold their shifted value.
        self.sram_dft_shift = Signal(name="sram_dft_shift")
        # The collar's bypass/observe select is the raw test-mode pad, not a
        # scan flop: ATPG assigns flop values freely, so a flop select could
        # still fall back to the uncontrollable macro A_DOUT.  The cutaway
        # ties test_mode high, which makes the bypass register the only path.
        self.sram_dft_test_mode = Signal(name="sram_dft_test_mode")
        test_session = Constant(0)
        mbist_start_sync = Constant(0)
        if with_mbist and mbist_start is not None:
            self.mbist_start_meta = Signal(name="mbist_start_meta")
            mbist_start_sync = Signal(name="mbist_start_sync")
            for signal in (self.mbist_start_meta, mbist_start_sync):
                signal.attr.add("async_reg")
                signal.attr.add("keep")
            self.sync += [
                self.mbist_start_meta.eq(mbist_start),
                mbist_start_sync.eq(self.mbist_start_meta),
            ]

        if with_dft:
            if test_mode is None or test_reset is None:
                raise ValueError("with_dft needs test_mode and test_reset pads")
            # The scan chain shifts on the ATE-driven system clock.  There is no
            # dedicated scan clock pad: a second clock would need a glitch-free
            # mux and a CTS/CDC signoff that first silicon does not need.
            self.submodules.dft = ASICDftEndpoint(chains=1)
            self.comb += [
                self.dft.test_mode.eq(test_mode),
                self.dft.test_reset.eq(test_reset),
                self.dft.scan_enable.eq(scan_enable),
                self.dft.scan_capture.eq(
                    scan_capture if scan_capture is not None else Constant(0)),
                self.dft.scan_in[0].eq(scan_in),
                scan_out.eq(self.dft.scan_out[0]),
            ]
            # The endpoint only reserves and synchronises the pins.  The
            # controller owns the policy: one test mode, one CPU hold, and a
            # start command that cannot escape test mode.  The direct pads
            # still drive the request record because a manufactured die has to
            # be testable before any JTAG firmware exists; a JTAG DR transport
            # can take over this record later without changing the policy.
            self.pad_test_request = TestRequest()
            self.test_request = TestRequest()
            self.jtag_request = TestRequest()
            self.jtag_status_source = Signal(16, name="jtag_status_source")
            # Scan session is a level that survives SCE deassertion.  A scan
            # capture has SCE=0; if the mode followed scan_enable directly,
            # falling SCE would hand the SoC to the loader in the middle of
            # the capture.  The first scan-enable or capture request opens the
            # session; dropping test_mode closes it.
            self.scan_session = Signal(name="scan_session")
            self.sync += self.scan_session.eq(Mux(
                self.dft.test_mode_sync,
                self.scan_session | self.dft.scan_enable_sync
                | self.dft.capture_request,
                0))
            sram_origin = self.cpu.mem_map["sram"]
            loader_base = sram_origin >> 2
            loader_limit = loader_base + (4096 // 4) - 1
            self.transport_owner = Signal(2, name="test_transport_owner")
            self.submodules.test_mode = TestModeController(
                request=self.test_request, with_loader=True,
                loader_base=loader_base, loader_limit=loader_limit,
                transport_id=self.transport_owner)
            # The SRAM bypass/observe registers are loaded only while the
            # owner-qualified scan enable is high; during capture they hold.
            self.comb += self.sram_dft_shift.eq(
                self.test_mode.scan_enable)
            self.comb += self.sram_dft_test_mode.eq(test_mode)
            self.comb += [
                self.pad_test_request.test_mode.eq(self.dft.test_mode_sync),
                # A running March engine keeps MBIST ownership even after the
                # start pulse has gone low.  This is the direct-pad half of the
                # owner-drain rule; the controller below repeats it for every
                # transport.
                self.pad_test_request.mode.eq(Mux(
                    mbist_start_sync | self.test_mode.mbist_busy, MODE_MBIST,
                    Mux(self.scan_session, MODE_SCAN,
                        Mux(self.dft.test_mode_sync, MODE_LOADER, MODE_IDLE)),
                )),
                self.pad_test_request.scan_session.eq(self.scan_session),
                self.pad_test_request.scan_enable.eq(self.dft.scan_enable_sync),
                self.pad_test_request.scan_reset.eq(self.dft.scan_reset),
                self.pad_test_request.capture_request.eq(
                    self.dft.capture_request),
                self.pad_test_request.mbist_start.eq(mbist_start_sync),
                self.pad_test_request.mbist_abort.eq(0),
                # With test mode asserted and neither scan nor MBIST selected,
                # the loader is the default test access.  A second host byte
                # stream can feed it without adding a second policy layer.
                self.pad_test_request.loader_enable.eq(
                    self.dft.test_mode_sync
                    & ~mbist_start_sync & ~self.test_mode.mbist_busy
                    & ~self.scan_session),
                self.pad_test_request.analog_enable.eq(0),
                self.pad_test_request.analog_select.eq(0),
            ]
            # A dedicated byte-stream UART gives the loader a host-side
            # transport without borrowing the console UART or its pins.
            if loader_pads is not None:
                self.submodules.loader_uart = RS232PHY(
                    loader_pads, SYS_CLK_FREQ, UART_BAUDRATE)
                self.comb += [
                    self.loader_uart.source.connect(self.test_mode.loader_source),
                    self.test_mode.loader_sink.connect(self.loader_uart.sink),
                ]
            test_session = self.test_mode.mbist_session
        elif with_mbist and test_mode is not None:
            self.test_mode_meta = Signal(name="test_mode_meta")
            self.test_mode_sync = Signal(name="test_mode_sync")
            for signal in (self.test_mode_meta, self.test_mode_sync):
                signal.attr.add("async_reg")
                signal.attr.add("keep")
            self.sync += [
                self.test_mode_meta.eq(test_mode),
                self.test_mode_sync.eq(self.test_mode_meta),
            ]
            test_session = self.test_mode_sync
        if with_dft:
            # Select one complete transport record at a time.  Field-wise OR
            # could combine the JTAG mode with a direct-pad SCE or scan
            # session, which is not a request any real host made.  The owner
            # is held until the controller has drained its current session;
            # JTAG wins only when both transports assert at the same time.
            self.sync += [
                If(self.transport_owner == 0,
                   If(self.jtag_request.test_mode,
                      self.transport_owner.eq(2),
                      ).Elif(self.pad_test_request.test_mode,
                            self.transport_owner.eq(1),
                            ),
                   ).Else(
                       If(~self.test_request.test_mode
                          & ~self.test_mode.owner_active,
                          self.transport_owner.eq(0),
                          ),
                   ),
            ]
            # The owner register is updated on the same edge that accepts a
            # new transport, but the selected record is still the old one in
            # that cycle.  A one-cycle JTAG start command would therefore be
            # dropped before TestModeController could see it.  Hold it at the
            # arbitration boundary until the JTAG record is the selected one;
            # the controller's own pending bit still covers QUIESCE/ACQUIRE.
            self.jtag_mbist_start_prev = Signal(
                name="jtag_mbist_start_prev")
            self.jtag_mbist_start_pending = Signal(
                name="jtag_mbist_start_pending")
            self.sync += [
                self.jtag_mbist_start_prev.eq(
                    self.jtag_request.mbist_start),
                If(~self.jtag_request.test_mode
                   | (self.jtag_request.mode != MODE_MBIST),
                   self.jtag_mbist_start_pending.eq(0),
                   ).Elif(self.jtag_request.mbist_start
                          & ~self.jtag_mbist_start_prev
                          & (self.transport_owner != 2),
                          self.jtag_mbist_start_pending.eq(1),
                          ).Elif((self.transport_owner == 2)
                                 & self.jtag_mbist_start_pending,
                                 self.jtag_mbist_start_pending.eq(0),
                                 ),
            ]
            selected_pad = [
                self.test_request.test_mode.eq(
                    self.pad_test_request.test_mode),
                self.test_request.mode.eq(self.pad_test_request.mode),
                self.test_request.scan_session.eq(
                    self.pad_test_request.scan_session),
                self.test_request.scan_enable.eq(
                    self.pad_test_request.scan_enable),
                self.test_request.scan_reset.eq(
                    self.pad_test_request.scan_reset),
                self.test_request.capture_request.eq(
                    self.pad_test_request.capture_request),
                self.test_request.mbist_start.eq(
                    self.pad_test_request.mbist_start),
                self.test_request.mbist_abort.eq(
                    self.pad_test_request.mbist_abort),
                self.test_request.loader_enable.eq(
                    self.pad_test_request.loader_enable),
                self.test_request.analog_enable.eq(
                    self.pad_test_request.analog_enable),
                self.test_request.analog_select.eq(
                    self.pad_test_request.analog_select),
            ]
            selected_jtag = [
                self.test_request.test_mode.eq(
                    self.jtag_request.test_mode),
                self.test_request.mode.eq(self.jtag_request.mode),
                self.test_request.scan_session.eq(
                    self.jtag_request.scan_session),
                self.test_request.scan_enable.eq(
                    self.jtag_request.scan_enable),
                self.test_request.scan_reset.eq(
                    self.jtag_request.scan_reset),
                self.test_request.capture_request.eq(
                    self.jtag_request.capture_request),
                self.test_request.mbist_start.eq(
                    self.jtag_request.mbist_start
                    | self.jtag_mbist_start_pending),
                self.test_request.mbist_abort.eq(
                    self.jtag_request.mbist_abort),
                self.test_request.loader_enable.eq(
                    self.jtag_request.loader_enable),
                self.test_request.analog_enable.eq(
                    self.jtag_request.analog_enable),
                self.test_request.analog_select.eq(
                    self.jtag_request.analog_select),
            ]
            self.comb += If(self.transport_owner == 2,
                            *selected_jtag,
                            ).Elif(self.transport_owner == 1,
                                  *selected_pad,
                                  ).Else(
                                      self.test_request.test_mode.eq(0),
                                      self.test_request.mode.eq(MODE_IDLE),
                                  )

        # Optional ASIC JTAG access.  This is a separate transport from the
        # loader UART: the loader is a pre-boot byte path, while JTAGBone gives
        # the host a Wishbone master once a TAP exists.  The TAP itself is
        # independent of sys_clk; JTAGPHY/JTAGBone require sys_clk.
        #
        # The TAP is created with own_jtag_domain=True.  add_asic_jtagbone()
        # nests the JTAGPHY/UARTBone below the TAP and creates the PHY with
        # create_jtag_domain=False, so the TAP owns the rising-edge TCK domain
        # and its TRST reset; the PHY keeps its system-side CDC reset.
        if jtag_pads is not None:
            # Transport status is sampled in the TCK domain: busy and the
            # rejected sticky bit are TCK state, link_ready is the TCK half of
            # the reset epoch, and command_sequence_hold is the last accepted
            # payload sequence.  The system-domain last_accepted_sequence is a
            # separate acknowledgement record, not a TCK-readable signal.
            transport_status = Signal(32, name="jtag_transport_status")
            status_cdc = (
                TestStatusCDC(self.jtag_status_source) if with_dft else None)
            tap = ASICJTAGTAP(
                jtag_pads, own_jtag_domain=True,
                status_word=(status_cdc.status_word if with_dft else None),
                transport_status=(transport_status if with_dft else None))
            if with_dft:
                # TEST_CONTROL and MBIST_STATUS are transport registers, not
                # policy.  Keep the command in the TCK domain and cross one
                # stable word at a time into the system-domain request record.
                control_cdc = TestControlCDC(
                    # Update-DR is a synchronous register strobe: update_value
                    # itself is only updated on the same TCK edge, so sampling
                    # it in the CDC would see the previous command.  The shift
                    # register is the stable payload at that edge.
                    command=tap.test_control.shift_value,
                    strobe=tap.test_control.update,
                    request=self.jtag_request)
                tap.submodules.test_control_cdc = control_cdc
                tap.submodules.test_status_cdc = status_cdc
                self.comb += status_cdc.epoch.eq(control_cdc.link_reset)
                self.comb += transport_status.eq(Cat(
                    control_cdc.busy,
                    control_cdc.rejected_sticky,
                    control_cdc.link_ready,
                    control_cdc.cancel_sticky,
                    control_cdc.command_sequence_hold,
                    control_cdc.last_accepted_sequence,
                    Constant(0, 20),
                ))
                self.comb += self.test_mode.cpu_hold_request.eq(
                    control_cdc.cpu_hold_request)
            jtag_phy, jtagbone = add_asic_jtagbone(
                self, tap, clock_domain="sys")
            # The PHY is owned by jtagbone; keep handles without adding a
            # second SoC-level submodule for the same object.
            object.__setattr__(self, "jtag_phy", jtag_phy)
            object.__setattr__(self, "jtagbone", jtagbone)

        # March C- controllers first: the adapters take their BIST port at
        # construction time, so an adapter built without one would be tied off.
        if with_mbist:
            self.submodules.mbist_rom = MbistCSR(
                bist_clock_domain=self.mbist_bist_clock_domain)
            self.submodules.mbist_ram = MbistCSR(
                bist_clock_domain=self.mbist_bist_clock_domain)

        if process == "gf180mcuD":
            # The gf180 macros are single-port 8-bit lanes, four per 32-bit
            # word.  Unlike the sky130 experiment the windows are 2 KiB: the
            # gf180 macros are enormous (the 512x8 lane alone is
            # 432x485 um for 4 Kbit), so the 4 KiB sky130 windows would cost a
            # 16-lane floorplan roughly double the area.  Two 1 KiB banks of
            # sram256x8m8wm1 per window still exercise the multi-bank decode
            # and read mux the same way.  Same deferred-content contract as
            # sky130: the ROM window is uninitialized read-only hardware and
            # software boot is out of scope for this milestone entirely.
            # There is no BIST port on these macros; scan/MBIST is refused
            # above rather than mapped.
            macro = "gf180mcu_fd_ip_sram__sram256x8m8wm1"
            self.submodules.rom = Gf180WishboneSRAM(
                instance="u_rom", size=2048, macro=macro, read_only=True, rst=rst)
            self.bus.add_slave("rom", self.rom.bus,
                region=SoCRegion(origin=self.cpu.mem_map["rom"], size=2048, mode="rx"))
            self.submodules.ram = Gf180WishboneSRAM(
                instance="u_ram", size=2048, macro=macro, read_only=False, rst=rst)
            self.bus.add_slave("sram", self.ram.bus,
                region=SoCRegion(origin=self.cpu.mem_map["sram"], size=2048, mode="rwx"))
        elif process == "sky130A":
            # sky130's hard macros top out at 2 KiB, so the 4 KiB windows are
            # two-bank composites.  Both are uninitialized hardware: the ROM
            # window is a read-only SRAM whose image binding is a physical
            # flow step (the same deferred-content contract the IHP design
            # already carries).  Software boot is therefore out of scope for
            # this milestone entirely — even the loader escape hatch is a DFT
            # feature and does not exist here yet.  There is no BIST port on
            # these macros; scan/MBIST is refused above rather than mapped.
            self.submodules.rom = Sky130WishboneSRAM(
                instance="u_rom", size=4096, read_only=True, rst=rst)
            self.bus.add_slave("rom", self.rom.bus,
                region=SoCRegion(origin=self.cpu.mem_map["rom"], size=4096, mode="rx"))
            self.submodules.ram = Sky130WishboneSRAM(
                instance="u_ram", size=4096, read_only=False, rst=rst)
            self.bus.add_slave("sram", self.ram.bus,
                region=SoCRegion(origin=self.cpu.mem_map["sram"], size=4096, mode="rwx"))
        else:
            self.submodules.rom = WishboneSRAM(
                instance="u_rom", read_only=True, rst=rst, dft=with_dft,
                dft_shift=self.sram_dft_shift,
                dft_test_mode=self.sram_dft_test_mode,
                bist=self.mbist_rom.bist if with_mbist else None)
            self.bus.add_slave("rom", self.rom.bus,
                region=SoCRegion(origin=self.cpu.mem_map["rom"], size=4096, mode="rx"))
            self.submodules.ram = WishboneSRAM(
                instance="u_ram", read_only=False, rst=rst, dft=with_dft,
                dft_shift=self.sram_dft_shift,
                dft_test_mode=self.sram_dft_test_mode,
                bist=self.mbist_ram.bist if with_mbist else None)
            self.bus.add_slave("sram", self.ram.bus,
                region=SoCRegion(origin=self.cpu.mem_map["sram"], size=4096, mode="rwx"))

        if with_dft:
            # The loader is a second Wishbone master.  Its window is the SRAM
            # word aperture: a frame outside [base, limit] is answered with
            # STATUS_ERR before it reaches the bus, so the loader cannot use
            # an accidental address to touch ROM or the CSR bridge.
            self.bus.add_master("loader", self.test_mode.loader_bus)
            self.submodules.test_status = TestStatusCSR(self.test_mode.status)
            if jtag_pads is not None:
                self.comb += [
                    self.jtag_status_source.eq(self.test_status.word),
                    self.test_status.clear.eq(
                        self.jtag_tap.test_control_cdc.clear),
                ]
            self.comb += [
                # `run_active` is the sys-side handshake flag, asserted before
                # the BIST engine can start and dropped only after completion,
                # abort or timeout has crossed back.  Using the BIST-domain
                # `busy` here would put that level through the test-mode policy
                # logic combinationally, i.e. a second bist -> sys crossing with
                # a long cone into the CPU pipeline.
                self.test_mode.mbist_busy.eq(
                    (self.mbist_ram.run_active | self.mbist_rom.run_active)
                    if with_mbist else 0),
                self.test_mode.mbist_done.eq(
                    (self.mbist_ram.done_sticky
                     & self.mbist_rom.done_sticky)
                    if with_mbist else 0),
                self.test_mode.mbist_failed.eq(
                    (self.mbist_ram.failed | self.mbist_rom.failed)
                    if with_mbist else 0),
                self.test_mode.mbist_timeout.eq(
                    (self.mbist_ram.timeout | self.mbist_rom.timeout)
                    if with_mbist else 0),
            ]

        if with_mbist:
            self.mbist_controllers = {
                "mbist_rom": ("rom", self.mbist_rom, self.rom),
                "mbist_ram": ("ram", self.mbist_ram, self.ram),
            }
            if with_dft:
                # The controller owns the array from QUIESCE, not from the
                # first March cycle.  The SRAM wrapper therefore revokes the
                # functional bus before it grants BIST, and RESTORE waits for
                # both grants to drop before the session is released.
                self.comb += [
                    self.mbist_rom.acquire.eq(self.test_mode.mbist_acquire),
                    self.mbist_ram.acquire.eq(self.test_mode.mbist_acquire),
                    self.test_mode.mbist_grant.eq(
                        self.mbist_rom.sram_grant
                        & self.mbist_ram.sram_grant),
                    self.test_mode.restore_ack.eq(
                        ~(self.mbist_rom.sram_grant
                          | self.mbist_ram.sram_grant)),
                    # No functional master may have an accepted transaction
                    # when QUIESCE hands the array over.  The CPU is already
                    # in reset; the loader is disabled in QUIESCE; this covers
                    # the bridge's own CYC/STB and the loader master.
                    self.test_mode.quiesce_ack.eq(
                        ~(self.rom.bus.cyc | self.rom.bus.stb
                          | self.ram.bus.cyc | self.ram.bus.stb
                          | self.test_mode.loader_bus.cyc
                          | self.test_mode.loader_bus.stb)),
                ]
            else:
                # No DFT controller exists in this configuration; the MBIST
                # CSR still exposes ``acquire``, so tie it off rather than
                # leaving a dangling input in the synthesized netlist.
                self.comb += [
                    self.mbist_rom.acquire.eq(0),
                    self.mbist_ram.acquire.eq(0),
                ]
            bist_clock = (self.cd_bist.clk
                          if self.mbist_bist_clock_domain else self.cd_sys.clk)
            self.comb += [
                # A_BIST_CLK is the test clock when there is one: the macro muxes
                # it in while A_BIST_EN is asserted, so the array itself is paced
                # by this clock during the run.
                self.mbist_rom.bist.clk.eq(bist_clock),
                self.mbist_ram.bist.clk.eq(bist_clock),
                self.mbist_rom.dout.eq(self.rom.dout),
                self.mbist_ram.dout.eq(self.ram.dout),
            ]
            for _name, ctrl, _sram in self.mbist_controllers.values():
                # test mode is a session, not just a start pulse: the core stays
                # held for the whole session, while a start command alone holds
                # it only for the run
                self.comb += ctrl.test_session.eq(test_session)
                self.comb += ctrl.test_reset.eq(0)
                # A controller abort is a transport command; the CSR adds
                # the local clock-stall timeout on the same request node.
                self.comb += ctrl.external_abort.eq(
                    self.test_mode.mbist_abort if with_dft else 0)
                if mbist_start is not None:
                    # a pad-driven run needs no firmware at all (DFT-009); it is
                    # gated by test mode so a functional boot cannot trigger it
                    self.comb += ctrl.external_start.eq(
                        self.test_mode.mbist_start
                        if with_dft else (mbist_start_sync & test_session))
                else:
                    self.comb += ctrl.external_start.eq(0)

        # While an array is owned by BIST the CPU must not fetch from it: hold
        # the core for the whole run.  SoCCore already drives cpu.reset from the
        # SoCController's soc_rst/cpu_rst, and a second assignment would replace
        # it, so the same terms are repeated here and the hold is added to them.
        soc_reset = (getattr(getattr(self, "ctrl", None), "soc_rst", 0)
                     | getattr(getattr(self, "ctrl", None), "cpu_rst", 0))
        hold_terms = None
        if with_mbist:
            hold_terms = (self.mbist_rom.cpu_hold
                          | self.mbist_ram.cpu_hold)
        if with_dft:
            hold_terms = (self.test_mode.cpu_hold if hold_terms is None
                          else hold_terms | self.test_mode.cpu_hold)
        if hold_terms is not None:
            self.comb += self.cpu.reset.eq(soc_reset | hold_terms)

        # Stream first/last/replace are optional LiteX signals and are left
        # undriven by the UART/PHY.  Tie them off so synthesis does not report
        # undriven nets.
        self.comb += [
            self.uart.phy.source.first.eq(0),
            self.uart.phy.source.last.eq(0),
            self.uart.tx_fifo.sink.first.eq(0),
            self.uart.tx_fifo.sink.last.eq(0),
            self.uart.tx_fifo.fifo.fifo.replace.eq(0),
            self.uart.rx_fifo.fifo.fifo.replace.eq(0),
        ]

        # ---- clock gate activity --------------------------------------------
        # A gated block cannot observe an event it is not clocked for, so every
        # event that can change its state has to appear here.  The hold
        # counters then keep the gate open long enough for a serial frame to
        # finish after the last observed event.
        serial_pads = None
        for resource, obj in self.platform.constraint_manager.matched:
            if resource[0] == "serial":
                serial_pads = obj
        if serial_pads is None:
            raise RuntimeError(
                "the UART clock gate needs the serial pads to wake on RX")
        self.uart_rx_meta = Signal(name="uart_rx_meta")
        self.uart_rx_sync = Signal(name="uart_rx_sync")
        for signal in (self.uart_rx_meta, self.uart_rx_sync):
            signal.attr.add("async_reg")
            signal.attr.add("keep")
        self.sync += [
            self.uart_rx_meta.eq(serial_pads.rx),
            self.uart_rx_sync.eq(self.uart_rx_meta),
        ]
        # The gated PHY has its own synchroniser on the same pad; this one only
        # has to notice the start bit a few cycles before the PHY's phase
        # accumulator reaches its first sample point.
        #
        # `uart.source` is the transmit side: LiteX wires the transmit FIFO to it
        # (`tx_fifo.source.connect(self.source)`) and on to `phy.sink`, so this
        # term is "a byte is waiting to be shifted" and stays high for as long as
        # the FIFO is not empty, however many bytes a burst wrote.  The hold
        # window then only has to cover the frame the PHY is still shifting when
        # the FIFO drains, which is what `uart_wake_window` checks.
        self.comb += self.uart_activity.eq(
            ~self.uart_rx_sync
            | self.uart.source.valid
            | self.uart_csr_activity)

        dft_terms = [self.dft_csr_activity]
        if with_dft:
            dft_terms.append(self.jtag_request.test_mode)
        if getattr(self, "jtag_tap", None) is not None:
            # JTAGBone runs in functional mode too, so the bone cannot be
            # gated on test mode alone: any TCK edge opens the gate.
            self.tck_meta = Signal(name="tck_meta")
            self.tck_sync = Signal(name="tck_sync")
            self.tck_prev = Signal(name="tck_prev")
            for signal in (self.tck_meta, self.tck_sync):
                signal.attr.add("async_reg")
            self.sync += [
                self.tck_meta.eq(self.jtag_tap.tck),
                self.tck_sync.eq(self.tck_meta),
                self.tck_prev.eq(self.tck_sync),
            ]
            dft_terms.append(self.tck_sync ^ self.tck_prev)
        if with_mbist:
            dft_terms += [self.mbist_rom.run_active, self.mbist_ram.run_active]
            if mbist_start is not None:
                dft_terms.append(mbist_start_sync)
        self.comb += self.dft_activity.eq(reduce(or_, dft_terms))

        # ---- move the gated blocks onto their gated clock -------------------
        for name in ("dft", "test_mode", "loader_uart", "test_status",
                     "mbist_rom", "mbist_ram", "jtagbone"):
            module = getattr(self, name, None)
            if module is not None:
                ClockDomainsRenamer("dft")(module)
        ClockDomainsRenamer("uart")(self.uart)

    def _finalize_csr(self):
        super()._finalize_csr()
        # Mirror the bank's own address decode: a CSR access to a gated bank
        # has to open that block's clock gate in the same cycle, otherwise the
        # write strobe arrives while the register has no clock.
        paging_bits = log2_int(self.csr.paging // 4)
        uart_sel = Constant(0)
        dft_terms = []
        for name, _csrs, mapaddr, rmap in self.csr_bankarray.banks:
            if name not in self.gated_csr_banks:
                continue
            bus = rmap.bus
            sel = Signal(name=f"csr_gate_{name}")
            self.comb += sel.eq(
                (bus.adr[paging_bits:] == mapaddr) & (bus.re | bus.we))
            if name == "uart":
                uart_sel = sel
            else:
                dft_terms.append(sel)
        self.comb += [
            self.uart_csr_activity.eq(uart_sel),
            self.dft_csr_activity.eq(
                reduce(or_, dft_terms) if dft_terms else Constant(0)),
        ]

    def _finalize_bus(self):
        # Wishbone2CSR does not drive ERR; the CSR bridge is created during
        # finalization, so tie it here rather than before SoCCore.__init__.
        #
        # LiteX registers the CSR bridge only for SoCs with an SDRAM controller
        # (`with_register = hasattr(self, "sdram")` in SoCCore._finalize_bus).
        # That register stage is worth having here for an unrelated reason: the
        # unregistered bridge drives the CSR bus combinationally from the bus
        # interconnect, so "bus arbiter grant -> CSR address decode -> CSR bank
        # write enable" is a single 16-level cone, which is this design's worst
        # sys-domain path (0.05 ns of slack after the clock gating was added).
        # Registering the bridge cuts that cone in two at the cost of one extra
        # bus cycle per CSR access, which the Wishbone handshake already allows
        # (firmware only ever polls ACK).  `hasattr(self, "sdram")` is the only
        # knob LiteX offers, so advertise one for the duration of the call and
        # drop it again: nothing else in finalization may see it, since e.g. the
        # DMA port helper dereferences `self.sdram.crossbar`.
        have_sdram = "sdram" in self.__dict__
        if not have_sdram:
            self.sdram = None
        try:
            super()._finalize_bus()
        finally:
            if not have_sdram:
                del self.__dict__["sdram"]
        self.comb += self.csr_bridge.wishbone.err.eq(0)


def _prepare_cpu(verilog_dir):
    """Copy the VexRiscv netlist and tie an unused internal response field."""
    source = Path(get_data_mod("cpu", "vexriscv").data_location) / (CPU_VARIANTS[VARIANT] + ".v")
    target = verilog_dir / source.name
    text = source.read_text(encoding="utf-8")
    declaration = "  wire                IBusSimplePlugin_rspJoin_fetchRsp_isRvc;"
    if text.count(declaration) != 1:
        raise RuntimeError(f"unexpected VexRiscv netlist shape in {source}")
    target.write_text(
        text.replace(
            declaration,
            "  wire                IBusSimplePlugin_rspJoin_fetchRsp_isRvc = 1'b0;",
        ),
        encoding="utf-8",
    )
    return target


def _write_mbist_summary(soc, build_dir):
    """Record what the MBIST wiring actually is, for the flow and the tests."""

    import json
    summary = {"macros": [], "csrs": []}
    for name in sorted(getattr(soc, "mbist_controllers", {})):
        macro, _ctrl, _sram = soc.mbist_controllers[name]
        summary["macros"].append({"controller": name, "macro": macro})
        for csr in ("start", "status", "errors", "fail"):
            summary["csrs"].append(f"{name}_{csr}")
    summary["external_start"] = "test_mode & mbist_start" if summary["macros"] else None
    summary["cpu_hold"] = (
        "cpu.reset held by run_active or test_session; the CSR start bit is a "
        "command, not a hold" if summary["macros"] else None)
    summary["test_session"] = (
        "TestModeController.mbist_session (synchronised test_mode)"
        if summary["macros"] else None)
    summary["bist_ownership"] = (
        "bist.req -> functional bridge idle -> bist.grant; Wishbone ACK/ERR "
        "blocked while granted" if summary["macros"] else None)
    domain = getattr(soc, "mbist_bist_clock_domain", None)
    summary["bist_clock_domain"] = domain or "sys"
    summary["bist_clock"] = (
        "bist_clk pad, March engine and A_BIST_CLK in the bist domain"
        if domain else "sys (generated without a bist_clk pad)")
    summary["bist_handshake"] = (
        "start: sys request level -> 2FF -> BIST accept/reject -> 2FF -> sys; "
        "result: done toggle -> 2FF -> snapshot of errors/fail/mask in sys"
        if domain else "none (one clock)")
    summary["scan_reset"] = (
        "dft_scan_reset is separate from dft_cpu_hold" if getattr(soc, "dft", None)
        else None)
    summary["test_mode_controller"] = (
        "pins -> TestRequest -> TestModeController; scan/mbist/loader/analog "
        "ownership, CPU hold and owner-qualified scan enable" if getattr(soc, "test_mode", None)
        else None)
    summary["loader"] = (
        "Wishbone master on the SoC bus, SRAM-word window inclusive; "
        "unauthorised frames get STATUS_ERR and no bus transaction"
        if getattr(soc, "test_mode", None) and soc.test_mode.loader is not None
        else None)
    summary["test_status_csr"] = (
        "test_status_status (live + sticky done/failed/timeout) and "
        "test_status_clear" if getattr(soc, "test_status", None) else None)
    path = build_dir / "mbist.json"
    path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return path


def main():
    process = os.environ.get("LITEX_TAPEOUT_PDK", DEFAULT_PROCESS)
    io = [
        ("sys_clk", 0, Pins(1)),
        ("sys_rst", 0, Pins(1)),
        ("serial", 0, Subsignal("tx", Pins(1)), Subsignal("rx", Pins(1))),
    ]
    if process == "sky130A":
        default_dir = "build/sky130/vexriscv"
    elif process == "gf180mcuD":
        default_dir = "build/gf180/vexriscv"
    else:
        default_dir = "build/ihp130/vexriscv"
    build_dir = Path(os.environ.get(
        "LITEX_TAPEOUT_VEXRISCV_DIR", default_dir)).resolve()
    build_dir.mkdir(parents=True, exist_ok=True)

    with_mbist = os.environ.get("LITEX_TAPEOUT_WITH_MBIST", "0").lower() in (
        "1", "true", "yes")
    with_dft = os.environ.get("LITEX_TAPEOUT_WITH_DFT", "0").lower() in (
        "1", "true", "yes")
    with_asic_jtag = os.environ.get("LITEX_TAPEOUT_WITH_ASIC_JTAG", "0").lower() in (
        "1", "true", "yes")
    if process != DEFAULT_PROCESS and (with_mbist or with_dft or with_asic_jtag):
        raise SystemExit(
            f"LITEX_TAPEOUT_PDK={process}: MBIST, scan insertion and ASIC JTAG "
            "are IHP-only today; unset LITEX_TAPEOUT_WITH_MBIST/"
            "LITEX_TAPEOUT_WITH_DFT/LITEX_TAPEOUT_WITH_ASIC_JTAG")
    if with_mbist or with_dft:
        io += [("test_mode", 0, Pins(1))]
    if with_mbist:
        # pads, not firmware: a March run has to be startable before boot, and the
        # test clock has to come from the tester rather than from the PLL
        io += [
            ("mbist_start", 0, Pins(1)),
            ("bist_clk", 0, Pins(1)),
        ]
    if with_dft:
        io += [
            ("test_reset", 0, Pins(1)),
            ("scan_enable", 0, Pins(1)),
            ("scan_capture", 0, Pins(1)),
            ("scan_in", 0, Pins(1)),
            ("scan_out", 0, Pins(1)),
            # Dedicated loader UART: test mode must not steal the console pins.
            ("serial_loader", 0, Subsignal("tx", Pins(1)),
             Subsignal("rx", Pins(1))),
        ]
    if with_asic_jtag:
        io += [
            ("jtag", 0,
             Subsignal("tck", Pins(1)),
             Subsignal("tms", Pins(1)),
             Subsignal("tdi", Pins(1)),
             Subsignal("trst_n", Pins(1)),
             Subsignal("tdo", Pins(1)),
             Subsignal("tdo_oe", Pins(1))),
        ]

    platform = ASICPlatform(io=io, name="vexriscv", process=process)
    clk = platform.request("sys_clk")
    rst = platform.request("sys_rst")
    platform.add_period_constraint(clk, 20, name="sys")
    platform.add_max_transition_constraint(MAX_TRANSITION_NS)
    bist_clk = None
    if with_mbist:
        bist_clk = platform.request("bist_clk")
        platform.add_period_constraint(bist_clk, BIST_CLOCK_PERIOD_NS, name="bist")
        # The MBIST crossing is a request/acknowledge handshake plus a
        # bundled-data result snapshot.  A blanket set_false_path would say
        # nothing about either; use a data-path delay and a bus-skew budget so
        # STA checks that the synchroniser inputs and the result bus arrive
        # inside their capture window.
        # 2.5 ns, not 2.0: the sys -> bist direction carries the ownership
        # grant into the macro BIST control pins, and that path is a gated
        # quasi-static control, not a data handshake.  2.5 ns is still far
        # inside one 40 ns BIST period and leaves the synchroniser inputs
        # unchanged with margin; it does not waive any CDC check.
        platform.add_max_delay_constraint(clk, bist_clk, 2.5)
        platform.add_max_delay_constraint(
            bist_clk, clk, BIST_TO_SYS_MAX_DELAY_NS)
        platform.add_bus_skew_constraint(bist_clk, clk, 2.0)
        # The MBIST result bus is a bundled-data snapshot: run_done crosses a
        # 2-FF synchroniser first, and only then is the bus copied into the sys
        # CSRs, so it is static for the whole capture window.  The 15 ns
        # max_delay above still constrains it; the hold check between the
        # unrelated 25/50 MHz clocks is not a protocol requirement.  The
        # exception is scoped to paths through the named bist-domain source
        # nets, so the synchroniser inputs, the functional SRAM paths and the
        # sys-domain timeout counters keep their checks.  ``failed`` is the
        # snapshot's status bit; its sys copy is ``mbist_failed_csr``.
        platform.add_hold_through_false_path_constraint(
            bist_clk, clk,
            ("mbist_ram_mbist_errors[*]", "mbist_rom_mbist_errors[*]",
             "mbist_ram_mbist_fail_bits_latched[*]",
             "mbist_rom_mbist_fail_bits_latched[*]",
             "mbist_ram_mbist_first_fail_addr[*]",
             "mbist_rom_mbist_first_fail_addr[*]",
             "mbist_ram_mbist_first_fail_phase[*]",
             "mbist_rom_mbist_first_fail_phase[*]",
             "mbist_ram_mbist_failed", "mbist_rom_mbist_failed"))
        # The 2 ns budget is for the handshake synchronisers and the result
        # bus.  It must not cover the macro read path: u_ram/u_rom are clocked
        # by A_CLK (sys) in functional mode, but during MBIST the macro array
        # runs from A_BIST_CLK (bist), so A_DOUT -> March comparator is a
        # bist-only path that does not exist in the sys->bist direction.  The
        # blanket max_delay otherwise forces a 4.4 ns macro access plus a
        # 3 ns comparator cone into 2 ns, which no resizer can close.
        platform.add_pin_false_path_constraint(
            ("u_ram/A_CLK", "u_rom/A_CLK"), bist_clk)
    jtag_pads = platform.request("jtag") if with_asic_jtag else None
    if with_asic_jtag:
        platform.add_period_constraint(jtag_pads.tck, 100, name="tck")
    soc = VexRiscvSoC(
        platform, clk, rst, with_mbist=with_mbist, process=process,
        test_mode=platform.request("test_mode") if (with_mbist or with_dft) else None,
        mbist_start=platform.request("mbist_start") if with_mbist else None,
        bist_clk=bist_clk, with_dft=with_dft,
        test_reset=platform.request("test_reset") if with_dft else None,
        scan_enable=platform.request("scan_enable") if with_dft else None,
        scan_capture=platform.request("scan_capture") if with_dft else None,
        scan_in=platform.request("scan_in") if with_dft else None,
        scan_out=platform.request("scan_out") if with_dft else None,
        loader_pads=platform.request("serial_loader") if with_dft else None,
        jtag_pads=jtag_pads)
    if getattr(soc, "tck_meta", None) is not None:
        # TCK is unrelated to sys: it is the tester's 100 ns shift clock, and
        # nothing in the design transfers a value across the boundary except
        # the clock-gate wake sampler, which samples it through a 2-FF
        # synchroniser.  The first stage is a deliberate asynchronous capture,
        # so no delay on that path can make the hold check meaningful --
        # metastability is the second stage's job, and MTBF is the metric.  The
        # exception therefore waives hold only.  Setup is still checked against
        # the 20 ns sys period, so a tck -> sys cone cannot degrade unbounded,
        # and the JTAG bone's own handshake keeps its setup check.
        platform.add_hold_false_path_constraint(jtag_pads.tck, clk)

    platform.build(soc, build_dir=str(build_dir), build_name="vexriscv", run=False)
    cpu_file = _prepare_cpu(build_dir)
    if process == "sky130A":
        (build_dir / "sram_bb.v").write_text(
            sky130_sram_blackbox_verilog(), encoding="utf-8")
    elif process == "gf180mcuD":
        (build_dir / "sram_bb.v").write_text(
            gf180_sram_blackbox_verilog(), encoding="utf-8")
    else:
        (build_dir / "sram_bb.v").write_text(blackbox_verilog(), encoding="utf-8")
    # The SoC instantiates real library cells (clock gate, TCK inverter),
    # so a flow that reads the RTL without the cell library needs stubs.
    (build_dir / "cells_bb.v").write_text(clocking_blackbox_verilog(process),
                                          encoding="utf-8")
    print(f"generated {build_dir / 'vexriscv.v'}")
    print(f"generated {cpu_file}")
    print(f"generated {build_dir / 'sram_bb.v'}")
    print(f"generated {build_dir / 'cells_bb.v'}")
    if with_mbist:
        print(f"generated {_write_mbist_summary(soc, build_dir)}")


if __name__ == "__main__":
    main()
