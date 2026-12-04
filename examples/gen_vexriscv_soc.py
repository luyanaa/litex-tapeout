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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from migen import ClockDomain, Constant
from litex import get_data_mod
from litex.build.generic_platform import Pins, Subsignal
from litex.soc.integration.soc import SoCCore, SoCRegion
from litex.soc.cores.cpu.vexriscv.core import CPU_VARIANTS

from litex_tapeout.build import ASICPlatform
from litex_tapeout.ip.ihp_sram import WishboneSRAM, blackbox_verilog
from litex_tapeout.ip.mbist import MbistCSR


VARIANT = "minimal"


#: Test-clock period, in ns, used as a first-pass constraint only.
#:
#: A March run is paced by the tester, not by the system PLL: the real number
#: comes from the ATE/JTAG interface contract, and a slower clock costs test time
#: while a faster one costs shift-power and IR drop.  25 MHz is a placeholder that
#: makes the domain real enough to constrain and to time.
BIST_CLOCK_PERIOD_NS = 40


class VexRiscvSoC(SoCCore):
    def __init__(self, platform, clk, rst, with_mbist=False, test_mode=None,
                 mbist_start=None, bist_clk=None):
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
                # One reset for both domains.  A March run cannot be started
                # before reset is released, and a reset synchroniser in the BIST
                # domain is still an open item -- see docs/dft_integration.md.
                self.cd_bist.rst.eq(rst),
            ]
        SoCCore.__init__(self, platform, int(50e6),
            cpu_type="vexriscv", cpu_variant=VARIANT,
            integrated_rom_size=0, integrated_sram_size=0,
            uart_name="serial", uart_baudrate=115200,
            ident="")

        # LiteX drives the reset vector through a Signal with a reset value.
        # ASICPlatform emits no initializers, so use a constant instead.
        self.cpu.cpu_params["i_externalResetVector"] = Constant(0, 32)

        # March C- controllers first: the adapters take their BIST port at
        # construction time, so an adapter built without one would be tied off.
        if with_mbist:
            self.submodules.mbist_rom = MbistCSR(
                bist_clock_domain=self.mbist_bist_clock_domain)
            self.submodules.mbist_ram = MbistCSR(
                bist_clock_domain=self.mbist_bist_clock_domain)

        self.submodules.rom = WishboneSRAM(
            instance="u_rom", read_only=True, rst=rst,
            bist=self.mbist_rom.bist if with_mbist else None)
        self.bus.add_slave("rom", self.rom.bus,
            region=SoCRegion(origin=self.cpu.mem_map["rom"], size=4096, mode="rx"))
        self.submodules.ram = WishboneSRAM(
            instance="u_ram", read_only=False, rst=rst,
            bist=self.mbist_ram.bist if with_mbist else None)
        self.bus.add_slave("sram", self.ram.bus,
            region=SoCRegion(origin=self.cpu.mem_map["sram"], size=4096, mode="rwx"))

        if with_mbist:
            self.mbist_controllers = {
                "mbist_rom": ("rom", self.mbist_rom, self.rom),
                "mbist_ram": ("ram", self.mbist_ram, self.ram),
            }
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
            if test_mode is not None and mbist_start is not None:
                # a pad-driven run needs no firmware at all (DFT-009); it is
                # gated by test mode so a functional boot cannot trigger it
                self.comb += [ctrl.external_start.eq(mbist_start & test_mode)
                              for _name, ctrl, _sram in
                              self.mbist_controllers.values()]
            else:
                self.comb += [ctrl.external_start.eq(0)
                              for _name, ctrl, _sram in
                              self.mbist_controllers.values()]
            # While an array is owned by BIST the CPU must not fetch from it:
            # hold the core in reset for the whole run.  SoCCore already drives
            # cpu.reset from the SoCController's soc_rst/cpu_rst, and a second
            # assignment would replace it (the last combinational assignment
            # wins), so the same terms are repeated here and the hold is added
            # to them rather than substituted for them.
            soc_reset = (getattr(getattr(self, "ctrl", None), "soc_rst", 0)
                         | getattr(getattr(self, "ctrl", None), "cpu_rst", 0))
            self.comb += self.cpu.reset.eq(
                soc_reset | self.mbist_rom.cpu_hold | self.mbist_ram.cpu_hold)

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

    def _finalize_bus(self):
        # Wishbone2CSR does not drive ERR; the CSR bridge is created during
        # finalization, so tie it here rather than before SoCCore.__init__.
        super()._finalize_bus()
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
    summary["cpu_hold"] = "cpu.reset held while any controller is busy" if summary["macros"] else None
    domain = getattr(soc, "mbist_bist_clock_domain", None)
    summary["bist_clock_domain"] = domain or "sys"
    summary["bist_clock"] = (
        "bist_clk pad, March engine and A_BIST_CLK in the bist domain"
        if domain else "sys (generated without a bist_clk pad)")
    summary["bist_handshake"] = (
        "start: sys toggle -> 2FF -> edge in bist; result: done toggle -> 2FF -> "
        "snapshot of errors/fail/mask in sys" if domain else "none (one clock)")
    path = build_dir / "mbist.json"
    path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return path


def main():
    io = [
        ("sys_clk", 0, Pins(1)),
        ("sys_rst", 0, Pins(1)),
        ("serial", 0, Subsignal("tx", Pins(1)), Subsignal("rx", Pins(1))),
    ]
    build_dir = Path(os.environ.get(
        "LITEX_TAPEOUT_VEXRISCV_DIR", "build/ihp130/vexriscv")).resolve()
    build_dir.mkdir(parents=True, exist_ok=True)

    with_mbist = os.environ.get("LITEX_TAPEOUT_WITH_MBIST", "0").lower() in (
        "1", "true", "yes")
    if with_mbist:
        # pads, not firmware: a March run has to be startable before boot, and the
        # test clock has to come from the tester rather than from the PLL
        io += [
            ("test_mode", 0, Pins(1)),
            ("mbist_start", 0, Pins(1)),
            ("bist_clk", 0, Pins(1)),
        ]

    platform = ASICPlatform(io=io, name="vexriscv")
    clk = platform.request("sys_clk")
    rst = platform.request("sys_rst")
    platform.add_period_constraint(clk, 20, name="sys")
    bist_clk = None
    if with_mbist:
        bist_clk = platform.request("bist_clk")
        platform.add_period_constraint(bist_clk, BIST_CLOCK_PERIOD_NS, name="bist")
        # The two clocks are unrelated, and the only paths between them are the
        # MBIST handshake: toggles through two flops.  This is a timing exception,
        # not CDC evidence -- the evidence is tests/test_mbist_clock_domain.py.
        platform.add_false_path_constraint(clk, bist_clk)
        platform.add_false_path_constraint(bist_clk, clk)
    soc = VexRiscvSoC(
        platform, clk, rst, with_mbist=with_mbist,
        test_mode=platform.request("test_mode") if with_mbist else None,
        mbist_start=platform.request("mbist_start") if with_mbist else None,
        bist_clk=bist_clk)

    platform.build(soc, build_dir=str(build_dir), build_name="vexriscv", run=False)
    cpu_file = _prepare_cpu(build_dir)
    (build_dir / "sram_bb.v").write_text(blackbox_verilog(), encoding="utf-8")
    print(f"generated {build_dir / 'vexriscv.v'}")
    print(f"generated {cpu_file}")
    print(f"generated {build_dir / 'sram_bb.v'}")
    if with_mbist:
        print(f"generated {_write_mbist_summary(soc, build_dir)}")


if __name__ == "__main__":
    main()
