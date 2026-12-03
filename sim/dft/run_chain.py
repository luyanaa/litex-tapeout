"""Run the whole DFT chain on a design small enough to read, and assemble it.

Section 18.7 of ``docs/dft_integration.md`` left one thing unproven: a chain
produced by a flow that *contains* boundary scan had never been assembled.  The
artefacts in ``build/ihp130/vexriscv/dft`` were refused by the assembler, and
correctly -- they came from a hand run that skipped ``BoundaryScan``, so their
cutaway named 69 pins that had no place in the chain.

This module is the smallest design that can close that gap: four flip-flops, one
input and two outputs, run through the same six steps (``scan_chain.STAGES``) with
the real passes, then assembled by difetto's own ``assemble.py`` and, optionally,
replayed by difetto's own ``run_tvs.py``.

Three measurements are the point, and all three are recorded rather than asserted
in prose:

* the chain has a cell for every cut flop *and* every boundary-scan register, so
  each top-level pin bit resolves to a position;
* the assembler writes test vectors, golden outputs, a mask and a contract whose
  descriptor digests every input it consumed;
* the replay either passes or says why it did not.

Tools are not vendored, so this exits 3 when they are absent instead of pretending
to have run.  Inside ``nix develop .#cut`` the chain's own steps (``yosys`` with
``$DIFETTO_PLUGIN``, ``nl2bench``, ``quaigh``, a pyosys ``python3``) and the
assembler's (needs ``bitarray``) are two different interpreters; ``DIFETTO_PYOSYS_PYTHON``
names the second one:

    nix develop .#cut --command env \\
        DIFETTO_PYOSYS_PYTHON=/path/to/pyosys-env/bin/python \\
        python3 sim/dft/run_chain.py --out build/dft-small

The design deliberately has single-bit pins.  With a multi-bit pin the cutaway
holds a net that is a module input and a cut flop's ``.d`` at once, and
``nl2bench`` refuses it ("splitnets did not split this mf net"); the same net then
reaches ``setundef`` inside nl2bench and trips an assertion in yosys.  That is
recorded in the docs rather than worked around here.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

# runnable both ways: `python sim/dft/run_chain.py` from the repository root, and
# `from sim.dft import run_chain` from a test -- so the import is absolute and the
# search path is set up when there is no package to resolve against
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from litex_tapeout.flow import dft, scan_chain  # noqa: E402

__all__ = [
    "DESIGN",
    "SMALL",
    "MISSING_TOOLS",
    "chain_script",
    "assemble_command",
    "replay_command",
    "evidence",
    "main",
]

DESIGN = "small"
SMALL = Path(__file__).with_name("small.v")
LIBRARY = "sg13cmos5l_stdcell"
ROOT = Path(__file__).resolve().parents[2]

#: What the chain needs on ``PATH``, and what the assembler needs in the other
#: interpreter.  Named separately because "missing" has to name the thing that is
#: missing: a bare ``FileNotFoundError`` from a subprocess does not.
MISSING_TOOLS = ("yosys", "nl2bench", "quaigh", "python3")


def _difetto_scripts(root=ROOT):
    directory = Path(root) / "deps" / "difetto" / "librelane_plugin_difetto" / "scripts"
    if not (directory / "pyosys" / "assemble.py").is_file():
        raise SystemExit(f"difetto's scripts are not vendored at {directory}")
    return directory


def _librelane_pyosys(root=ROOT):
    """Where ``ys_common`` lives: the assembler imports it from LibreLane."""

    return Path(root) / "deps" / "librelane" / "librelane" / "scripts" / "pyosys"


def _interpreter():
    """A Python that can import what the assembler imports."""

    candidates = [os.getenv("DIFETTO_PYOSYS_PYTHON"), shutil.which("python3"),
                  sys.executable]
    for candidate in [item for item in candidates if item]:
        probe = subprocess.run(
            [candidate, "-c", "import pyosys, bitarray, click, yaml"],
            capture_output=True, text=True)
        if probe.returncode == 0:
            return candidate
    raise SystemExit(
        "no interpreter can import pyosys + bitarray + click + yaml; set "
        "DIFETTO_PYOSYS_PYTHON (see this module's docstring)")


def missing_tools():
    return [name for name in MISSING_TOOLS if shutil.which(name) is None]


def chain_script(out_dir, liberty, mapping, *, root=ROOT):
    """The six-step chain, as the shell script ``scan_chain`` generates."""

    return scan_chain.command(
        out_dir, liberty=liberty, mapping=mapping, sources=[SMALL],
        top=DESIGN, macros=(), test_mode="test_mode", clock="sys_clk")


def assemble_command(out_dir, *, root=ROOT, interpreter=None):
    """difetto's own assembler, on what the chain produced."""

    out = Path(out_dir)
    scripts = _difetto_scripts(root)
    python = _interpreter() if interpreter is None else interpreter
    environment = {
        "PYTHONPATH": os.pathsep.join([str(scripts / "pyosys"),
                                       str(scripts / "common"),
                                       str(_librelane_pyosys(root))]),
    }
    config = out / "assemble-config.json"
    config.write_text(json.dumps({"DESIGN_NAME": DESIGN}) + "\n", encoding="utf-8")
    argv = [python, str(scripts / "pyosys" / "assemble.py"),
            "--config-in", str(config),
            "--bench", str(out / scan_chain.ARTIFACTS["bench"]),
            "--chain-yml", str(out / scan_chain.ARTIFACTS["chain_yml"]),
            "--raw-tvs", str(out / scan_chain.ARTIFACTS["test_vectors"]),
            "--raw-au", str(out / scan_chain.ARTIFACTS["golden"]),
            "--tvs-out", str(out / ASSEMBLED["tvs"]),
            "--au-out", str(out / ASSEMBLED["au"]),
            "--mask-out", str(out / ASSEMBLED["mask"]),
            "--contract-out", str(out / ASSEMBLED["contract"]),
            str(out / scan_chain.ARTIFACTS["cutaway"])]
    return argv, environment


#: What the assembler writes, named for this repository rather than for a step
#: directory: the flow's own names carry a ``DESIGN_NAME`` prefix the assembler
#: does not use.
ASSEMBLED = {"tvs": "8-tvs", "au": "8-au", "mask": "8-mask",
             "contract": "8-contract.json", "replay_log": "9-replay.log"}


def replay_command(out_dir, *, root=ROOT, simulator="icarus"):
    """difetto's own replay (cocotb), on the *chained* netlist.

    The netlist is simulated with the library's own Verilog models, because the
    scan muxing and the reset polarity that the replay exercises are the ones that
    will be manufactured.
    """

    out = Path(out_dir)
    scripts = _difetto_scripts(root)
    library = Path(_library_dir(root)) / "verilog"
    models = [library / f"{LIBRARY}.v", library / f"{LIBRARY}_udp.v"]
    config = out / "replay-config.json"
    config.write_text(json.dumps({
        "DESIGN_NAME": DESIGN,
        "DFT_COCOTB_SIM": simulator,
        # a timescale is not passed: cocotb 2.1 hands icarus `+timescale+1/s`,
        # which icarus rejects as units
        "DFT_COCOTB_TIMESCALE": None,
        "DFT_TEST_MODE_WIRE": "test_mode",
        "DFT_TEST_CLOCK_WIRE": "sys_clk",
        "DFT_SCAN_ENABLE_PATTERN": "scan_enable",
        "DFT_SCAN_IN_PATTERN": "scan_in",
        "DFT_SCAN_OUT_PATTERN": "scan_out",
        # nothing to coerce: every pin the chain does not carry was deleted from
        # the cutaway, and the chained netlist has to drive its clock itself
        "DFT_BSCAN_EXCLUDE_IO": []
    }, indent=2) + "\n", encoding="utf-8")
    argv = [sys.executable, str(scripts / "cocotb" / "run_tvs.py"),
            "--step-dir", str(out), "--config", str(config),
            "--au", str(out / ASSEMBLED["au"]), "--tvs", str(out / ASSEMBLED["tvs"]),
            "--mask", str(out / ASSEMBLED["mask"]),
            "--contract", str(out / ASSEMBLED["contract"]),
            "--batch-from", "0", "--batch-to", "-1",
            str(out / scan_chain.ARTIFACTS["chained"]), *[str(path) for path in models]]
    environment = {
        "PYTHONPATH": os.pathsep.join([str(scripts / "cocotb"),
                                       str(scripts / "common")]),
        "STEP_DIR": str(out),
        "SIM_BUILD": str(out / "sim_build"),
    }
    return argv, environment


def _library_dir(root=ROOT):
    """The standard-cell views of the PDK this chain is run against."""

    from litex_tapeout.pdk import DEFAULT_PROCESS, pdk_root

    return Path(pdk_root()) / DEFAULT_PROCESS / "libs.ref" / LIBRARY


def liberty(root=ROOT):
    directory = Path(_library_dir(root)) / "lib"
    candidates = sorted(directory.glob(f"{LIBRARY}_typ_*.lib"))
    if not candidates:
        raise SystemExit(f"no typical-corner liberty under {directory}")
    return candidates[0]


def mapping(out_dir, root=ROOT):
    """The packaged scan mapping, written where the chain's config points."""

    path = Path(out_dir) / "scan_mapping.json"
    data = dft.packaged_mapping(LIBRARY)
    path.write_text(json.dumps({"meta": {"version": 1},
                                "vars": {"cell_sci": scan_chain.SCAN_PIN_IN,
                                         "cell_sce": scan_chain.SCAN_PIN_EN},
                                "mapping": data}, indent=2) + "\n",
                    encoding="utf-8")
    return path


def _run(argv, out_dir, *, environment=None, log_name=None):
    environment = {**os.environ, **(environment or {})}
    done = subprocess.run(argv, cwd=out_dir, env=environment,
                          capture_output=True, text=True)
    if log_name is not None:
        (Path(out_dir) / log_name).write_text(
            f"$ {' '.join(argv)}\n\n{done.stdout}\n{done.stderr}", encoding="utf-8")
    return done


def evidence(out_dir):
    """What this run actually produced, read from the artefacts.

    Anything that is missing stays ``None``: "not run" and "ran and found nothing"
    have to remain different answers.
    """

    out = Path(out_dir)
    measured = scan_chain.measure(out)
    cutaway = (out / scan_chain.ARTIFACTS["cutaway"]).read_text(encoding="utf-8")
    chain_yaml = yaml.safe_load(
        (out / scan_chain.ARTIFACTS["chain_yml"]).read_text(encoding="utf-8"))
    chain_cells = [instance
                   for chain in chain_yaml
                   for partition in chain["partitions"]
                   for scan_list in partition["scan_lists"]
                   for instance in scan_list["insts"]]
    ports = [line.split()[1] for line in cutaway.splitlines()
             if line.strip().startswith(("input ", "output "))]
    contract = out / ASSEMBLED["contract"]
    replay = out / ASSEMBLED["replay_log"]
    return {
        "design": DESIGN,
        "chain": {
            "cells": chain_cells,
            "boundary_cells": [cell for cell in chain_cells if "bsr" in cell],
            "measurements": measured,
        },
        "cutaway": {
            "ports": len(ports),
            "sequential_cells": measured["cutaway_sequential_cells"],
            "inputs": measured["cutaway_inputs"],
            "outputs": measured["cutaway_outputs"],
        },
        "assembled": {
            name: (out / ASSEMBLED[name]).is_file()
            for name in ("tvs", "au", "mask", "contract")
        },
        "contract": (json.loads(contract.read_text(encoding="utf-8"))
                     if contract.is_file() else None),
        "replay": ({"log": str(replay), "ran": True}
                   if replay.is_file() else None),
    }


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="build/dft-small")
    parser.add_argument("--replay", action="store_true",
                        help="also replay the assembled patterns in a simulator")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--root", default=str(ROOT))
    args = parser.parse_args(argv)

    missing = missing_tools()
    if missing:
        print(f"missing tools: {', '.join(missing)}; run this inside "
              f"`nix develop .#cut`", file=sys.stderr)
        return 3
    if shutil.which("yosys") and not os.getenv("DIFETTO_PLUGIN"):
        print("DIFETTO_PLUGIN is not set: the shell that has the difetto passes "
              "exports it (`nix develop .#cut`)", file=sys.stderr)
        return 3

    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    # the chain's own artefacts are named after the steps; the assembler's are
    # named here, so a re-run starts from nothing rather than from a mix
    for stale in (*scan_chain.ARTIFACTS.values(), *ASSEMBLED.values(), "sim_build"):
        target = out / stale
        if target.is_dir():
            shutil.rmtree(target)
        elif target.exists():
            target.unlink()

    script = out / "chain.sh"
    script.write_text(chain_script(out, liberty(args.root),
                                   mapping(out, args.root)), encoding="utf-8")
    chain = _run(["sh", str(script)], out, log_name="chain.log")
    if chain.returncode != 0:
        print(f"the chain failed; see {out / 'chain.log'}", file=sys.stderr)
        return 1

    argv_, environment = assemble_command(out, root=args.root)
    assembled = _run(argv_, out, environment=environment, log_name="assemble.log")
    if assembled.returncode != 0:
        print(f"the assembler refused the chain; see {out / 'assemble.log'}",
              file=sys.stderr)
        return 1

    if args.replay:
        argv_, environment = replay_command(out, root=args.root)
        replayed = _run(argv_, out, environment=environment,
                        log_name=ASSEMBLED["replay_log"])
        if replayed.returncode != 0:
            print(f"the replay failed; see {out / ASSEMBLED['replay_log']}",
                  file=sys.stderr)
            return 1

    record = evidence(out)
    (out / "evidence.json").write_text(json.dumps(record, indent=2) + "\n",
                                       encoding="utf-8")
    if args.json:
        print(json.dumps(record, indent=2))
    else:
        print(f"design: {record['design']} at {out}")
        print(f"chain: {len(record['chain']['cells'])} cells, "
              f"{len(record['chain']['boundary_cells'])} of them boundary scan")
        print(f"cutaway: {record['cutaway']['ports']} ports, "
              f"{record['cutaway']['sequential_cells']} sequential cells left")
        print("assembled: " + ", ".join(
            f"{name}={'written' if written else 'MISSING'}"
            for name, written in record["assembled"].items()))
        contract = record["contract"] or {}
        if contract:
            print(f"contract: {contract['pattern_width']} bits per pattern, "
                  f"chain {contract['chains'][0]['length']} deep, "
                  f"{contract['bit_order']}")
        print(f"replay: {'ran' if record['replay'] else 'not run (--replay)'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
