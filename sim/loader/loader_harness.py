"""Cocotb harnesses for the hardware SRAM loader.

Two toplevels are provided:

- ``loader_stream_harness``: ``WishboneStreamLoader`` fed through plain byte
  stream ports (``in_*``/``out_*``).  This is the shape a LiteX UART PHY
  connects to (``phy.source`` -> ``in_*``, ``phy.sink`` -> ``out_*``).
- ``loader_spi_harness``: the same loader behind ``SPISlaveByteStream``, so the
  test drives real SPI pins (``sck``/``cs_n``/``mosi``/``miso``).

Both drive a ``WishboneSRAM`` built on the official IHP
``RM_IHPSG13_1P_1024x32_c2_bm_bist`` macro model, i.e. the write path is
exercised end to end (loader -> Wishbone -> adapter -> SRAM macro -> read back
through the loader).
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from migen import ClockDomain, Module, Signal  # noqa: E402
from litex.gen.fhdl import verilog  # noqa: E402
from litex.soc.interconnect import wishbone  # noqa: E402

from litex_tapeout.ip.ihp_sram import WishboneSRAM  # noqa: E402
from litex_tapeout.ip.loader import SPISlaveByteStream, WishboneStreamLoader  # noqa: E402

_M_TO_S = ("adr", "dat_w", "sel", "cyc", "stb", "we")
_S_TO_M = ("dat_r", "ack", "err")


def _wire(master_bus, slave_bus):
    return ([getattr(slave_bus, name).eq(getattr(master_bus, name)) for name in _M_TO_S] +
            [getattr(master_bus, name).eq(getattr(slave_bus, name)) for name in _S_TO_M])


class _LoaderBase(Module):
    def __init__(self, *, adr_limit=None):
        self.clock_domains.cd_sys = ClockDomain()
        rst = self.cd_sys.rst
        self.bus = wishbone.Interface(data_width=32, address_width=32, addressing="word")
        self.flush = Signal()  # driven by the SPI front-end, 0 for the stream port
        self.submodules.loader = WishboneStreamLoader(self.bus, rst=rst, flush=self.flush,
                                                      adr_limit=adr_limit)
        self.submodules.sram = WishboneSRAM(instance="u_sram", read_only=False, rst=rst)
        self.comb += _wire(self.bus, self.sram.bus)


class LoaderStreamHarness(_LoaderBase):
    def __init__(self, *, adr_limit=None):
        _LoaderBase.__init__(self, adr_limit=adr_limit)
        # Observation ports: the loader FSM state and the Wishbone handshake,
        # so a failing cocotb test can report where the transaction stopped.
        self.obs_state = Signal(3)
        self.obs_ridx = Signal(3)
        self.obs_cyc = Signal()
        self.obs_ack = Signal()
        # The word address the loader actually drove: the only way to prove that
        # all four frame address bytes reached the bus instead of wrapping.
        self.obs_adr = Signal(32)
        self.in_valid = Signal()
        self.in_data = Signal(8)
        self.in_ready = Signal()
        self.out_valid = Signal()
        self.out_data = Signal(8)
        self.out_ready = Signal()
        self.comb += [
            self.loader.source.valid.eq(self.in_valid),
            self.loader.source.data.eq(self.in_data),
            self.in_ready.eq(self.loader.source.ready),
            self.out_valid.eq(self.loader.sink.valid),
            self.out_data.eq(self.loader.sink.data),
            self.loader.sink.ready.eq(self.out_ready),
            self.obs_state.eq(self.loader.state),
            self.obs_ridx.eq(self.loader.ridx),
            self.obs_cyc.eq(self.bus.cyc),
            self.obs_ack.eq(self.bus.ack),
            self.obs_adr.eq(self.bus.adr),
        ]


class LoaderSPIHarness(_LoaderBase):
    def __init__(self):
        _LoaderBase.__init__(self)
        self.sck = Signal()
        self.cs_n = Signal(reset=1)
        self.mosi = Signal()
        self.miso = Signal()
        self.miso_oe = Signal()
        self.submodules.spi = SPISlaveByteStream(self.sck, self.cs_n, self.mosi, self.miso)
        # A chip-select window is a frame window: abort any frame that the
        # master left unfinished in the previous window.
        self.comb += self.flush.eq(self.spi.cs_fall)
        self.comb += [
            self.miso_oe.eq(self.spi.miso_oe),
            self.loader.source.valid.eq(self.spi.source.valid),
            self.loader.source.data.eq(self.spi.source.data),
            self.spi.source.ready.eq(self.loader.source.ready),
            self.spi.sink.valid.eq(self.loader.sink.valid),
            self.spi.sink.data.eq(self.loader.sink.data),
            self.loader.sink.ready.eq(self.spi.sink.ready),
        ]


def harness_verilog(kind, build_dir=None):
    """Elaborate a loader harness and write <build_dir>/<toplevel>.v."""
    if kind in ("stream", "window"):
        # "window" is the same toplevel with the loader's address limit driven
        # down, so the access-control path is exercised through real RTL.
        harness = LoaderStreamHarness(adr_limit=0x100 if kind == "window" else None)
        name = "loader_stream_harness" if kind == "stream" else "loader_window_harness"
        ios = {harness.cd_sys.clk, harness.cd_sys.rst,
               harness.in_valid, harness.in_data, harness.in_ready,
               harness.out_valid, harness.out_data, harness.out_ready,
               harness.obs_state, harness.obs_ridx, harness.obs_cyc, harness.obs_ack,
               harness.obs_adr}
    elif kind == "spi":
        harness = LoaderSPIHarness()
        name = "loader_spi_harness"
        ios = {harness.cd_sys.clk, harness.cd_sys.rst,
               harness.sck, harness.cs_n, harness.mosi, harness.miso,
               harness.miso_oe}
    else:
        raise ValueError(kind)
    output = verilog.convert(harness, ios=ios, name=name)
    path = Path(build_dir) / f"{name}.v"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(output.main_source, encoding="utf-8")
    return path
