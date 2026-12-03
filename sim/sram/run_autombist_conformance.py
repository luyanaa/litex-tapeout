#!/usr/bin/env python3
"""Can `deps/autoMBIST`'s generated controller drive our IHP SRAM macro?

Section 6.4 of docs/dft_integration.md asks whether autoMBIST should become the
default way a SRAM macro enters the DFT flow. The question is not answerable from
the two repositories' READMEs, because their port models differ:

    generated wrapper        IHP macro
    -----------------------  -------------------------------------------------
    csb0 / web0 (2 lines)    A_MEN / A_WEN / A_REN (3 lines) + A_BM (32-bit)
    clk0                     A_CLK (+ A_DLY: a read takes a cycle, A_DOUT is
                             a register)
    nothing                  a dedicated A_BIST_* port, muxed in by A_BIST_EN

`ihp_mbist_port_shim.v` is the adapter that answers it for one macro. This script
runs the experiment end to end and reports the two things a flow decision needs:

* does the generated controller pass on the *official* behavioral model -- no
  spurious failure, and a comparator that really fires when a bit is stuck;
* what does it cost, in cycles, against the controller this repository already
  has (`litex_tapeout.ip.mbist.run_cycles`, which is 11N+2 for 10N operations).

Needs `autombist`'s own dependencies (Jinja2, typer) and Icarus. Run it from
anywhere:

    python sim/sram/run_autombist_conformance.py [--build-dir DIR]

Exit status: 0 when both runs behave as expected, 1 otherwise, 2 when the
generator or the simulator is not available (nothing was verified).
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

SIM_DIR = Path(__file__).resolve().parent
ROOT = SIM_DIR.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(SIM_DIR))

AUTOMBIST = ROOT / "deps" / "autoMBIST"
SHIM = SIM_DIR / "ihp_mbist_port_shim.v"

#: the module name the generated wrapper looks for; it is what the shim provides,
#: so the two have to agree and there is one constant for both
MEMORY = "ihp_1024x32_bist_port"
CONFIG = """\
memory_name: "{memory}"
wrapper_module_name: "ihp_1024x32_mbist"
addr_width: 10
data_width: 32
we_active_low: true
read_latency: 1
ports:
  clk: "clk0"
  addr: "addr0"
  din: "din0"
  dout: "dout0"
  we: "web0"
  csb: "csb0"
"""

# the testbench prints "<verdict> -- <why> after N clk cycles"; the second number
# is always the length of the run, while the digits of a failure message belong to
# a bit index, so the two are read separately
VERDICT = re.compile(r"MBIST RESULT: (?P<verdict>PASS|FAIL|TIMEOUT)")
LENGTH = re.compile(r"(?P<cycles>\d+) clk cycles")

WORDS = 1024
STUCK_ADDR = 0x303


def _deps_dir(build_dir):
    """Where autombist's own dependencies are, if they are not in this venv.

    They are deliberately not added to the project venv: the generator is an
    optional engine, and a flow that cannot generate should say so rather than
    make every other consumer of the venv carry Jinja2. Install them next to the
    build output instead:

        .venv/bin/python -m pip install --target build/autombist-deps jinja2 typer
    """

    explicit = os.getenv("AUTOMBIST_DEPS")
    candidates = [Path(explicit)] if explicit else []
    candidates += [build_dir / "deps", ROOT / "build" / "autombist-deps"]
    for candidate in candidates:
        if (candidate / "jinja2").exists():
            return candidate
    return None


def _generator(build_dir):
    """The module invocation for `autombist`, or None with the reason it is not."""

    if not (AUTOMBIST / "src" / "autombist" / "__main__.py").is_file():
        return None, f"{AUTOMBIST} is not checked out"
    deps = _deps_dir(build_dir)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(p) for p in (deps, AUTOMBIST / "src") if p]
        + [env.get("PYTHONPATH", "")])
    probe = subprocess.run(
        [sys.executable, "-c", "import jinja2, typer, yaml"],
        capture_output=True, text=True, env=env,
    )
    if probe.returncode != 0:
        return None, (
            "autombist needs Jinja2 and typer, which are neither in this "
            "interpreter nor in build/autombist-deps. Make them available with:\n"
            "  .venv/bin/python -m pip install --target build/autombist-deps "
            "jinja2 typer")
    return [sys.executable, "-m", "autombist"], None


def _model_sources():
    from litex_tapeout.pdk import pdk_root

    verilog = (pdk_root() / "ihp-sg13cmos5l" / "libs.ref"
               / "sg13cmos5l_sram" / "verilog")
    sources = [verilog / "RM_IHPSG13_1P_1024x32_c2_bm_bist.v",
               verilog / "RM_IHPSG13_1P_core_behavioral_bm_bist.v"]
    for path in sources:
        if not path.is_file():
            raise SystemExit(f"missing IHP SRAM model: {path}")
    return sources


def generate(build_dir):
    """Generate the controller RTL for a memory with our macro's geometry."""

    command, problem = _generator(build_dir)
    if command is None:
        return None, problem

    config = build_dir / "sram.yml"
    config.write_text(CONFIG.format(memory=MEMORY), encoding="utf8")
    out = build_dir / "generated"
    env = dict(os.environ)
    deps = _deps_dir(build_dir)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(path) for path in (deps, AUTOMBIST / "src") if path]
        + [env.get("PYTHONPATH", "")])
    result = subprocess.run(
        [*command, "generate", "--config", str(config), "--out", str(out),
         "--algo", "march-c"],
        capture_output=True, text=True, env=env,
    )
    if result.returncode != 0:
        return None, f"autombist generate failed:\n{result.stdout}\n{result.stderr}"
    return out / MEMORY, None


def compile_and_run(build_dir, generated, stuck, expect):
    """Compile the generated wrapper against the shim and the official model."""

    work = build_dir / "sim"
    work.mkdir(parents=True, exist_ok=True)
    # the shim reads its injection setting from this file, in the simulator's cwd
    (work / "stuck.txt").write_text(
        "1\n%d\n" % stuck if stuck is not None else "0\n0\n", encoding="utf8")

    sources = [
        generated / "tb" / "tb_ihp_1024x32_mbist.sv",
        generated / "ihp_1024x32_bist_port_mbist.v",
        generated / "march_c" / "march_c_algo.sv",
        generated / "march_c" / "march_c_fsm.sv",
        generated / "march_c" / "march_c_top.sv",
        SHIM,
        *_model_sources(),
    ]
    binary = work / "tb.vvp"
    build = subprocess.run(
        ["iverilog", "-g2012", "-DFUNCTIONAL", "-s", "tb_ihp_1024x32_mbist",
         "-o", str(binary), *map(str, sources)],
        capture_output=True, text=True,
    )
    if build.returncode != 0:
        raise SystemExit(f"iverilog failed:\n{build.stdout}\n{build.stderr}")

    run = subprocess.run(["vvp", "-n", str(binary)], cwd=work,
                         capture_output=True, text=True)
    output = run.stdout + run.stderr
    match = VERDICT.search(output)
    if match is None:
        raise SystemExit(f"no result line from the generated testbench:\n{output}")
    verdict = match.group("verdict")
    length = LENGTH.search(output)
    cycles = int(length.group("cycles")) if length else None
    print(f"  stuck={stuck!s:>6}  {verdict}  cycles={cycles}  (expected {expect})")
    return verdict, cycles


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-dir",
                        default=str(ROOT / "build" / "autombist_conformance"))
    args = parser.parse_args()
    build_dir = Path(args.build_dir)
    build_dir.mkdir(parents=True, exist_ok=True)

    for tool in ("iverilog", "vvp"):
        if shutil.which(tool) is None:
            print(f"skip: {tool} not found", file=sys.stderr)
            return 2

    generated, problem = generate(build_dir)
    if generated is None:
        print(f"skip: {problem}", file=sys.stderr)
        return 2
    print(f"generated: {generated}")

    from litex_tapeout.ip.mbist import run_cycles

    ours = run_cycles(WORDS)
    clean, cycles = compile_and_run(build_dir, generated, None, "PASS")
    stuck, _ = compile_and_run(build_dir, generated, STUCK_ADDR, "FAIL")

    print()
    print(f"clean array          : {clean}")
    print(f"bit 0 stuck @ {STUCK_ADDR:#05x} : {stuck}")
    print(f"cycles, generated    : {cycles}")
    print(f"cycles, this repo's  : {ours} ({run_cycles.__module__}, 11N+2)")
    if cycles:
        print(f"ratio                : {cycles / ours:.2f}x")

    if clean != "PASS":
        print("FAIL: the generated controller does not pass on a clean array",
              file=sys.stderr)
        return 1
    if stuck != "FAIL":
        print("FAIL: a stuck bit was not reported -- the comparator is not wired "
              "through this adapter", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
