#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import argparse
import os
import subprocess
import sys
from pathlib import Path

from litex_tapeout.pdk import DEFAULT_PROCESS, resolve


ROOT = Path(__file__).resolve().parents[2]
TARGETS = ("core", "chip", "tinytapeout")
IP_KINDS = ("macro", "analog")
PROFILES = TARGETS


def main():
    parser = argparse.ArgumentParser(description="Run a LiteX tapeout integration target.")
    parser.add_argument("profile")
    parser.add_argument("--pdk", default=None, help="PDK variant. Default is ihp-sg13cmos5l.")
    parser.add_argument("--scl", default=None, help="Standard-cell variant inside the selected PDK.")
    parser.add_argument("--run", action="store_true", help="Invoke LibreLane. Default is plan only.")
    args = parser.parse_args()
    try:
        print(plan_for(args.profile, process=args.pdk, scl=args.scl))
    except ValueError as error:
        print(error)
        raise SystemExit(2) from None
    if args.profile != "core":
        raise SystemExit(2)
    if args.run:
        _run_core(process=args.pdk, scl=args.scl)


def plan_for(profile, process=None, scl=None):
    if profile in IP_KINDS:
        raise ValueError(
            f"{profile} is an IP kind, not an integration target. "
            "Bind digital and analog macros inside core, chip, or tinytapeout."
        )
    chosen = resolve(DEFAULT_PROCESS if process is None else process, scl=scl)
    hbt = "SiGe HBT enabled" if chosen.hbt else "no SiGe HBT"
    plans = {
        "core": [
            "profile: core",
            f"pdk: {chosen.process}",
            f"scl: {chosen.scl}",
            f"process: {chosen.label}",
            f"devices: {hbt}",
            "target: standard-cell CSR peripheral",
            (
                "command: nix-shell deps/librelane --run "
                f"librelane flow/ihp130/config.yaml --pdk {chosen.process} --scl {chosen.scl}"
            ),
            "status: implemented",
        ],
        "chip": [
            "profile: chip",
            "composes: digital macro and analog macro instances",
            "required: hardened core, padring, package RLC, and bond map",
            "status: blocked; padring and package are not bound",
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


def _run_core(process=None, scl=None):
    chosen = resolve(DEFAULT_PROCESS if process is None else process, scl=scl)
    env = os.environ.copy()
    env["PDK_ROOT"] = str(chosen.root)
    subprocess.check_call([sys.executable, "examples/gen_ihp_csr.py"], cwd=ROOT)
    command = (
        "librelane flow/ihp130/config.yaml "
        "--manual-pdk "
        f"--pdk-root {chosen.root} "
        f"--pdk {chosen.process} --scl {chosen.scl} "
        "--design-dir flow/ihp130 --run-tag ihp130 --overwrite "
        "--save-views-to results/ihp130/min_soc"
    )
    subprocess.check_call(["nix-shell", "deps/librelane", "--run", command], cwd=ROOT, env=env)


if __name__ == "__main__":
    main()
