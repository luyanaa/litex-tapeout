#!/usr/bin/env python3
"""Generate a CPU-less CSR peripheral and optional analog mixed-signal top."""

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from migen import ClockDomain, Module

from litex.build.generic_platform import Pins
from litex.soc.interconnect import csr, csr_bus
from litex_tapeout.build import ASICPlatform
from litex_tapeout.pdk import DEFAULT_PROCESS
from litex_tapeout.flow.views import prepare_views
from litex_tapeout.ip.macro import load_instances
from litex_tapeout.ip.steps import emit_librelane
from litex_tapeout.ip.views.verilog import emit_blackbox


ROOT = Path(__file__).resolve().parents[1]
CORE_MANIFEST = ROOT / "flow/ihp130/core_instances.json"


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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--analog",
        action="store_true",
        help="also emit the mixed analog top and canonical LibreLane config overlay",
    )
    args = parser.parse_args()

    # The flow selects the process through the environment, never argv: the
    # runner's subprocess call shape is pinned by tests/test_harden_flow.py.
    process = os.environ.get("LITEX_TAPEOUT_PDK", DEFAULT_PROCESS)
    if args.analog and process != DEFAULT_PROCESS:
        raise SystemExit(
            f"the analog overlay is the IHP bandgap integration; --analog with "
            f"LITEX_TAPEOUT_PDK={process} would produce a mixed top for a "
            f"process it was never verified on")

    io = [
        ("sys_clk", 0, Pins(1)),
        ("sys_rst", 0, Pins(1)),
        ("csr_adr", 0, Pins(1)),
        ("csr_we", 0, Pins(1)),
        ("csr_dat_w", 0, Pins(32)),
        ("csr_dat_r", 0, Pins(32)),
    ]
    platform = ASICPlatform(io=io, name="csr_periph", process=process)
    if args.analog:
        default_output = "build/ihp130/core_analog"
    elif process == "sky130A":
        default_output = "build/sky130/min_soc"
    elif process == "gf180mcuD":
        default_output = "build/gf180/min_soc"
    elif process == "ics55":
        default_output = "build/ics55/min_soc"
    else:
        default_output = "build/ihp130/min_soc"
    output = Path(os.environ.get("LITEX_TAPEOUT_IHP_DIR", default_output)).resolve()
    output.mkdir(parents=True, exist_ok=True)
    platform.build(CSRPeripheral(platform), build_dir=str(output), build_name="min_soc", run=False)
    if args.analog:
        _emit_analog_integration(output)


def _emit_analog_integration(output):
    output = Path(output).resolve()
    (output / "mixed_top.v").write_text(_mixed_top_verilog(), encoding="utf-8")

    instances = load_instances(CORE_MANIFEST)
    views = {}
    for instance in instances:
        cell = instance.macro.cell
        if cell in views:
            continue
        prepared = prepare_views(
            instance.macro,
            instance.macro.source_root,
            output / "views" / cell,
        )
        blackbox = output / f"{cell}_blackbox.v"
        blackbox.write_text(
            emit_blackbox(instance.macro.cell, instance.macro.pins),
            encoding="utf-8",
        )
        views[cell] = {
            "gds": prepared["gds"],
            "lef": prepared["lef"],
            "liberty": prepared["liberty"],
            "verilog_blackbox": blackbox,
        }

    emitted = emit_librelane(instances, views=views)
    config = emitted["mapping"]
    design_dir = output.resolve()
    verilog_files = [
        design_dir / "min_soc.v",
        design_dir / "mixed_top.v",
    ]
    sdc = design_dir / "min_soc.sdc"
    config.update(
        {
            "meta": {"version": 2, "flow": "LitexAnalog"},
            "DESIGN_NAME": "mixed_top",
            "VERILOG_FILES": [str(path) for path in verilog_files],
            "PNR_SDC_FILE": str(sdc),
            "SIGNOFF_SDC_FILE": str(sdc),
            "DIE_AREA": [0, 0, 400, 300],
            "ANALOG_CONTRACTS": [str(CORE_MANIFEST.resolve())],
        }
    )
    config_path = design_dir / "analog-config.json"
    config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return config_path


def _mixed_top_verilog():
    return """module mixed_top (
    input wire sys_clk,
    input wire sys_rst,
    input wire csr_adr,
    input wire csr_we,
    input wire [31:0] csr_dat_w,
    output wire [31:0] csr_dat_r,
    (* keep, dont_touch *) inout wire AVDD,
    (* keep, dont_touch *) inout wire AVSS,
    (* keep, dont_touch *) output wire vref
);
    min_soc u_csr_peripheral (
        .sys_clk(sys_clk),
        .sys_rst(sys_rst),
        .csr_adr(csr_adr),
        .csr_we(csr_we),
        .csr_dat_w(csr_dat_w),
        .csr_dat_r(csr_dat_r)
    );

    (* keep, dont_touch *) bandgap_top u_bandgap (
        .vdd(AVDD),
        .vss(AVSS),
        .vref(vref)
    );
endmodule
"""


if __name__ == "__main__":
    main()
