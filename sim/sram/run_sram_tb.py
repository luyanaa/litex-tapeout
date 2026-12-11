#!/usr/bin/env python3
"""Run the cocotb functional tests for WishboneSRAM against the IHP SRAM model.

Usage (from the repo root, inside the project venv):

    .venv/bin/python sim/sram/run_sram_tb.py                  # all three sims
    .venv/bin/python sim/sram/run_sram_tb.py --only soc --random 500

Builds and runs, with Icarus Verilog:
  rw        single SRAM harness, read-write   -> test_wishbone_sram.py
  ro        single SRAM harness, read-only    -> test_wishbone_sram.py
  soc       LiteX wishbone.Decoder harness    -> test_wishbone_decoder.py
  bist      the macro's own BIST port         -> test_sram_bist.py
  mbist     the March C- controller           -> test_sram_mbist.py
  mbist_csr the same, started from the CSRs   -> test_sram_mbist_csr.py
              and clocked by a second clock

The SRAM macros come from the official IHP behavioral model
(``RM_IHPSG13_1P_1024x32_c2_bm_bist`` compiled with ``FUNCTIONAL``), taken
from the pinned PDK under ~/.ciel.  Requires iverilog and cocotb.
"""

import argparse
import os
import re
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
    ref = pdk_root() / "ihp-sg13cmos5l" / "libs.ref"
    verilog_dir = ref / "sg13cmos5l_sram" / "verilog"
    macro = verilog_dir / "RM_IHPSG13_1P_1024x32_c2_bm_bist.v"
    core = verilog_dir / "RM_IHPSG13_1P_core_behavioral_bm_bist.v"
    # WishboneSRAM puts a real sg13cmos5l_buf_4 against every macro pin (the
    # macro's own pin-slew limit is tighter than the design target, and the
    # flow cannot constrain a pin), so the stdcell models are needed here too.
    stdcell = (ref / "sg13cmos5l_stdcell" / "verilog" /
               "sg13cmos5l_stdcell.v")
    udp = ref / "sg13cmos5l_stdcell" / "verilog" / "sg13cmos5l_udp.v"
    for path in (macro, core, stdcell, udp):
        if not path.is_file():
            raise SystemExit(f"missing IHP model: {path}")
    return [macro, core, stdcell, udp]


def check_results(results_xml):
    """Parse the JUnit XML via testcase elements (not summary attributes)."""
    root = ET.parse(results_xml).getroot()
    cases = list(root.iter("testcase"))
    if not cases:
        raise RuntimeError(f"no cocotb testcases executed; see {results_xml}")
    failed = [c for c in cases
              if c.find("failure") is not None or c.find("error") is not None]
    skipped = [c for c in cases if c.find("skipped") is not None]
    print(f"  {len(cases)} testcases: {len(cases) - len(failed) - len(skipped)} passed, "
          f"{len(skipped)} skipped, {len(failed)} failed (results: {results_xml})")
    if not any(c.find("skipped") is None for c in cases):
        # Every testcase skipped means nothing was verified; an all-skip run must
        # never be reported as a pass.
        raise RuntimeError(f"every cocotb testcase was skipped; see {results_xml}")
    if failed:
        for case in failed:
            print(f"  FAILED: {case.get('classname')}.{case.get('name')}")
        raise SystemExit(f"cocotb FAILED; see {results_xml}")


SIMS = {
    "rw": {"kind": "single", "read_only": False, "toplevel": "sram_harness",
           "test_module": "test_wishbone_sram", "env": {"SRAM_TB_MODE": "rw"}},
    "ro": {"kind": "single", "read_only": True, "toplevel": "sram_harness",
           "test_module": "test_wishbone_sram", "env": {"SRAM_TB_MODE": "ro"}},
    "bist": {"kind": "bist", "read_only": False, "toplevel": "bist_harness",
             "test_module": "test_sram_bist", "env": {}},
    "mbist": {"kind": "mbist", "read_only": False, "toplevel": "mbist_harness",
              "test_module": "test_sram_mbist", "env": {}},
    "mbist_csr": {"kind": "mbist_csr", "read_only": False,
                  "toplevel": "mbist_csr_harness",
                  "test_module": "test_sram_mbist_csr", "env": {}},
    "soc": {"kind": "soc", "read_only": False, "toplevel": "soc_harness",
            "test_module": "test_wishbone_decoder", "env": {}},
}


def run_sim(runner, name, spec, args):
    build_dir = Path(args.build_dir) / name
    harness_v = harness_verilog(spec["kind"], read_only=spec["read_only"],
                                build_dir=build_dir / "src")
    source = harness_v.read_text(encoding="utf-8")
    assert ".A_DLY" in source and "1'd1" in source, "A_DLY must be tied to 1"
    assert "RM_IHPSG13_1P_1024x32_c2_bm_bist" in source
    if spec["read_only"]:
        assert re.search(r"\.A_WEN\s*\(\s*1'd0\s*\)", source), \
            "read-only harness must tie A_WEN to 0"
    if spec["kind"] == "soc":
        assert "u_rom" in source and "u_ram" in source
    runner.build(
        sources=[harness_v, *ihp_sram_model_sources()],
        hdl_toplevel=spec["toplevel"],
        defines={"FUNCTIONAL": "1"},
        build_dir=build_dir,
        always=True,
    )
    env = dict(spec["env"])
    env["SRAM_TB_RANDOM"] = str(args.random)
    env["SRAM_TB_SEED"] = str(args.seed)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(SIM_DIR), str(ROOT), os.environ.get("PYTHONPATH")) if p)
    results_xml = runner.test(
        test_module=spec["test_module"],
        hdl_toplevel=spec["toplevel"],
        build_dir=build_dir,
        extra_env=env,
    )
    print(f"sim {name}:")
    check_results(results_xml)
    print(f"sim {name}: PASS")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", choices=tuple(SIMS) + ("all",), default="all")
    parser.add_argument("--random", type=int, default=2000,
                        help="random Wishbone transactions per single-SRAM sim")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--build-dir", default=str(ROOT / "build" / "sram_tb"))
    args = parser.parse_args()

    from cocotb_tools.runner import get_runner
    runner = get_runner("icarus")
    names = list(SIMS) if args.only == "all" else [args.only]
    for name in names:
        run_sim(runner, name, SIMS[name], args)


if __name__ == "__main__":
    main()
