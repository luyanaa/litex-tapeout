"""CPU-less FPGA chipset: the far end of a LiteChipLink.

The system this belongs to has one LiteX description and two physical targets:
an ASIC with the CPU, and an FPGA with the memory, the console and the storage.
Nothing about the FPGA side needs a processor: its job is to *be memory* and to
answer the ASIC's accesses, so the SoC here is a ``SoCCore`` without a CPU, with
one extra bus master — the link target.

Two address decisions matter, and both are made here so the software map and the
link map cannot drift apart:

* the FPGA memory the ASIC may touch sits at a fixed link-visible origin
  (``FPGA_MEMORY_BASE``), and the same address is used on both dies.  The link
  carries local addresses, so no translation table exists to get wrong;
* the CSR window stays where LiteX puts it, and the contract *reports* the value
  from ``soc.csr_regions`` instead of assuming it.

A CPU-less SoC also removes the boot-order trap: this side has nothing to
initialise before the link trains, so the ASIC can probe it straight after reset.
"""

import json
from pathlib import Path

from migen import ClockDomain, Signal

from litex.build.generic_platform import GenericPlatform
from litex.soc.integration.soc import SoCRegion
from litex.soc.integration.soc_core import SoCCore
from litex.soc.interconnect import stream, wishbone
from litex.soc.interconnect.csr import AutoCSR

from litex_tapeout.ip.chiplink import (
    ChipLinkTarget, LINK_DATA_WIDTH, protocol_contract,
)


FPGA_MEMORY_BASE = 0x8000_0000
FPGA_CSR_BASE = 0xF000_0000
FPGA_SRAM_SIZE = 0x8000          # 32 KiB, the part of the window that exists
FPGA_IDENT = "LiteX FPGA chipset"


class ChipsetPlatform(GenericPlatform):
    """A platform with no vendor toolchain: the FPGA target supplies the pads.

    Pinned LiteX requires a platform object even when nothing requests a pad
    (``LiteXSoC`` reads ``platform.name``), so the standalone generator and the
    tests hand it this one and emit Verilog themselves.
    """

    def __init__(self, io=(), name="chipset"):
        super().__init__("GENERIC_FPGA", list(io), [], name)
        self.toolchain = None


class ChipsetSoC(SoCCore):
    """CPU-less SoC whose bus is driven by a LiteChipLink target.

    ``chiplink_tx``/``chiplink_rx`` are the two word streams of the link (they
    become the board-level pins); ``clk``/``rst`` are only generated when no
    platform provides them, which is what the standalone generator uses.
    """

    def __init__(self, platform=None, sys_clk_freq=int(50e6), target_id=1,
                 sram_size=FPGA_SRAM_SIZE, memory_base=FPGA_MEMORY_BASE,
                 csr_base=FPGA_CSR_BASE, with_ctrl=True, ident=FPGA_IDENT,
                 **kwargs):
        self.chipset_platform = platform
        if platform is None:
            platform = ChipsetPlatform()
        SoCCore.__init__(self, platform, sys_clk_freq,
                         cpu_type=None,
                         integrated_rom_size=0,
                         integrated_sram_size=0,
                         bus_data_width=32,
                         csr_data_width=32,
                         with_uart=False,
                         with_timer=False,
                         with_ctrl=with_ctrl,
                         ident=ident,
                         **kwargs)

        # The CSR window is the one thing a CPU-less SoC gets wrong by default:
        # ``CPUNone.mem_map`` puts it at 0x0, which is the ASIC's reset vector, so
        # a link-reachable register bank would sit on top of it.  Pinned LiteX
        # takes the origin from ``SoC.mem_map`` (soc.py:1738/2022), so an
        # instance override is enough and no CPU class is touched.
        self.cpu.mem_map = dict(self.cpu.mem_map, csr=csr_base)
        self.mem_map["csr"] = csr_base

        # ---- board-level clock and reset (standalone use) -------------------
        # A real FPGA target supplies these through its CRG; without a platform
        # the generator owns the domain so the design is self-contained.
        if self.chipset_platform is None:
            self.clock_domains.cd_sys = ClockDomain("sys")
            self.clk = Signal(name="sys_clk")
            self.rst = Signal(name="sys_rst")
            self.comb += [self.cd_sys.clk.eq(self.clk),
                          self.cd_sys.rst.eq(self.rst)]

        # ---- the link ------------------------------------------------------
        self.chiplink_tx = stream.Endpoint([("data", LINK_DATA_WIDTH)],
                                           name="chiplink_tx")
        self.chiplink_rx = stream.Endpoint([("data", LINK_DATA_WIDTH)],
                                           name="chiplink_rx")
        self.submodules.chiplink = ChipLinkTarget(
            self.chiplink_tx, self.chiplink_rx,
            wishbone.Interface(data_width=32, adr_width=30),
            target_id=target_id)
        self.bus.add_master(name="chiplink", master=self.chiplink.bus)

        # ---- the memory the ASIC boots from --------------------------------
        self.sram = wishbone.SRAM(sram_size)
        self.bus.add_slave(
            "chipset_sram", self.sram.bus,
            region=SoCRegion(origin=memory_base, size=sram_size))
        self.memory_base = memory_base
        self.sram_size = sram_size

    # -- the contract the rest of the system reads ---------------------------
    def link_contract(self):
        """The link description, with the windows this die actually serves."""

        contract = protocol_contract()
        contract.update({
            "role": "target",
            "target_id": self.chiplink.target_id,
            "sys_clk_freq": self.sys_clk_freq,
            "windows": self.memory_windows(),
        })
        return contract

    def memory_windows(self):
        """``(name, origin, size)`` for every region reachable over the link.

        Taken from the finalized bus, so a window that exists in the hardware is
        the only kind that can be advertised.
        """

        windows = []
        for name, region in sorted(self.mem_regions.items()):
            windows.append((name, region.origin, region.size))
        return windows


def emit_artifacts(soc, directory, with_verilog=True):
    """Write the files the other layers consume; returns the written paths."""

    from litex.soc.integration import export

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    written = {}

    def write(name, text):
        path = directory / name
        path.write_text(text, encoding="utf-8")
        written[name] = path

    if with_verilog:
        from litex.gen.fhdl import verilog as litex_verilog

        ios = {soc.clk, soc.rst,
               soc.chiplink_tx.valid, soc.chiplink_tx.ready,
               soc.chiplink_tx.data,
               soc.chiplink_rx.valid, soc.chiplink_rx.ready,
               soc.chiplink_rx.data}
        output = litex_verilog.convert(soc, ios=ios, name="chipset")
        write("chipset.v", output.main_source)
        # memories carry their init image as a separate file; without it the
        # Verilog has a dangling ``$readmemh`` and no tool can read it
        for data_name, data in (output.data_files or {}).items():
            write(data_name, data)

    # the pinned exporters take the maps explicitly and return text, not dicts
    csr_json = export.get_csr_json(soc, soc.csr_regions, soc.constants,
                                   soc.mem_regions)
    write("csr.json", csr_json + "\n")
    write("csr.csv", export.get_csr_csv(soc, soc.csr_regions, soc.constants,
                                        soc.mem_regions))
    write("csr.h", export.get_csr_header(soc.csr_regions, soc.constants))
    write("soc.h", export.get_soc_header(soc.constants))
    write("mem.h", export.get_mem_header(soc.mem_regions))
    write("link_contract.json",
          json.dumps(soc.link_contract(), indent=2) + "\n")
    write("memory_map.json", json.dumps(
        {"windows": [{"name": name, "origin": origin, "size": size}
                     for name, origin, size in soc.memory_windows()]},
        indent=2) + "\n")
    return written
