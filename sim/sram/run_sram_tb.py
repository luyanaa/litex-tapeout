#!/usr/bin/env python3
"""Run the cocotb functional tests for WishboneSRAM against the IHP SRAM model.

Usage (from the repo root, inside the project venv):

    .venv/bin/python sim/sram/run_sram_tb.py                     # rw + ro modes
    .venv/bin/python sim/sram/run_sram_tb.py --mode ro --random 500

Requires iverilog and cocotb (``pip install cocotb``).  The DUT harness is
generated from ``litex_tapeout.ip.ihp_sram.WishboneSRAM``; the memory is the
official IHP behavioral model ``RM_IHPSG13_1P_1024x32_c2_bm_bist`` compiled
with ``FUNCTIONAL`` defined, taken from the pinned PDK under ~/.ciel.
"""

import argparse
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

SIM_DIR = Path(__file__).resolve().parent
ROOT = SIM_DIR.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(SIM_DIR))

from harness import harness_verilog  # noqa: E402


def ihp_sram_model_sources():
    from litex_tapeout.pdk import pdk_root
    verilog_dir = (pdk_root() / "ihp-sg13cmos5l" / "libs.ref" /
                   "sg13cmos5l_sram" / "verilog")
    macro = verilog_dir / "RM_IHPSG13_1P_1024x32_c2_bm_bist.v"
    core = verilog_dir / "RM_IHPSG13_1P_core_behavioral_bm_bist.v"
    for path in (macro, core):
        if not path.is_file():
            raise SystemExit(f"missing IHP SRAM model: {path}")
    return [macro, core]


def run_mode(runner, mode, args):
    build_dir = Path(args.build_dir) / mode
    harness_v = harness_verilog(read_only=(mode == "ro"), build_dir=build_dir / "src")
    source = harness_v.read_text(encoding="utf-8")
    assert ".A_DLY" in source and "1'd1" in source, "A_DLY must be tied to 1"
    assert "RM_IHPSG13_1P_1024x32_c2_bm_bist u_sram(" in source
    if mode == "ro":
        assert ".A_WEN" in source and "1'd0" in source, "read-only harness must tie A_WEN to 0"
    runner.build(
        sources=[harness_v, *ihp_sram_model_sources()],
        hdl_toplevel="sram_harness",
        defines={"FUNCTIONAL": "1"},
        build_dir=build_dir,
        always=True,
    )
    env = {
        "SRAM_TB_MODE": mode,
        "SRAM_TB_RANDOM": str(args.random),
        "SRAM_TB_SEED": str(args.seed),
        "PYTHONPATH": os.pathsep.join(
            p for p in (str(SIM_DIR), str(ROOT), os.environ.get("PYTHONPATH")) if p),
    }
    results_xml = runner.test(
        test_module="test_wishbone_sram",
        hdl_toplevel="sram_harness",
        build_dir=build_dir,
        extra_env=env,
    )
    root = ET.parse(results_xml).getroot()
    tests = failures = errors = 0
    for suite in root.iter("testsuite"):
        tests += int(suite.get("tests", 0))
        failures += int(suite.get("failures", 0))
        errors += int(suite.get("errors", 0))
    print(f"mode {mode}: {tests} cocotb tests, {failures} failures, {errors} errors "
          f"(results: {results_xml})")
    if failures or errors:
        raise SystemExit(f"cocotb FAILED in mode {mode}; see {results_xml}")
    print(f"mode {mode}: PASS")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("rw", "ro", "all"), default="all")
    parser.add_argument("--random", type=int, default=2000,
                        help="random Wishbone transactions per mode")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--build-dir", default=str(ROOT / "build" / "sram_tb"))
    args = parser.parse_args()

    from cocotb_tools.runner import get_runner
    runner = get_runner("icarus")
    modes = ("rw", "ro") if args.mode == "all" else (args.mode,)
    for mode in modes:
        run_mode(runner, mode, args)


if __name__ == "__main__":
    main()
