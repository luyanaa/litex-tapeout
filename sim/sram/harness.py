"""Build the cocotb harness Verilog for WishboneSRAM + the IHP SRAM model.

Two harnesses are provided:

- ``sram_harness`` (kind="single"): an RTL Wishbone master fixture drives
  one ``WishboneSRAM`` (read-write or read-only) directly.  The bus is also
  exposed through ``obs_*`` top-level ports for the cocotb monitor.
- ``bist_harness`` (kind="bist"): the master stays attached while an
  independent BIST access port drives the macro's ``A_BIST_*`` interface, so
  the March tests run through the same macro as the Wishbone tests.
- ``mbist_harness`` (kind="mbist"): the March C- controller from
  ``litex_tapeout.ip.mbist`` drives the macro's BIST port while the Wishbone
  master stays attached, so the run, the error counters and the hand-back to
  functional access are all observable.
- ``mbist_csr_harness`` (kind="mbist_csr"): ``MbistCSR`` -- the CSR bank plus
  the controller -- with the March engine on a second, slower clock and the start
  register written through the CSR write path, which is what firmware does.
- ``soc_harness`` (kind="soc"): the master drives a real LiteX
  ``wishbone.Decoder`` with a read-only ROM SRAM at 0x00000000, a
  read-write RAM SRAM at 0x10000000, a CSR-like register slave at
  0x20000000, and an error-terminating slave for every other address.

The SRAM macros are supplied at compile time from the PDK behavioral model
(see run_sram_tb.py).
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from migen import ClockDomain, If, Module, Signal  # noqa: E402
from litex.gen.fhdl import verilog  # noqa: E402
from litex.soc.interconnect import wishbone  # noqa: E402

from litex_tapeout.ip.ihp_sram import BistPorts, WishboneSRAM  # noqa: E402
from litex_tapeout.ip.ihp_sram import ADDR_WIDTH, WIDTH  # noqa: E402
from litex_tapeout.ip.mbist import MarchCController, MbistCSR  # noqa: E402

ROM_BASE = 0x00000000
RAM_BASE = 0x10000000
CSR_BASE = 0x20000000
REGION_SIZE = 0x1000  # 4 KiB = 1024 words
CSR_MAGIC = 0xC5A50000

_M_TO_S = ("adr", "dat_w", "sel", "cyc", "stb", "we")
_S_TO_M = ("dat_r", "ack", "err")


class WishboneMasterFixture(Module):
    """A real synchronous Wishbone classic master, as an RTL test fixture.

    ``cmd_valid`` is sampled at a rising edge.  While busy, the fixture
    drives CYC/STB and holds ADR/WE/DAT/SEL stable, and it samples ACK/ERR
    at the rising edge (classic synchronous-master semantics: the response
    is the value present *at* the clock edge).  ``done`` pulses for one
    cycle when the transaction completes.  ``cmd_abort`` makes the fixture
    drop CYC/STB one cycle after the request, modelling a master that
    aborts the transaction (``aborted`` pulses instead of a response).

    The fixture lives in the ``sys`` reset domain (migen inserts the reset
    branch for its state), so asserting ``sys_rst`` clears an in-flight
    transaction exactly like a SoC master that is reset with the bus.
    """

    def __init__(self):
        self.bus = wishbone.Interface(data_width=32, address_width=32, addressing="word")
        self.cmd_valid = Signal()
        self.cmd_ready = Signal()
        self.cmd_adr = Signal(30)
        self.cmd_we = Signal()
        self.cmd_dat = Signal(32)
        self.cmd_sel = Signal(4)
        self.cmd_abort = Signal()
        self.cmd_hold_cyc = Signal()
        self.done = Signal()
        self.aborted = Signal()
        self.resp_err = Signal()
        self.resp_dat = Signal(32)

        busy = Signal()
        abort = Signal()
        hold_mode = Signal()
        hold = Signal(2)
        adr = Signal(30)
        we = Signal()
        dat = Signal(32)
        sel = Signal(4)

        self.comb += [
            self.cmd_ready.eq(~busy),
            self.bus.cyc.eq(busy),
            self.bus.stb.eq(busy & (~hold_mode | (hold == 0))),
            self.bus.adr.eq(adr),
            self.bus.we.eq(we),
            self.bus.dat_w.eq(dat),
            self.bus.sel.eq(sel),
            self.bus.cti.eq(0),
            self.bus.bte.eq(0),
        ]
        self.sync += [
            self.done.eq(0),
            self.aborted.eq(0),
            If(~busy,
                If(self.cmd_valid,
                    busy.eq(1),
                    abort.eq(self.cmd_abort),
                    hold_mode.eq(self.cmd_hold_cyc),
                    hold.eq(0),
                    adr.eq(self.cmd_adr),
                    we.eq(self.cmd_we),
                    dat.eq(self.cmd_dat),
                    sel.eq(self.cmd_sel),
                ),
            ).Elif(hold_mode,
                # test-only: STB is dropped after the request cycle while CYC
                # stays high for two more cycles; the slave must stay silent.
                If(hold == 2,
                    busy.eq(0),
                    self.done.eq(1),
                    self.aborted.eq(1),
                ).Else(
                    hold.eq(hold + 1),
                ),
            ).Elif(abort,
                # test-only abort: CYC/STB drop after one cycle, no response
                busy.eq(0),
                self.done.eq(1),
                self.aborted.eq(1),
            ).Elif(self.bus.ack | self.bus.err,
                busy.eq(0),
                self.done.eq(1),
                self.resp_err.eq(self.bus.err),
                self.resp_dat.eq(self.bus.dat_r),
            ),
        ]


class RegSlave(Module):
    """Minimal CSR-like Wishbone slave: one-cycle ACK; reads return magic|adr."""

    def __init__(self, magic=CSR_MAGIC):
        self.bus = wishbone.Interface(data_width=32, address_width=32, addressing="word")
        ack = Signal()
        self.sync += [
            If(self.bus.cyc & self.bus.stb & ~ack,
                ack.eq(1),
            ).Else(
                ack.eq(0),
            ),
        ]
        resp = ack & self.bus.cyc & self.bus.stb
        self.comb += [
            self.bus.ack.eq(resp),
            self.bus.err.eq(0),
            self.bus.dat_r.eq(magic | self.bus.adr[:8]),
        ]


class WishboneErrSlave(Module):
    """Default slave: terminates every transaction with ERR after two cycles."""

    def __init__(self):
        self.bus = wishbone.Interface(data_width=32, address_width=32, addressing="word")
        pending = Signal()
        err = Signal()
        request = self.bus.cyc & self.bus.stb & ~err & ~pending
        self.sync += [
            If(request,
                pending.eq(1),
            ).Elif(pending,
                pending.eq(0),
                If(self.bus.cyc & self.bus.stb, err.eq(1)),
            ).Else(
                err.eq(0),
            ),
        ]
        self.comb += [
            self.bus.err.eq(err & self.bus.cyc & self.bus.stb),
            self.bus.ack.eq(0),
            self.bus.dat_r.eq(0),
        ]


def _wire(master_bus, slave_bus):
    return ([getattr(slave_bus, name).eq(getattr(master_bus, name)) for name in _M_TO_S] +
            [getattr(master_bus, name).eq(getattr(slave_bus, name)) for name in _S_TO_M])


class SingleSRAMHarness(Module):
    def __init__(self, read_only=False):
        self.clock_domains.cd_sys = ClockDomain()
        self.submodules.master = WishboneMasterFixture()
        self.submodules.sram = WishboneSRAM(instance="u_sram", read_only=read_only,
                                            rst=self.cd_sys.rst)
        self.comb += _wire(self.master.bus, self.sram.bus)
        # observation ports for the cocotb monitor
        self.obs_cyc = Signal()
        self.obs_stb = Signal()
        self.obs_ack = Signal()
        self.obs_err = Signal()
        self.obs_adr = Signal(30)
        self.obs_we = Signal()
        self.obs_sel = Signal(4)
        self.obs_dat_w = Signal(32)
        self.obs_dat_r = Signal(32)
        self.comb += [
            self.obs_cyc.eq(self.master.bus.cyc),
            self.obs_stb.eq(self.master.bus.stb),
            self.obs_ack.eq(self.sram.bus.ack),
            self.obs_err.eq(self.sram.bus.err),
            self.obs_adr.eq(self.master.bus.adr),
            self.obs_we.eq(self.master.bus.we),
            self.obs_sel.eq(self.master.bus.sel),
            self.obs_dat_w.eq(self.master.bus.dat_w),
            self.obs_dat_r.eq(self.sram.bus.dat_r),
        ]


class SoCHarness(Module):
    """Master + LiteX wishbone.Decoder + ROM/RAM SRAM macros + CSR + err slave."""

    def __init__(self):
        self.clock_domains.cd_sys = ClockDomain()
        rst = self.cd_sys.rst
        self.submodules.master = WishboneMasterFixture()
        self.submodules.rom = WishboneSRAM(instance="u_rom", read_only=True, rst=rst)
        self.submodules.ram = WishboneSRAM(instance="u_ram", read_only=False, rst=rst)
        self.submodules.reg = RegSlave()
        self.submodules.err_slave = WishboneErrSlave()
        rom_sel = lambda a: (a >> 10) == (ROM_BASE >> 12)               # noqa: E731
        ram_sel = lambda a: (a >> 10) == (RAM_BASE >> 12)               # noqa: E731
        csr_sel = lambda a: (a >> 10) == (CSR_BASE >> 12)               # noqa: E731
        default_sel = lambda a: ~rom_sel(a) & ~ram_sel(a) & ~csr_sel(a)  # noqa: E731
        self.submodules.decoder = wishbone.Decoder(self.master.bus, [
            (rom_sel, self.rom.bus),
            (ram_sel, self.ram.bus),
            (csr_sel, self.reg.bus),
            (default_sel, self.err_slave.bus),
        ])


class BistHarness(Module):
    """SRAM adapter with a live BIST access port plus a Wishbone master.

    The macro muxes its whole interface onto ``A_BIST_*`` while ``A_BIST_EN``
    is high -- including the clock -- so this harness gives the BIST port its
    own clock and leaves the Wishbone master attached.  That combination is
    what makes the functional/BIST exclusion property (DFT-008) testable
    rather than assumed.
    """

    def __init__(self):
        self.clock_domains.cd_sys = ClockDomain()
        self.bist = BistPorts()
        self.submodules.master = WishboneMasterFixture()
        self.submodules.sram = WishboneSRAM(instance="u_sram", rst=self.cd_sys.rst,
                                            bist=self.bist,
                                            bist_handshake=False)
        self.comb += _wire(self.master.bus, self.sram.bus)
        self.bist_clk = self.bist.clk
        self.obs_ack = Signal()
        self.obs_err = Signal()
        self.obs_dout = Signal(32)
        self.comb += [
            self.obs_ack.eq(self.sram.bus.ack),
            self.obs_err.eq(self.sram.bus.err),
            self.obs_dout.eq(self.sram.bus.dat_r),
        ]


class MbistHarness(Module):
    """A real March C- controller in front of the macro's BIST port.

    The controller owns ``A_BIST_*`` and reads the macro's ``A_DOUT``; the BIST
    clock is the system clock here, because a controller and the array it tests
    have to share one clock for the sequence to be deterministic.
    """

    def __init__(self):
        self.clock_domains.cd_sys = ClockDomain()
        self.submodules.master = WishboneMasterFixture()
        self.submodules.ctrl = MarchCController()
        self.submodules.sram = WishboneSRAM(instance="u_sram", rst=self.cd_sys.rst,
                                            bist=self.ctrl.bist)
        self.comb += [
            self.ctrl.bist.clk.eq(self.cd_sys.clk),
            # this harness has no CSR layer: the controller asks for the array
            # while a start is pending or a run is in progress, and the wrapper
            # grants it only when the functional master is idle
            self.ctrl.bist.req.eq(self.ctrl.start | self.ctrl.busy),
            self.ctrl.dout.eq(self.sram.dout),
            _wire(self.master.bus, self.sram.bus),
        ]
        self.obs_ack = Signal()
        self.obs_err = Signal()
        self.obs_dout = Signal(32)
        self.comb += [
            self.obs_ack.eq(self.sram.bus.ack),
            self.obs_err.eq(self.sram.bus.err),
            self.obs_dout.eq(self.sram.bus.dat_r),
        ]


class MbistCSRHarness(Module):
    """`MbistCSR` in front of the macro, started the way software starts it.

    Two clock domains on purpose: the CSR bank and the Wishbone fixture stay on
    ``sys_clk``, the March engine and the macro's ``A_BIST_CLK`` run on
    ``bist_clk``, and the two periods are unrelated.  An integer ratio would hide
    a handshake that only works when one clock is a multiple of the other.

    The start register is written through the storage's own write path (``wr_stb``
    is what the CSR bank asserts after address decode, and the flop below it is
    the real one), not by forcing the register's output from the testbench: a
    test that drives a flop's output proves nothing about software reaching it.
    """

    def __init__(self):
        self.clock_domains.cd_sys = ClockDomain()
        self.clock_domains.cd_bist = ClockDomain()
        self.submodules.master = WishboneMasterFixture()
        self.submodules.mbist = MbistCSR(bist_clock_domain="bist",
                                         with_fault_inject=True)
        self.submodules.sram = WishboneSRAM(instance="u_sram", rst=self.cd_sys.rst,
                                            bist=self.mbist.bist)
        # There is no CSR bank in a harness, so the two calls the bank makes are
        # made here instead: finalising the storage is what creates its write
        # path, and adding it as a submodule is what puts that path in the
        # netlist -- a CSR assigned to an ordinary attribute is not collected.
        self.mbist._start.finalize(32, "big")
        self.submodules += self.mbist._start
        (start_csr,) = self.mbist._start.simple_csrs
        # named ports, because migen would otherwise call them after the CSR
        # object it happens to have created
        self.csr_start_wr = Signal(name="csr_start_wr")
        self.csr_start_data = Signal(name="csr_start_data")
        self.comb += [
            start_csr.wr_stb.eq(self.csr_start_wr),
            start_csr.wr_data.eq(self.csr_start_data),
        ]

        self.obs_status = Signal(5)
        self.obs_errors = Signal(16)
        self.obs_fail = Signal(ADDR_WIDTH + 3)
        self.obs_fail_bits = Signal(WIDTH)
        self.obs_cpu_hold = Signal()
        self.obs_bist_en = Signal()
        self.obs_ack = Signal()
        self.obs_err = Signal()
        self.obs_dout = Signal(32)
        self.comb += [
            self.cd_bist.rst.eq(self.cd_sys.rst),
            self.mbist.bist.clk.eq(self.cd_bist.clk),
            self.mbist.dout.eq(self.sram.dout),
            _wire(self.master.bus, self.sram.bus),
            self.obs_status.eq(self.mbist._status.status),
            self.obs_errors.eq(self.mbist._errors.status),
            self.obs_fail.eq(self.mbist._fail.status),
            self.obs_fail_bits.eq(self.mbist._fail_bits.status),
            self.obs_cpu_hold.eq(self.mbist.cpu_hold),
            self.obs_bist_en.eq(self.mbist.bist.en),
            self.obs_ack.eq(self.sram.bus.ack),
            self.obs_err.eq(self.sram.bus.err),
            self.obs_dout.eq(self.sram.bus.dat_r),
        ]


def _ios(harness):
    m = harness.master
    signals = {
        harness.cd_sys.clk, harness.cd_sys.rst,
        m.cmd_valid, m.cmd_ready, m.cmd_adr, m.cmd_we, m.cmd_dat, m.cmd_sel,
        m.cmd_abort, m.cmd_hold_cyc, m.done, m.aborted, m.resp_err, m.resp_dat,
    }
    if hasattr(harness, "ctrl"):
        c = harness.ctrl
        signals |= {
            c.start, c.busy, c.done, c.failed, c.errors,
            c.first_fail_addr, c.first_fail_phase,
            # the live 2D view an on-chip BIRA/BISR analyzer consumes
            c.fail_valid, c.fail_addr, c.fail_bitmask,
            harness.obs_ack, harness.obs_err, harness.obs_dout,
        }
        if hasattr(c, "fault_enable"):
            signals |= {c.fault_enable, c.fault_addr}
    if hasattr(harness, "bist"):
        b = harness.bist
        signals |= {
            harness.bist_clk, b.en, b.men, b.wen, b.ren, b.adr, b.din, b.bm,
            harness.obs_ack, harness.obs_err, harness.obs_dout,
        }
    if hasattr(harness, "mbist"):
        m = harness.mbist
        signals |= {
            harness.cd_bist.clk,
            harness.csr_start_wr, harness.csr_start_data,
            harness.obs_status, harness.obs_errors, harness.obs_fail,
            harness.obs_fail_bits, harness.obs_cpu_hold, harness.obs_bist_en,
            m.ctrl.fault_enable, m.ctrl.fault_addr,
        }
    if hasattr(harness, "obs_cyc"):
        signals |= {
            harness.obs_cyc, harness.obs_stb, harness.obs_ack, harness.obs_err,
            harness.obs_adr, harness.obs_we, harness.obs_sel, harness.obs_dat_w,
            harness.obs_dat_r,
        }
    return signals


def harness_verilog(kind, read_only=False, build_dir=None):
    """Elaborate a harness and write <build_dir>/<toplevel>.v. Returns the path."""
    if kind == "single":
        harness = SingleSRAMHarness(read_only=read_only)
        name = "sram_harness"
    elif kind == "soc":
        harness = SoCHarness()
        name = "soc_harness"
    elif kind == "bist":
        harness = BistHarness()
        name = "bist_harness"
    elif kind == "mbist":
        harness = MbistHarness()
        name = "mbist_harness"
    elif kind == "mbist_csr":
        harness = MbistCSRHarness()
        name = "mbist_csr_harness"
    else:
        raise ValueError(kind)
    output = verilog.convert(harness, ios=_ios(harness), name=name)
    path = Path(build_dir) / f"{name}.v"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(output.main_source, encoding="utf-8")
    return path
