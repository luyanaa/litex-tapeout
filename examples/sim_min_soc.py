#!/usr/bin/env python3
"""Build and run a CPU-less LiteX SoC for a bounded Verilator simulation."""

import os

from migen import ClockDomain, Finish, If, Signal

from litex.build.generic_platform import Pins
from litex.build.sim.config import SimConfig
from litex.soc.integration.builder import Builder
from litex.soc.integration.soc_core import SoCMini


class BaseSoC(SoCMini):
    def __init__(self):
        from litex.build.sim import SimPlatform

        platform = SimPlatform("SIM", [("sys_clk", 0, Pins(1))])
        super().__init__(platform, clk_freq=int(1e6),
            integrated_sram_size=0x1000,
            integrated_main_ram_size=0,
            with_uart=False,
            with_timer=False)
        self.cd_sys = ClockDomain()
        self.comb += [
            self.cd_sys.clk.eq(platform.request("sys_clk")),
            platform.trace.eq(1),
        ]
        counter = Signal(6)
        self.sync += [
            counter.eq(counter + 1),
            If(counter == 20, Finish()),
        ]


def main():
    soc = BaseSoC()
    sim_config = SimConfig()
    sim_config.add_clocker("sys_clk", freq_hz=int(1e6))
    output_dir = os.environ.get("LITEX_TAPEOUT_SIM_DIR", "/tmp/litex-tapeout-sim")
    builder = Builder(soc, output_dir=output_dir, compile_software=False)
    builder.build(run=True, sim_config=sim_config, opt_level="O0")


if __name__ == "__main__":
    main()
