#!/usr/bin/env python3
"""VexRiscv SoC that executes from external SPI flash (LiteSPI XIP) and loads
its SRAM image over a hardware loader.

IHP SG13G2 provides no on-chip ROM macro, so there is no place for boot code
inside the ASIC.  This SoC replaces the ROM with the two mechanisms that the
off-chip world provides:

* **XIP (A)**: ``LiteSPI`` memory-mapped mode maps the SPI NOR flash at the CPU
  reset vector (0x00000000).  The MMAP core keeps chip select asserted for
  sequential accesses, so instruction fetches stream out of the flash without a
  per-access command/address overhead.  ``with_master=True`` also exposes the
  LiteSPI register interface, which is how the flash is erased/programmed from
  software.
* **Loader (B)**: :class:`litex_tapeout.ip.loader.WishboneStreamLoader` is a
  Wishbone *master* driven by a byte stream.  Here the stream comes from a
  dedicated UART PHY (the LiteX ``RS232PHY``, the core that the standalone
  LiteUART project wraps): a host sends ``0xA5 | cmd | adr | data`` frames and
  the loader writes them into the IHP SRAM macro, entirely in hardware, without
  CPU or firmware.  The same loader can be driven by an SPI slave front-end
  (``SPISlaveByteStream``) when the board has no spare UART.

The SRAM is the ``RM_IHPSG13_1P_1024x32_c2_bm_bist`` macro through
``WishboneSRAM``, so the loader path is the same one that the cocotb regression
checks against the official IHP behavioral model.
"""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# LiteSPI is vendored as a submodule; it is importable without installation.
sys.path.insert(0, str(ROOT / "deps" / "litespi"))

from migen import ClockDomain, Constant
from litex.soc.interconnect import wishbone
from litex import get_data_mod
from litex.build.generic_platform import Pins, Subsignal
from litex.soc.cores.cpu.vexriscv.core import CPU_VARIANTS
from litex.soc.cores.uart import RS232PHY
from litex.soc.integration.soc import SoCCore, SoCRegion

from litespi import LiteSPI
from litespi.modules import GD25Q16
from litespi.opcodes import SpiNorFlashOpCodes as Codes
from litespi.phy.generic import LiteSPIPHY

from litex_tapeout.build import ASICPlatform
from litex_tapeout.ip.ihp_sram import WishboneSRAM, blackbox_verilog
from litex_tapeout.ip.loader import WishboneStreamLoader

VARIANT = "minimal"
SYS_CLK_FREQ = int(50e6)
UART_BAUDRATE = 115200
SPI_DIVISOR = 4                      # SCK = sys_clk / 4 = 12.5 MHz
FLASH_MODULE = "GD25Q16"             # 16 Mib (2 MiB), x1 pads
FLASH_SIZE = GD25Q16.total_size


class LiteSPIXIPSoC(SoCCore):
    def __init__(self, platform, clk, rst):
        self.clock_domains.cd_sys = ClockDomain()
        self.comb += [
            self.cd_sys.clk.eq(clk),
            self.cd_sys.rst.eq(rst),
        ]
        SoCCore.__init__(self, platform, SYS_CLK_FREQ,
            cpu_type="vexriscv", cpu_variant=VARIANT,
            integrated_rom_size=0, integrated_sram_size=0,
            uart_name="serial", uart_baudrate=UART_BAUDRATE,
            ident="")

        # (A) External SPI flash, memory-mapped at the reset vector ------------
        # LiteX drives the reset vector through a Signal with a reset value;
        # ASICPlatform emits no initializers, so use a constant instead.
        self.cpu.cpu_params["i_externalResetVector"] = Constant(0, 32)

        self.submodules.spiflash_phy = LiteSPIPHY(
            pads            = platform.request("spiflash"),
            flash           = GD25Q16(Codes.READ_1_1_1),
            device          = "generic",
            clock_domain    = "sys",
            default_divisor = SPI_DIVISOR,
        )
        self.submodules.spiflash = LiteSPI(
            phy             = self.spiflash_phy,
            with_mmap       = True,
            with_master     = True,
            with_csr        = True,
            with_mmap_write = False,   # flash writes go through the LiteSPI master
        )
        self.bus.add_slave("spiflash", self.spiflash.bus,
            region=SoCRegion(origin=self.cpu.mem_map["rom"], size=FLASH_SIZE, mode="rx"))

        # (B) SRAM + hardware loader ------------------------------------------
        self.submodules.ram = WishboneSRAM(instance="u_ram", read_only=False, rst=rst)
        self.bus.add_slave("sram", self.ram.bus,
            region=SoCRegion(origin=self.cpu.mem_map["sram"], size=4096, mode="rwx"))

        self.submodules.uart_loader = RS232PHY(
            platform.request("serial_loader"), SYS_CLK_FREQ, UART_BAUDRATE)
        self.submodules.loader = WishboneStreamLoader(
            wishbone.Interface(data_width=32, address_width=32, addressing="word"), rst=rst)
        self.bus.add_master(master=self.loader.bus)
        self.comb += [
            self.loader.source.valid.eq(self.uart_loader.source.valid),
            self.loader.source.data.eq(self.uart_loader.source.data),
            self.uart_loader.source.ready.eq(self.loader.source.ready),
            self.uart_loader.sink.valid.eq(self.loader.sink.valid),
            self.uart_loader.sink.data.eq(self.loader.sink.data),
            self.loader.sink.ready.eq(self.uart_loader.sink.ready),
            # The UART feed is a continuous byte stream with no transport
            # window boundary, so the loader's frame abort stays unused.
            self.loader.flush.eq(0),
        ]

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
        ("serial_loader", 0, Subsignal("tx", Pins(1)), Subsignal("rx", Pins(1))),
        ("spiflash", 0,
            Subsignal("clk",  Pins(1)),
            Subsignal("cs_n", Pins(1)),
            Subsignal("mosi", Pins(1)),
            Subsignal("miso", Pins(1)),
        ),
    ]
    build_dir = Path(os.environ.get(
        "LITEX_TAPEOUT_LITESPI_DIR", "build/ihp130/litespi")).resolve()
    build_dir.mkdir(parents=True, exist_ok=True)

    platform = ASICPlatform(io=io, name="litespi")
    clk = platform.request("sys_clk")
    rst = platform.request("sys_rst")
    platform.add_period_constraint(clk, 20, name="sys")
    soc = LiteSPIXIPSoC(platform, clk, rst)

    platform.build(soc, build_dir=str(build_dir), build_name="litespi", run=False)
    cpu_file = _prepare_cpu(build_dir)
    (build_dir / "sram_bb.v").write_text(blackbox_verilog(), encoding="utf-8")
    print(f"generated {build_dir / 'litespi.v'}")
    print(f"generated {cpu_file}")
    print(f"generated {build_dir / 'sram_bb.v'}")


if __name__ == "__main__":
    main()
