#!/usr/bin/env python3
"""Generate a CPU-less CSR peripheral. The cell library comes from the selected PDK."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from migen import ClockDomain, Module

from litex.build.generic_platform import Pins
from litex.soc.interconnect import csr, csr_bus
from litex_tapeout.build import ASICPlatform


class CSRPeripheral(Module):
    def __init__(self, platform):
        clock = platform.request("sys_clk")
        reset = platform.request("sys_rst")
        self.clock_domains.cd_sys = ClockDomain()
        self.comb += [
            self.cd_sys.clk.eq(clock),
            self.cd_sys.rst.eq(reset),
        ]
        platform.add_period_constraint(clock, 20, name="sys")

        self.control = csr.CSRStorage(32, name="control")
        self.status = csr.CSRStatus(32, name="status")
        self.comb += self.status.status.eq(self.control.storage + 1)
        self.submodules.bank = bank = csr_bus.CSRBank([self.control, self.status])

        address = platform.request("csr_adr")
        write_enable = platform.request("csr_we")
        write_data = platform.request("csr_dat_w")
        read_data = platform.request("csr_dat_r")
        self.comb += [
            bank.bus.adr.eq(address),
            bank.bus.we.eq(write_enable),
            bank.bus.dat_w.eq(write_data),
            read_data.eq(bank.bus.dat_r),
            bank.bus.re.eq(1),
        ]


def main():
    io = [
        ("sys_clk", 0, Pins(1)),
        ("sys_rst", 0, Pins(1)),
        ("csr_adr", 0, Pins(1)),
        ("csr_we", 0, Pins(1)),
        ("csr_dat_w", 0, Pins(32)),
        ("csr_dat_r", 0, Pins(32)),
    ]
    platform = ASICPlatform(io=io, name="csr_periph")
    output = os.environ.get("LITEX_TAPEOUT_IHP_DIR", "build/ihp130/min_soc")
    os.makedirs(output, exist_ok=True)
    platform.build(CSRPeripheral(platform), build_dir=output, build_name="min_soc", run=False)


if __name__ == "__main__":
    main()
