"""The scan/ATPG chain, as one script plus a parser for what it produced.

Three Yosys passes make up structural DFT here, and their order is the whole
point:

``synth`` + ``abc -liberty`` + ``dfflibmap -liberty``
    Technology mapping.  ``synth`` alone does not map to a liberty library (its
    ``map`` stage ends at ``abc -fast`` and never calls ``dfflibmap``), so both
    are named: ``abc`` maps combinational logic to library gates, ``dfflibmap``
    maps ``$dff``/``$dffe`` to flop cells (``sg13cmos5l_dfrbpq_1``) instead of
    leaving Yosys' internal cells behind.

``scan_replace``
    Rewrites flop *cell names* to their scan equivalents using the JSON mapping
    (``sg13cmos5l_dfrbpq_1`` -> ``sg13cmos5l_sdfrbpq_1``).  It is a name
    substitution, so it can only see cells that exist by name.  Measured on the
    VexRiscv SoC: run before technology mapping it replaced **0** cells, and
    ``sdff_cut`` then produced a "cutaway" netlist with the flops still inside
    it -- a file that exists, is well formed, and means nothing.  After mapping
    it replaced 1242 of 1242 flops.

``sdff_cut``
    Turns every scannable flop into an input/output pair and every hard macro
    named by ``-macro`` into a group of pins, leaving a combinational netlist
    that an ATPG tool can treat as a truth table.  ``-test_mode``/``-clock`` are
    accepted and ignored by the pass.

``nl2bench`` then converts that netlist to BENCH and ``quaigh atpg`` produces
test vectors; its log carries the only number that means anything,
``N% coverage``.

The parsers below read the artefacts instead of trusting a log: a stage that
silently did nothing is exactly the failure mode this module exists to catch,
so ``measure()`` reports the mapped flop count, the replaced scan flop count and
the sequential cells still left in the cutaway netlist (which must be zero).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from . import dft

__all__ = [
    "Stage",
    "STAGES",
    "ARTIFACTS",
    "MappedNetlist",
    "Cutaway",
    "chain_script",
    "command",
    "scan_cells",
    "sequential_cells",
    "port_counts",
    "atpg_coverage",
    "measure",
    "dump",
]

#: Where each stage writes, so a later run (and ``measure()``) can find it
#: without being told.  The order of this mapping is the order of execution.
ARTIFACTS = {
    "mapped": "1-mapped.v",
    "scanned": "2-scanned.v",
    "cutaway": "3-cutaway.v",
    "bench": "4-cutaway.bench",
    "test_vectors": "5-test-vectors.txt",
    "atpg_log": "atpg.log",
}

#: A Yosys-written cell instance of an IHP standard cell.
_CELL_RE = re.compile(r"^\s+(sg13cmos5l_[A-Za-z0-9_]+)\s+(?:#\(.*\)\s*)?\\?\S+\s*\(",
                      re.MULTILINE)

#: A Yosys internal (unmapped) cell instance, e.g. ``\$dff`` or ``$and``.
_INTERNAL_RE = re.compile(r"^\s+\\?(\$[A-Za-z0-9_]+)\s+(?:#\(.*\)\s*)?\\?\S+\s*\(",
                          re.MULTILINE)

#: Sequential cell families, by Yosys internal name prefix.
_SEQUENTIAL_PREFIXES = ("$dff", "$adff", "$sdff", "$dffe", "$adffe", "$sdffe",
                        "$sdffce", "$dlatch", "$sr", "$_DFF", "$_SDFF", "$_DLATCH",
                        "$_ALDFF")

#: ``quaigh`` prints, for example, ``87.4% coverage (1234/1412 faults)``.
_COVERAGE_RE = re.compile(r"([\d.]+)%\s+coverage")


@dataclass(frozen=True)
class Stage:
    """One command of the chain and what it depends on."""

    name: str
    command: str
    requires: str

    def render(self, **kwargs) -> str:
        return self.command.format(**kwargs)


#: Executed in this order; ``requires`` records the dependency that makes the
#: order mandatory rather than conventional.
STAGES = (
    # `synth` does not map to a liberty library on its own (its `map` stage ends
    # with `abc -fast`, and no `dfflibmap` at all), so the two mapping passes are
    # named explicitly: `abc` turns the combinational logic into library gates,
    # `dfflibmap` turns `$dff`/`$dffe` into flop cells.
    Stage("map",
          "synth -top {top} -flatten\n"
          "abc -liberty {liberty}\n"
          "opt_clean\n"
          "dfflibmap -liberty {liberty}\n"
          # ``dfflibmap`` implements an enable flop as a flop plus a ``$mux``
          # (this library has no enable flop), so those muxes have to go back
          # through ``techmap`` and ``abc`` -- otherwise the netlist still holds
          # RTLIL cells, ``write_verilog`` writes them as ternaries, and an ATPG
          # reader that only speaks library cells refuses the file.
          "techmap\n"
          "opt -fast\n"
          "abc -liberty {liberty}\n"
          "opt_clean -purge",
          "scan_replace matches cell type names, so the flops must be library "
          "cells before it can see them"),
    Stage("scan", "scan_replace -json_mapping {mapping}",
          "the mapping file is a JSON object of cell -> scan cell, generated "
          "from the library that will actually be used"),
    Stage("cut",
          "sdff_cut -json_mapping {mapping} -test_mode {test_mode} "
          "-clock {clock} {macros}",
          "hard macros are cut by instance name; the netlist must be flattened "
          "for those names to be unambiguous"),
)


def chain_script(sources, liberty, mapping, out_dir, top="vexriscv",
                 test_mode="test_mode", clock="sys_clk", macros=("u_ram", "u_rom"),
                 stat=True):
    """The Yosys script for the whole chain, ending in the cutaway netlist."""

    out = Path(out_dir)
    macro_args = " ".join(f"-macro {name}" for name in macros)
    lines = [f"read_verilog {Path(source)}" for source in sources]
    lines.append(f"hierarchy -top {top}")
    for stage in STAGES:
        lines.extend(stage.render(top=top, liberty=liberty, mapping=mapping,
                                  test_mode=test_mode, clock=clock,
                                  macros=macro_args).splitlines())
        if stage.name == "map":
            # the mapped netlist is what the next stage is measured against
            lines.append(f"write_verilog -noattr {out / ARTIFACTS['mapped']}")
        elif stage.name == "scan":
            lines.append(f"write_verilog -noattr {out / ARTIFACTS['scanned']}")
    # ``sdff_cut`` leaves helper modules behind; flatten and clean so the
    # cutaway netlist is one combinational module with only pin-level ports.
    lines += ["hierarchy", "flatten", "opt_clean"]
    if stat:
        lines.append("stat")
    lines.append(f"write_verilog -noattr {out / ARTIFACTS['cutaway']}")
    return "\n".join(lines) + "\n"


def command(out_dir, *, liberty, mapping, sources, top="vexriscv",
            macros=("u_ram", "u_rom"), script=None):
    """The shell command that runs the whole chain.

    ``nl2bench`` and ``quaigh`` are separate commands on purpose: they need the
    cutaway netlist to be written first, and their failures (a netlist that is
    not gate level, a bench with floating nodes) are reported by them, not by
    Yosys.
    """

    out = Path(out_dir)
    script = out / "chain.ys" if script is None else Path(script)
    return (
        f"mkdir -p {out} && "
        f"cat > {script} <<'__CHAIN__'\n"
        + chain_script(sources, liberty, mapping, out, top=top, macros=macros)
        + "__CHAIN__\n"
        f"yosys -m \"$DIFETTO_PLUGIN\" -s {script} && "
        f"nl2bench --output {out / ARTIFACTS['bench']} --msb-first "
        f"{out / ARTIFACTS['cutaway']} --lib-file {liberty} && "
        f"quaigh atpg --output {out / ARTIFACTS['test_vectors']} "
        f"{out / ARTIFACTS['bench']}"
    )


# -- reading what the chain produced -----------------------------------------

def _text(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None


def _instances(text, pattern):
    if text is None:
        return {}
    counts = {}
    for name in pattern.findall(text):
        counts[name] = counts.get(name, 0) + 1
    return counts


def _suffix(cell):
    return dft._split_prefix(cell, "sg13cmos5l")


def scan_cells(text):
    """Scan flip-flops by cell name (``sg13cmos5l_sdfrbpq_1`` -> count)."""

    scan_names = set(dft.SCAN_CELL_SUFFIXES.values())
    return {cell: count for cell, count in _instances(text, _CELL_RE).items()
            if _suffix(cell) in scan_names}


def sequential_cells(text):
    """Sequential cells still present, by name.

    In the cutaway netlist this must be empty: anything left is a flop ATPG
    cannot control, and the coverage number would then describe a different
    circuit than the one that gets manufactured.
    """

    cells = {name: count for name, count in _instances(text, _INTERNAL_RE).items()
             if any(name.startswith(prefix) or prefix in name
                    for prefix in _SEQUENTIAL_PREFIXES)}
    # an unmapped library flop is still a flop, even with a real name
    flop_names = set(dft.SCAN_CELL_SUFFIXES).union(dft.SCAN_CELL_SUFFIXES.values())
    for cell, count in _instances(text, _CELL_RE).items():
        if _suffix(cell) in flop_names:
            cells[cell] = cells.get(cell, 0) + count
    return cells


def port_counts(text):
    """``(inputs, outputs)`` of the cutaway module, or ``(None, None)``."""

    if text is None:
        return None, None
    return (len(re.findall(r"^\s+input\s", text, re.MULTILINE)),
            len(re.findall(r"^\s+output\s", text, re.MULTILINE)))


def atpg_coverage(log_text):
    """The coverage ``quaigh`` finished with, or ``None``.

    Measured on the VexRiscv SoC, the run prints several figures and they are
    not the same number: 87.22 % after random pattern generation, then 99.26 %
    once the patterns are compressed ("Kept 1882 patterns, detecting
    47641/47998 faults").  Taking the first match reports the intermediate
    milestone as if it were the result, so this takes the last one.

    ``None`` is not zero: it means no ATPG run happened, which is a different
    fact from "ATPG ran and covered nothing".
    """

    if not log_text:
        return None
    matches = _COVERAGE_RE.findall(log_text)
    return float(matches[-1]) if matches else None


@dataclass(frozen=True)
class MappedNetlist:
    path: Path
    flops: dict
    unmapped: dict

    @property
    def flop_count(self):
        return sum(self.flops.values())

    @property
    def unmapped_count(self):
        return sum(self.unmapped.values())


@dataclass(frozen=True)
class Cutaway:
    path: Path
    inputs: int
    outputs: int
    sequential: dict

    @property
    def sequential_count(self):
        return sum(self.sequential.values())

    @property
    def is_combinational(self):
        return self.sequential_count == 0


def measure(out_dir):
    """What the artefacts in ``out_dir`` actually say.

    Every field is ``None`` when the corresponding artefact is missing: a stage
    that did not run cannot be reported as a pass, and it cannot be reported as
    a failure either.
    """

    out = Path(out_dir)
    mapped_text = _text(out / ARTIFACTS["mapped"])
    scanned_text = _text(out / ARTIFACTS["scanned"])
    cutaway_text = _text(out / ARTIFACTS["cutaway"])
    atpg_log = _text(out / ARTIFACTS["atpg_log"])
    vectors = _text(out / ARTIFACTS["test_vectors"])

    mapped = None
    if mapped_text is not None:
        flops = {cell: count for cell, count in _instances(mapped_text, _CELL_RE).items()
                 if _suffix(cell) in set(dft.SCAN_CELL_SUFFIXES).union(
                     dft.SCAN_CELL_SUFFIXES.values())}
        mapped = MappedNetlist(
            out / ARTIFACTS["mapped"], flops,
            {name: count for name, count in sequential_cells(mapped_text).items()
             if name not in flops})

    replaced = scan_cells(scanned_text) if scanned_text is not None else None
    inputs, outputs = port_counts(cutaway_text)
    cutaway = None
    if cutaway_text is not None:
        cutaway = Cutaway(out / ARTIFACTS["cutaway"], inputs, outputs,
                          sequential_cells(cutaway_text))

    return {
        "mapped_flops": None if mapped is None else mapped.flop_count,
        "mapped_flops_unmapped": None if mapped is None else mapped.unmapped_count,
        "scan_flops": None if replaced is None else sum(replaced.values()),
        "cutaway_inputs": inputs,
        "cutaway_outputs": outputs,
        "cutaway_sequential_cells": (None if cutaway is None
                                     else cutaway.sequential_count),
        "atpg_fault_coverage": atpg_coverage(atpg_log),
        "test_vectors": None if vectors is None else sum(
            1 for line in vectors.splitlines() if line.strip()),
        "artifacts": {key: (out / name).is_file()
                      for key, name in ARTIFACTS.items()},
    }


def dump(measurement, path):
    """Store a measurement where the evidence record can pick it up."""

    Path(path).write_text(json.dumps(measurement, indent=2, sort_keys=True) + "\n",
                          encoding="utf-8")
    return Path(path)
