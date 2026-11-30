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


VARIANT = "minimal"


class VexRiscvSoC(SoCCore):
    def __init__(self, platform, clk, rst):
        self.clock_domains.cd_sys = ClockDomain()
        self.comb += [
            self.cd_sys.clk.eq(clk),
            self.cd_sys.rst.eq(rst),
        ]
        SoCCore.__init__(self, platform, int(50e6),
            cpu_type="vexriscv", cpu_variant=VARIANT,
            integrated_rom_size=0, integrated_sram_size=0,
            uart_name="serial", uart_baudrate=115200,
            ident="")

        # LiteX drives the reset vector through a Signal with a reset value.
        # ASICPlatform emits no initializers, so use a constant instead.
        self.cpu.cpu_params["i_externalResetVector"] = Constant(0, 32)

        self.submodules.rom = WishboneSRAM(instance="u_rom", read_only=True, rst=rst)
        self.bus.add_slave("rom", self.rom.bus,
            region=SoCRegion(origin=self.cpu.mem_map["rom"], size=4096, mode="rx"))
        self.submodules.ram = WishboneSRAM(instance="u_ram", read_only=False, rst=rst)
        self.bus.add_slave("sram", self.ram.bus,
            region=SoCRegion(origin=self.cpu.mem_map["sram"], size=4096, mode="rwx"))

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


def main():
    io = [
        ("sys_clk", 0, Pins(1)),
        ("sys_rst", 0, Pins(1)),
        ("serial", 0, Subsignal("tx", Pins(1)), Subsignal("rx", Pins(1))),
    ]
    build_dir = Path(os.environ.get(
        "LITEX_TAPEOUT_VEXRISCV_DIR", "build/ihp130/vexriscv")).resolve()
    build_dir.mkdir(parents=True, exist_ok=True)

    platform = ASICPlatform(io=io, name="vexriscv")
    clk = platform.request("sys_clk")
    rst = platform.request("sys_rst")
    platform.add_period_constraint(clk, 20, name="sys")
    soc = VexRiscvSoC(platform, clk, rst)

    platform.build(soc, build_dir=str(build_dir), build_name="vexriscv", run=False)
    cpu_file = _prepare_cpu(build_dir)
    (build_dir / "sram_bb.v").write_text(blackbox_verilog(), encoding="utf-8")
    print(f"generated {build_dir / 'vexriscv.v'}")
    print(f"generated {cpu_file}")
    print(f"generated {build_dir / 'sram_bb.v'}")


if __name__ == "__main__":
    main()
