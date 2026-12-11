#!/usr/bin/env python3
"""Run the cocotb tests for the hardware SRAM loader.

Usage (from the repo root, inside the project venv):

    .venv/bin/python sim/loader/run_loader_tb.py            # stream + spi
    .venv/bin/python sim/loader/run_loader_tb.py --only spi

The loader writes into a ``WishboneSRAM`` built on the official IHP
``RM_IHPSG13_1P_1024x32_c2_bm_bist`` behavioral model, so a passing run proves
the whole chain: byte framing -> Wishbone master -> IHP SRAM adapter -> macro
-> read back through the loader.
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

from loader_harness import harness_verilog  # noqa: E402


def ihp_sram_model_sources():
    from litex_tapeout.pdk import pdk_root
    verilog_dir = (pdk_root() / "ihp-sg13cmos5l" / "libs.ref" /
                   "sg13cmos5l_sram" / "verilog")
    macro = verilog_dir / "RM_IHPSG13_1P_1024x32_c2_bm_bist.v"
    core = verilog_dir / "RM_IHPSG13_1P_core_behavioral_bm_bist.v"
    # WishboneSRAM drives every macro pin through a real sg13cmos5l_buf_4.
    stdcell_dir = verilog_dir.parents[1] / "sg13cmos5l_stdcell" / "verilog"
    stdcell = stdcell_dir / "sg13cmos5l_stdcell.v"
    udp = stdcell_dir / "sg13cmos5l_udp.v"
    for path in (macro, core, stdcell, udp):
        if not path.is_file():
            raise SystemExit(f"missing IHP model: {path}")
    return [macro, core, stdcell, udp]


def check_results(results_xml):
    """Parse the JUnit XML through testcase elements, never summary attributes."""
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
        raise RuntimeError(f"every cocotb testcase was skipped; see {results_xml}")
    if failed:
        for case in failed:
            print(f"  FAILED: {case.get('classname')}.{case.get('name')}")
        raise SystemExit(f"cocotb FAILED; see {results_xml}")


MODES = {
    "stream": {"toplevel": "loader_stream_harness", "env": {"LOADER_TB_MODE": "stream"}},
    "spi": {"toplevel": "loader_spi_harness", "env": {"LOADER_TB_MODE": "spi"}},
    "window": {"toplevel": "loader_window_harness",
               "env": {"LOADER_TB_MODE": "window"}},
}


def run_sim(runner, name, spec, args):
    build_dir = Path(args.build_dir) / name
    harness_v = harness_verilog(name, build_dir=build_dir / "src")
    source = harness_v.read_text(encoding="utf-8")
    assert "u_sram" in source, "loader harness must drive the IHP SRAM macro"
    assert "RM_IHPSG13_1P_1024x32_c2_bm_bist" in source
    runner.build(
        sources=[harness_v, *ihp_sram_model_sources()],
        hdl_toplevel=spec["toplevel"],
        defines={"FUNCTIONAL": "1"},
        build_dir=build_dir,
        always=True,
    )
    env = dict(spec["env"])
    env["LOADER_TB_SEED"] = str(args.seed)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(SIM_DIR), str(ROOT), os.environ.get("PYTHONPATH")) if p)
    results_xml = runner.test(
        test_module="test_loader",
        hdl_toplevel=spec["toplevel"],
        build_dir=build_dir,
        extra_env=env,
    )
    print(f"sim {name}:")
    check_results(results_xml)
    print(f"sim {name}: PASS")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", choices=tuple(MODES) + ("all",), default="all")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--build-dir", default=str(ROOT / "build" / "loader_tb"))
    args = parser.parse_args()

    from cocotb_tools.runner import get_runner
    runner = get_runner("icarus")
    names = list(MODES) if args.only == "all" else [args.only]
    for name in names:
        run_sim(runner, name, MODES[name], args)


if __name__ == "__main__":
    main()
