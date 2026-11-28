#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import argparse
import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
IHP_PDK_HASH = "c4b8b4e5e7a05f375cca3815d51b3a37721fbf5c"
PROFILES = ("core", "macro", "analog", "chip", "tinytapeout")


def main():
    parser = argparse.ArgumentParser(description="Run a LiteX tapeout harden profile.")
    parser.add_argument("profile", choices=PROFILES)
    parser.add_argument("--run", action="store_true", help="Invoke LibreLane. Default is plan only.")
    args = parser.parse_args()
    print(plan_for(args.profile))
    if args.profile != "core":
        raise SystemExit(2)
    if args.run:
        _run_core()


def plan_for(profile):
    plans = {
        "core": [
            "profile: core",
            "target: IHP SG13G2 standard-cell CSR peripheral",
            "command: nix-shell deps/librelane --run librelane flow/ihp130/config.yaml",
            "status: implemented",
        ],
        "macro": [
            "profile: macro",
            "required: RTL blackbox, LEF, GDS, Liberty, and placement for every digital hard macro",
            "testbench: Verilog or gate-level simulation against Liberty timing arcs",
            "status: blocked; no digital hard-macro views are selected",
        ],
        "analog": [
            "profile: analog",
            "required: schematic SPICE, PEX SPICE, LEF, GDS, pin map, and power domains",
            "digital-testbench: Verilog blackbox plus Liberty timing arcs",
            "analog-testbench: schematic and PEX SPICE with identical pins and stimuli",
            "status: blocked; no analog macro has both SPICE and physical views",
        ],
        "chip": [
            "profile: chip",
            "required: hardened core LEF/GDS, padring LEF/GDS, power domains, package RLC, and bond map",
            "reference: /grid/ddr-phy/flow/chiptop_build/gen_chiptop_openroad.py",
            "status: blocked; core and padring remain separate physical objects",
        ],
        "tinytapeout": [
            "profile: tinytapeout",
            "required: tt_um_* top, fixed ui/uo/uio/ena/clk/rst_n contract, mux, and tile config",
            "reference: /grid/z80x/src/tt_um_rejunity_z80.v",
            "status: blocked; current CSR peripheral is not a Tiny Tapeout top",
        ],
    }
    try:
        return "\n".join(plans[profile])
    except KeyError:
        raise ValueError(profile) from None


def _run_core():
    env = os.environ.copy()
    env.setdefault(
        "PDK_ROOT",
        str(Path.home() / ".ciel/ciel/ihp-sg13/versions" / IHP_PDK_HASH),
    )
    subprocess.check_call([sys.executable, "examples/gen_ihp_csr.py"], cwd=ROOT)
    command = (
        "librelane flow/ihp130/config.yaml "
        "--manual-pdk "
        f"--pdk-root {env['PDK_ROOT']} "
        "--pdk ihp-sg13g2 --scl sg13g2_stdcell "
        "--design-dir flow/ihp130 --run-tag ihp130 --overwrite "
        "--save-views-to results/ihp130/min_soc"
    )
    subprocess.check_call(["nix-shell", "deps/librelane", "--run", command], cwd=ROOT, env=env)


if __name__ == "__main__":
    main()
