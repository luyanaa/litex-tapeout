"""Build the cocotb harness Verilog for WishboneSRAM + the IHP SRAM model.

The harness is a plain migen/litex elaboration of
``litex_tapeout.ip.ihp_sram.WishboneSRAM`` with top-level Wishbone ports,
so cocotb can drive it directly.  The SRAM macro itself is supplied at
compile time from the PDK behavioral model (see run_sram_tb.py).
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from migen import ClockDomain, Module, Signal  # noqa: E402
from litex.gen.fhdl import verilog  # noqa: E402

from litex_tapeout.ip.ihp_sram import WishboneSRAM  # noqa: E402


class WishboneSRAMHarness(Module):
    """WishboneSRAM with plain top-level ports for cocotb."""

    def __init__(self, read_only=False):
        self.clock_domains.cd_sys = ClockDomain()
        self.submodules.dut = WishboneSRAM(
            instance="u_sram", read_only=read_only, rst=self.cd_sys.rst)
        bus = self.dut.bus
        self.cyc = Signal()
        self.stb = Signal()
        self.we = Signal()
        self.adr = Signal(32)
        self.dat_w = Signal(32)
        self.sel = Signal(4)
        self.ack = Signal()
        self.err = Signal()
        self.dat_r = Signal(32)
        self.comb += [
            bus.cyc.eq(self.cyc),
            bus.stb.eq(self.stb),
            bus.we.eq(self.we),
            bus.adr.eq(self.adr),
            bus.dat_w.eq(self.dat_w),
            bus.sel.eq(self.sel),
            self.ack.eq(bus.ack),
            self.err.eq(bus.err),
            self.dat_r.eq(bus.dat_r),
        ]

    def ios(self):
        return {
            self.cyc, self.stb, self.we, self.adr, self.dat_w, self.sel,
            self.ack, self.err, self.dat_r, self.cd_sys.clk, self.cd_sys.rst,
        }


def harness_verilog(read_only=False, build_dir=None, name="sram_harness"):
    """Elaborate the harness and write <build_dir>/<name>.v. Returns the path."""
    harness = WishboneSRAMHarness(read_only=read_only)
    output = verilog.convert(harness, ios=harness.ios(), name=name)
    path = Path(build_dir) / f"{name}.v"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(output.main_source, encoding="utf-8")
    return path
