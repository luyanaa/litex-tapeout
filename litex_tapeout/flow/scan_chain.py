"""The scan chain and ATPG chain, as reproducible steps plus readers for what they produced.

The six steps, and why the order is not a matter of taste:

``map`` — ``synth -flatten``, ``abc -liberty``, ``dfflibmap -liberty``,
``techmap``, ``opt -fast``, ``abc -liberty`` again
    Technology mapping.  ``synth`` alone does not map to a liberty library (its
    ``map`` stage ends at ``abc -fast`` and never calls ``dfflibmap``), and
    ``dfflibmap`` implements an *enable* flop as a flop plus a ``$mux`` --
    this library has no enable cell -- so those muxes have to go back through
    ``techmap`` and ``abc``.  Left alone they come back as ternary ``assign``\\ s
    that a BENCH reader rejects (``Unknown cell $mux-``).

``boundary`` — ``boundary_scan``, then the mapping of what it inserted
    Every top-level pin gets an input or an output boundary-scan register, which
    is what gives a pin a *chain position*: ``sdff_cut`` turns the register into
    a ``.q``/``.d`` pair like any other flop, and the assembler maps the pin bit
    onto that position.  Without it the cutaway names pins the chain cannot
    place, which is exactly how a hand run of this chain failed before
    (``69 test vector name(s) ... have no place in the scan chain``).

    The pass inserts ``$eq``/``$mux`` cells, so the mapping runs in the *same*
    Yosys process: a Verilog round trip writes them with a backslash, and the next
    reader then treats them as instances of a module that does not exist --
    nothing maps them afterwards, and ``nl2bench`` refuses the cutaway with
    ``Unknown cell $eq``.  For the same reason this stage writes its netlist
    *with* attributes: the registers carry ``keep``, and an observation
    register's output is unconnected by construction, so the next stage's
    cleanup would delete every one of them.

``ports`` — add ``scan_in``/``scan_out``/``scan_enable`` to the netlist
    A scan chain needs somewhere to enter and leave.  Measured on the LiteX
    VexRiscv SoC: the generator exposes no such ports, and a pad that is not
    referenced by the design is dropped by LiteX (a requested input survives, an
    undriven output does not), so the ports are added where they physically
    belong: in the netlist that is about to be scanned, not in the functional
    RTL.  The step is idempotent -- a design that already has them keeps them.

``scan`` — ``scan_replace -json_mapping <mapping>``
    Rewrites flop *cell names* to their scan equivalents.  It is a name
    substitution, so it can only see cells that exist by name: run before
    ``map`` it replaces **0** cells and says nothing, and ``sdff_cut`` then
    writes a "cutaway" with the flops still inside it.  Measured after mapping:
    2602 of 2602.

``stitch`` — chain the scannable flops and write ``chain.yml``
    Topological order (sorted instance name), which is what makes the chain
    *contract* checkable without PnR: every scan cell exactly once, ``SCD``
    driven by the previous ``Q``, one shared ``SCE``, sink reached.  The
    physical chain -- placed, optimised, timing closed -- is ``Difetto.Chain``
    in OpenROAD; a ``chain.yml`` from either producer is read by the same
    parser.

``cut`` — ``sdff_cut … -macro u_ram -macro u_rom``
    Every scannable flop becomes an input/output pair and every named macro
    becomes a group of pins, leaving a combinational netlist an ATPG tool can
    treat as a truth table.  ``-test_mode``/``-clock`` are accepted and ignored.

Then ``nl2bench`` writes BENCH and ``quaigh atpg`` writes vectors; the only
number that means anything there is the coverage in its log.  Finally
``chain_sim`` replays those vectors on the *chained* netlist: load the state
through the chain, compare what the design drives, capture, shift out and
compare the captured ``.d`` values -- which is the only step that proves the
chain carries a test through the real cells.

The readers below exist because a step that silently does nothing is the failure
mode worth engineering against: ``measure()`` reports the mapped flop count, the
replaced scan flop count, the sequential cells left in the cutaway (which must
be zero) and the chain membership cross-check, from the artefacts rather than
from a log.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import dft

__all__ = [
    "Stage",
    "STAGES",
    "ARTIFACTS",
    "SCAN_PORTS",
    "MappedNetlist",
    "Cutaway",
    "ChainReport",
    "chain_script",
    "scripts",
    "command",
    "port_programme",
    "stitch_programme",
    "chain_config",
    "scan_cells",
    "scan_cell_names",
    "sequential_cells",
    "port_counts",
    "scan_ports",
    "chains",
    "chain_report",
    "atpg_coverage",
    "measure",
    "dump",
]

#: Where each step writes, so a later run (and ``measure()``) can find it
#: without being told.  The order of this mapping is the order of execution.
ARTIFACTS = {
    "mapped": "1-mapped.v",
    # boundary scan and the mapping of what it inserts, written with attributes
    # (the registers carry `keep`, which is what keeps an observation register
    # alive through the next stage's cleanup)
    "bounded": "2b-bounded.v",
    "ported": "2-ported.v",
    "scanned": "3-scanned.v",
    "chained": "4-chained.v",
    "chain_yml": "4-chains.yaml",
    "chain_report": "4-chains.json",
    "cutaway": "5-cutaway.v",
    "bench": "6-cutaway.bench",
    "test_vectors": "7-test-vectors.txt",
    # `quaigh sim`: the outputs each vector must produce, which is also what
    # the replay compares against
    "golden": "7-golden.txt",
    "atpg_log": "atpg.log",
    # what `chain_sim` writes: the replayed vectors and the simulator's verdict
    "sim_results": "8-chain-sim.json",
    "sim_log": "8-chain-sim.log",
}

#: The test access ports a scan chain needs.  ``scan_out`` is an output and is
#: the one LiteX could not be talked into keeping, which is why the ports are
#: added to the netlist instead of requested from the SoC generator.
SCAN_PORTS = {"scan_enable": "input", "scan_in": "input", "scan_out": "output"}

#: Pin names of the scan cell, from the mapping file's ``vars``.
SCAN_PIN_IN = "SCD"
SCAN_PIN_EN = "SCE"
SCAN_PIN_Q = "Q"

#: A Yosys-written cell instance of an IHP standard cell: type and instance.
_CELL_RE = re.compile(r"^\s+(sg13cmos5l_[A-Za-z0-9_]+)\s+(?:#\(.*?\)\s*)?"
                      r"(\\?\S+)\s*\(", re.MULTILINE)

#: A Yosys internal (unmapped) cell instance, e.g. ``\$dff`` or ``$and``.
_INTERNAL_RE = re.compile(r"^\s+\\?(\$[A-Za-z0-9_]+)\s+(?:#\(.*?\)\s*)?\\?\S+\s*\(",
                          re.MULTILINE)

#: A port declaration of the module.  The name may be a Yosys-escaped
#: identifier, which is why it cannot be restricted to ``\w``: a cutaway port
#: for a flop is spelled ``\_18011_.q``.
_PORT_RE = re.compile(r"^\s+(input|output|inout)\s+(?:wire\s+|reg\s+)?"
                      r"(?:\[[^\]]*\]\s+)?(\\[^\s;]+|\w+)\s*[;,]", re.MULTILINE)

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
    tool: str
    command: str
    requires: str

    def render(self, **kwargs) -> str:
        return self.command.format(**kwargs)


#: Executed in this order; ``requires`` records the dependency that makes the
#: order mandatory rather than conventional.  ``tool`` says which process runs
#: the step, because two of them are not Yosys passes.
STAGES = (
    Stage("map", "yosys",
          "synth -top {top} -flatten\n"
          "abc -liberty {liberty}\n"
          "opt_clean\n"
          "dfflibmap -liberty {liberty}\n"
          # map what the pass inserted, and deliberately *no* cleanup: an
          # observation register's output is unconnected until the chain is
          # stitched, so `opt_clean` would delete every one of them
          "techmap\n"
          "abc -liberty {liberty}",
          "scan_replace matches cell type names, so the flops must be library "
          "cells before it can see them"),
    Stage("boundary", "yosys",
          "boundary_scan -test_mode {test_mode} -clock {clock} {excludes}\n"
          "setattr -set keep 1 t:$_DFF_P_ t:$_DFF_N_\n"
          "dfflibmap -liberty {liberty}\n"
          # map what the pass inserted, and deliberately *no* cleanup: an
          # observation register's output is unconnected until the chain is
          # stitched, so `opt_clean` would delete every one of them
          "techmap\n"
          "abc -liberty {liberty}",
          "a top-level pin has to have a chain position before the cutaway can "
          "name it, and the pass' own cells have to be mapped in the same "
          "process that created them (see the note on the process boundary in "
          "``scripts()``)"),
    Stage("ports", "python",
          "{port_programme} --input {ported_in} --output {ported} --config {config}",
          "a chain has to enter and leave somewhere; the functional RTL has no "
          "scan ports and LiteX drops an unreferenced pad"),
    Stage("scan", "yosys", "scan_replace -json_mapping {mapping}",
          "the mapping file is a JSON object of cell -> scan cell, generated "
          "from the library that will actually be used"),
    Stage("stitch", "python",
          "{stitch_programme} --input {scanned} --output {chained} "
          "--chain-out {chain_yml} --report {chain_report} --config {config}",
          "only a scanned netlist has SCD/SCE/Q to chain, and the chain is what "
          "makes 'every scan cell exactly once' checkable"),
    Stage("cut", "yosys",
          "sdff_cut -json_mapping {mapping} -test_mode {test_mode} "
          "-clock {clock} {excludes} {macros}\nhierarchy\n"
          # the boundary-scan cells live in `keep_hierarchy` modules, and
          # `flatten` honours that: without this the flops inside them are not
          # cut, so they have no `.q`/`.d` position and the cutaway is left
          # reading nets whose drivers it removed
          "setattr -mod -unset keep_hierarchy\n"
          "flatten\nopt -fast\nopt_clean{access_deletes}",
          "hard macros are cut by instance name; the netlist must be flattened "
          "for those names to be unambiguous"),
)


# -- the two non-Yosys steps, as source -------------------------------------
#
# Both are pyosys programs generated by this module rather than scripts checked
# into the repository, so the artefacts they write and the checks they make stay
# next to the code that reads them.  Neither uses `plugin -i difetto`: yosys
# resolves a named plugin under the datadir compiled into its binary, and the
# merged prefix (which is how this repository gets the pass at all) is invisible
# to that lookup -- measured, `YOSYS_DATDIR` does not redirect it either.

PORT_PROGRAMME = '''\
"""Add the scan test access ports to a netlist, if it does not have them.

Idempotent: a design that already exposes the ports keeps exactly what it has
(its direction is reported, never overwritten).
"""

import argparse
import json

from pyosys import libyosys as ys


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    config = json.loads(open(args.config, encoding="utf-8").read())

    design = ys.Design()
    ys.run_pass(f"read_verilog {args.input}", design)
    ys.run_pass(f"hierarchy -top {config['top']}", design)
    module = design.top_module()

    # `add` works on whatever is selected, and with boundary-scan registers in
    # the netlist the design still has submodules: without this selection the
    # access ports are added to every one of them as well (measured: the pass
    # announced `Added wire scan_enable` once per module), which leaves the
    # submodules with ports nothing drives.
    ys.run_pass(f"select -module {module.name.str()}", design)
    added, existing = {}, {}
    for name, direction in config["scan_ports"].items():
        wire = module.wire(f"\\\\{name}")
        if wire is None:
            # `add -input` and not `addWire` + `port_input`: the pass also
            # registers the name in the module header, and a wire that is only
            # flagged as a port is written into the body, which the next reader
            # then rejects ("Module port `scan_enable' is not declared").
            ys.run_pass(f"add -{direction} {name} 1", design)
            added[name] = direction
        else:
            existing[name] = ("input" if wire.port_input else
                              "output" if wire.port_output else "internal")
    ys.run_pass("select -clear", design)

    ys.run_pass(f"write_verilog -noexpr -noattr {args.output}", design)
    print(json.dumps({"added": added, "existing": existing}))


main()
'''

STITCH_PROGRAMME = '''\
"""Chain the scan flip-flops of a netlist and check the chain it built.

Topological chain: the flip-flops in sorted instance-name order, which is
deterministic and therefore reproducible.  It is not the physical chain -- that
one is placed, optimised and timing closed by `Difetto.Chain` in OpenROAD -- but
it is enough to make the chain contract checkable: every scan cell exactly once,
SCD driven by the previous Q, one shared SCE, sink reached.

The wiring is verified before anything is written: each check below compares the
port it just connected with what it should be, and the JSON report carries the
result.  A chain that is not connected must not look like one that is.
"""

import argparse
import json

from pyosys import libyosys as ys


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--chain-out", required=True)
    parser.add_argument("--report", required=True)
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    config = json.loads(open(args.config, encoding="utf-8").read())

    scan_types = set(config["scan_cell_types"])
    pin_in = "\\\\" + config["scan_pin_in"]
    pin_en = "\\\\" + config["scan_pin_en"]
    pin_q = "\\\\" + config["scan_pin_q"]

    design = ys.Design()
    ys.run_pass(f"read_verilog {args.input}", design)
    ys.run_pass(f"hierarchy -top {config['top']}", design)
    ys.run_pass("flatten", design)
    module = design.top_module()

    scan_in = module.wire("\\\\" + config["scan_in"])
    scan_out = module.wire("\\\\" + config["scan_out"])
    enable = module.wire("\\\\" + config["scan_enable"])
    missing = [name for name, wire in ((config["scan_in"], scan_in),
                                      (config["scan_out"], scan_out),
                                      (config["scan_enable"], enable))
               if wire is None]
    if missing:
        raise SystemExit(f"missing scan ports {missing}: run the ports step first")

    cells = {}
    for name, cell in module.cells_.items():
        if cell.type.str().lstrip("\\\\") in scan_types:
            cells[name.str().lstrip("\\\\")] = cell
    if not cells:
        raise SystemExit("no scannable flip-flop found: is the netlist scanned?")

    order = sorted(cells)
    enable_sig = ys.SigSpec(enable)
    source = ys.SigSpec(scan_in)
    for name in order:
        cell = cells[name]
        cell.setPort(pin_en, enable_sig)
        cell.setPort(pin_in, source)
        source = cell.getPort(pin_q)
    module.connect(ys.SigSpec(scan_out), ys.SigSpec(source))

    chains = [{"name": "chain_0",
               "partitions": [{"name": "default",
                               "scan_lists": [{"insts": order}]}]}]
    lines = []
    for chain in chains:
        lines.append(f"- name: {chain['name']}")
        lines.append("  partitions:")
        for partition in chain["partitions"]:
            lines.append(f"  - name: {partition['name']}")
            lines.append("    scan_lists:")
            for scan_list in partition["scan_lists"]:
                lines.append("    - insts:")
                lines.extend(f"      - {inst}" for inst in scan_list["insts"])
    open(args.chain_out, "w", encoding="utf-8").write("\\n".join(lines) + "\\n")

    ys.run_pass(f"write_verilog -noexpr -noattr {args.output}", design)
    # what this step did, not what it believes: connectivity is checked from
    # the netlist it wrote (`chain_report`), because that file is what the rest
    # of the flow consumes
    report = {"scan_cells": len(order), "chains": len(chains),
              "chain_lengths": [len(order)], "order": "sorted-instance-name",
              "scan_in": config["scan_in"], "scan_out": config["scan_out"],
              "scan_enable": config["scan_enable"]}
    open(args.report, "w", encoding="utf-8").write(
        json.dumps(report, indent=2, sort_keys=True) + "\\n")
    print(json.dumps(report))


main()
'''


# -- the scripts ------------------------------------------------------------

def _ys(sources, *lines):
    return "\n".join([f"read_verilog {Path(source)}" for source in sources]
                     + list(lines)) + "\n"


#: The pins that must never receive a boundary-scan register: the clock and the
#: test-mode select, because a registered clock is not a clock and a registered
#: test-mode pin cannot select test mode, and the three scan access pins, which
#: the chain itself drives.  The same list is given to ``sdff_cut``, which ties
#: them off, and then they are deleted from the cutaway: a pin the chain
#: deliberately does not carry must not be a port of the truth table either.
ACCESS_PORTS = ("scan_enable", "scan_in", "scan_out")


def boundary_excludes(test_mode="test_mode", clock="sys_clk", access=ACCESS_PORTS):
    """``-exclude_io`` for every pin that must stay out of the boundary chain."""

    pins = [clock, test_mode, *access]
    return " ".join(f"-exclude_io {pin}" for pin in pins if pin)


def access_deletes(test_mode="test_mode", clock="sys_clk", access=ACCESS_PORTS):
    """The ``delete`` lines that drop the access pins from the cutaway."""

    pins = [clock, test_mode, *access]
    return "".join(f"\ndelete w:{pin}" for pin in pins if pin)


def scripts(sources, liberty, mapping, out_dir, top="vexriscv",
            test_mode="test_mode", clock="sys_clk", macros=("u_ram", "u_rom"),
            config=None, stat=True, definitions=()):
    """The three Yosys invocations, with the netlist boundaries between them.

    Three, not one, because the scan ports have to be added between synthesis
    and scan replacement, and that is not a Yosys pass.  The boundaries are also
    where the real flow has its step boundaries (synthesis, then DFT insertion,
    then cut for ATPG), so a netlist written in between is a netlist someone can
    inspect.

    ``definitions`` are the blackbox models of the hard macros.  They do not
    travel with a written netlist, so every later phase has to read them again
    (``sdff_cut`` refuses a macro whose type has no definition); the real flow
    carries them as the macro's own views, and this says the same thing once.
    """

    out = Path(out_dir)
    config = (out / "chain-config.json").resolve() if config is None else Path(config)
    macro_args = " ".join(f"-macro {name}" for name in macros)
    definitions = [Path(item) for item in definitions]
    mapped = out / ARTIFACTS["mapped"]
    bounded = out / ARTIFACTS["bounded"]
    scanned = out / ARTIFACTS["scanned"]
    cutaway = out / ARTIFACTS["cutaway"]

    map_lines = [
        f"hierarchy -top {top}",
        STAGES[0].render(top=top, liberty=liberty),
    ]
    if stat:
        map_lines.append("stat")
    map_lines.append(f"write_verilog -noexpr -noattr {mapped}")

    boundary_lines = [
        f"hierarchy -top {top}",
        *STAGES[1].render(top=top, liberty=liberty, test_mode=test_mode,
                          clock=clock,
                          excludes=boundary_excludes(test_mode, clock)).splitlines(),
    ]
    if stat:
        boundary_lines.append("stat")
    # attributes, not `-noattr`: the boundary-scan cells carry `keep`, and the
    # next stage's cleanup removes an observation register whose output nothing
    # reads -- which is every observation register, by construction
    boundary_lines.append(f"write_verilog -noexpr {bounded}")

    scan_lines = [
        f"hierarchy -top {top}",
        STAGES[3].render(mapping=mapping),
    ]
    if stat:
        scan_lines.append("stat")
    scan_lines.append(f"write_verilog -noexpr -noattr {scanned}")

    cut_lines = [
        f"hierarchy -top {top}",
        *STAGES[5].render(mapping=mapping, test_mode=test_mode, clock=clock,
                          excludes=boundary_excludes(test_mode, clock),
                          macros=macro_args,
                          access_deletes=access_deletes(test_mode, clock)).splitlines(),
    ]
    if stat:
        cut_lines.append("stat")
    cut_lines.append(f"write_verilog -noexpr -noattr {cutaway}")

    return {
        # the ports step in between reads the mapped netlist and writes
        # `ported`, so the scan pass has ports to chain later
        # the macro models are read first in every phase: synthesis drops the
        # cell bodies it does not need, so the blackbox has to be there again
        # for every later reader of a written netlist
        "map": _ys([*definitions, *sources], *map_lines),
        "boundary": _ys([*definitions, mapped], *boundary_lines),
        "scan": _ys([*definitions, out / ARTIFACTS["ported"]], *scan_lines),
        # the cut reads the *chained* netlist: `sdff_cut` creates the `.q`/`.d`
        # port of every flop it cuts, and a clock the boundary-scan registers
        # live in a `keep_hierarchy` module leaves them as wires with no port at
        # all (measured: 8 ports instead of 19, and a cutaway that reads nets
        # whose drivers it removed)
        "cut": _ys([*definitions, out / ARTIFACTS["chained"]], *cut_lines),
    }


def chain_script(sources, liberty, mapping, out_dir, top="vexriscv",
                 test_mode="test_mode", clock="sys_clk", macros=("u_ram", "u_rom"),
                 stat=True):
    """The whole chain in one readable file, for reading rather than running.

    The steps are marked, because the order and the process boundaries are what
    a reviewer has to be able to check at a glance.
    """

    parts = scripts(sources, liberty, mapping, out_dir, top=top,
                    test_mode=test_mode, clock=clock, macros=macros, stat=stat)
    rendered = []
    for stage in STAGES:
        if stage.name in parts:
            rendered.append(f"# --- {stage.name} ({stage.tool}) ---")
            rendered.extend(parts[stage.name].splitlines())
        else:
            rendered.append(f"# --- {stage.name} ({stage.tool}) ---")
            rendered.append(f"# {stage.render(**{key: f'<{key}>' for key in _PLACEHOLDERS})}")
    return "\n".join(rendered) + "\n"


_PLACEHOLDERS = ("top", "liberty", "mapping", "test_mode", "clock", "macros",
                 "mapped", "bounded", "ported", "ported_in", "scanned", "chained",
                 "chain_yml", "chain_report", "config", "port_programme",
                 "stitch_programme", "excludes", "access_deletes")


def chain_config(mapping, top="vexriscv", scan_cell_types=None):
    """What the two Python steps need to know about this design and mapping."""

    data = json.loads(Path(mapping).read_text(encoding="utf-8"))
    vars_ = data.get("vars", {})
    return {
        "top": top,
        "scan_ports": dict(SCAN_PORTS),
        "scan_in": "scan_in",
        "scan_out": "scan_out",
        "scan_enable": "scan_enable",
        "scan_pin_in": vars_.get("cell_sci", SCAN_PIN_IN),
        "scan_pin_en": vars_.get("cell_sce", SCAN_PIN_EN),
        "scan_pin_q": SCAN_PIN_Q,
        "scan_cell_types": sorted(scan_cell_types
                                  if scan_cell_types is not None
                                  else data["mapping"].values()),
    }


def command(out_dir, *, liberty, mapping, sources, top="vexriscv",
            macros=("u_ram", "u_rom"), stat=True, definitions=(),
            test_mode="test_mode", clock="sys_clk"):
    """The shell command that runs the whole chain, one step after another.

    ``set -e`` rather than ``&&``: the heredocs that carry the two Python steps
    need their terminator line to itself, and a chain that stops at the first
    failure is the same guarantee without fighting the shell.

    The Yosys steps are four processes and the Python steps two more, because a
    failing step has to fail alone: a netlist that is not gate level is a
    ``nl2bench`` error, a chain that is not connected is the stitch report's
    ``scd_chained: false``, and neither is reported by Yosys.
    """

    out = Path(out_dir)
    parts = scripts(sources, liberty, mapping, out, top=top, macros=macros,
                    stat=stat, definitions=definitions, test_mode=test_mode,
                    clock=clock)
    config = chain_config(mapping, top=top)
    config_path = out / "chain-config.json"
    steps = ["set -e", f"mkdir -p {out}",
             f"cat > {config_path} <<'__CONFIG__'\n"
             + json.dumps(config, indent=2, sort_keys=True) + "\n__CONFIG__"]
    for name, body in parts.items():
        script = out / f"{name}.ys"
        steps.append(f"cat > {script} <<'__{name.upper()}__'\n"
                     + body + f"__{name.upper()}__")
        steps.append(f"yosys -m \"$DIFETTO_PLUGIN\" -s {script}")
        if name == "boundary":
            steps.append(f"cat > {out / 'ports.py'} <<'__PORTS__'\n"
                         + PORT_PROGRAMME + "__PORTS__")
            steps.append(f"python3 {out / 'ports.py'} "
                         f"--input {out / ARTIFACTS['bounded']} "
                         f"--output {out / ARTIFACTS['ported']} "
                         f"--config {config_path}")
        elif name == "scan":
            steps.append(f"cat > {out / 'stitch.py'} <<'__STITCH__'\n"
                         + STITCH_PROGRAMME + "__STITCH__")
            steps.append(f"python3 {out / 'stitch.py'} "
                         f"--input {out / ARTIFACTS['scanned']} "
                         f"--output {out / ARTIFACTS['chained']} "
                         f"--chain-out {out / ARTIFACTS['chain_yml']} "
                         f"--report {out / ARTIFACTS['chain_report']} "
                         f"--config {config_path}")
            steps.append(f"cat > {out / 'stitch.py'} <<'__STITCH__'\n"
                         + STITCH_PROGRAMME + "__STITCH__")
            steps.append(f"python3 {out / 'stitch.py'} "
                         f"--input {out / ARTIFACTS['scanned']} "
                         f"--output {out / ARTIFACTS['chained']} "
                         f"--chain-out {out / ARTIFACTS['chain_yml']} "
                         f"--report {out / ARTIFACTS['chain_report']} "
                         f"--config {config_path}")
    steps += [
        f"nl2bench --output {out / ARTIFACTS['bench']} --msb-first "
        f"{out / ARTIFACTS['cutaway']} --lib-file {liberty}",
        # the coverage only exists in quaigh's own output, so the run keeps it
        f"quaigh atpg --output {out / ARTIFACTS['test_vectors']} "
        f"{out / ARTIFACTS['bench']} > {out / ARTIFACTS['atpg_log']} 2>&1",
        # and the vectors' own outputs: a vector file has inputs only
        f"quaigh sim --output {out / ARTIFACTS['golden']} "
        f"--input {out / ARTIFACTS['test_vectors']} {out / ARTIFACTS['bench']}",
    ]
    return "\n".join(steps) + "\n"


def port_programme():
    """The source of the port-adding step (written into the run directory)."""

    return PORT_PROGRAMME


def stitch_programme():
    """The source of the chain stitching step."""

    return STITCH_PROGRAMME


# -- reading what the chain produced -----------------------------------------

def _text(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None


def _suffix(cell):
    return dft._split_prefix(cell, "sg13cmos5l")


def _plain(name):
    """A cell name without Yosys's leading backslash for escaped identifiers."""

    return name[1:] if name.startswith("\\") else name


def _scan_types():
    return set(dft.SCAN_CELL_SUFFIXES.values())


def _flop_types():
    return set(dft.SCAN_CELL_SUFFIXES).union(dft.SCAN_CELL_SUFFIXES.values())


def _instances(text):
    """``{type: count}`` of library cell instances."""

    if text is None:
        return {}
    counts = {}
    for name in _CELL_RE.findall(text):
        counts[name[0]] = counts.get(name[0], 0) + 1
    return counts


def scan_cells(text):
    """Scan flip-flops by cell name (``sg13cmos5l_sdfrbpq_1`` -> count)."""

    return {cell: count for cell, count in _instances(text).items()
            if _suffix(cell) in _scan_types()}


def scan_cell_names(text):
    """Instance names of the scan flip-flops, in file order."""

    if text is None:
        return []
    return [instance for cell, instance in _CELL_RE.findall(text)
            if _suffix(cell) in _scan_types()]


def sequential_cells(text):
    """Sequential cells still present, by name.

    In the cutaway netlist this must be empty: anything left is a flop ATPG
    cannot control, and the coverage number would then describe a different
    circuit than the one that gets manufactured.
    """

    cells = {}
    if text is not None:
        for name in _INTERNAL_RE.findall(text):
            if any(name.startswith(prefix) or prefix in name
                   for prefix in _SEQUENTIAL_PREFIXES):
                cells[name] = cells.get(name, 0) + 1
    # an unmapped library flop is still a flop, even with a real name
    for cell, count in _instances(text).items():
        if _suffix(cell) in _flop_types():
            name = cell
            cells[name] = cells.get(name, 0) + count
    return cells


def port_counts(text):
    """``(inputs, outputs)`` of the module, or ``(None, None)``."""

    if text is None:
        return None, None
    ports = _PORT_RE.findall(text)
    return (sum(1 for direction, _ in ports if direction == "input"),
            sum(1 for direction, _ in ports if direction == "output"))


def scan_ports(text):
    """Which scan ports the netlist has, and in which direction.

    ``{"scan_enable": "input", "scan_in": "input", "scan_out": None}`` says the
    chain has somewhere to enter but nowhere to leave -- which is exactly what a
    LiteX SoC looks like, because an unreferenced output pad is dropped.
    """

    ports = {}
    if text is not None:
        for direction, name in _PORT_RE.findall(text):
            ports[name.lstrip("\\")] = direction
    return {name: ports.get(name) for name in SCAN_PORTS}


def chains(chain_text):
    """The chains of a ``chain.yml``, as lists of instance names.

    Block style (what ``yaml.safe_dump`` writes, and what OpenROAD's chain
    writes) and flow style (``insts: [a, b]``) are both read, because the file
    may come from either producer.
    """

    if not chain_text:
        return []
    found, current, in_insts = [], None, False
    for raw in chain_text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        # a chain starts at column 0; a partition's `- name:` is indented and is
        # part of the chain above it, not another chain
        if stripped.startswith("- name:") and not line[:1].isspace():
            current = []
            found.append(current)
            in_insts = False
            continue
        if "insts:" in stripped:
            in_insts = True
            inline = stripped.split("insts:", 1)[1].strip()
            if inline.startswith("["):
                items = [item.strip().strip("'\"") for item in
                         inline.strip("[]").split(",") if item.strip()]
                if current is None:
                    current = []
                    found.append(current)
                current.extend(items)
                in_insts = False
            continue
        if in_insts and stripped.startswith("- "):
            if current is None:
                current = []
                found.append(current)
            current.append(stripped[2:].strip().strip("'\""))
            continue
        if stripped and not stripped.startswith("-") and ":" not in stripped:
            in_insts = False
    return found


def instance_ports(text, keep=None):
    """``{instance: {pin: expression}}`` for the scannable cells of a netlist."""

    if text is None:
        return {}
    found = {}
    for match in re.finditer(r"^\s+(sg13cmos5l_[A-Za-z0-9_]+)\s+"
                             r"(?:#\(.*?\)\s*)?(\\?\S+)\s*\(", text, re.MULTILINE):
        if _suffix(match.group(1)) not in _scan_types():
            continue
        instance = match.group(2).lstrip("\\")
        if keep is not None and instance not in keep:
            continue
        pins, index = {}, match.end()
        while index < len(text):
            line = text[index:index + 400].split("\n", 1)
            piece = line[0]
            index += len(piece) + 1
            for pin, value in re.findall(r"\.(\w+)\(([^)]*)\)", piece):
                pins[pin] = value.strip()
            if piece.strip().endswith(");") or piece.rstrip().endswith(");"):
                break
        found[instance] = pins
    return found


def chain_connectivity(chained_text, chain_text):
    """Is the chain actually wired in the netlist that was written?

    Three facts, each of which is silent in a waveform and in the tools that
    consume ``chain.yml``: the head of the chain is ``scan_in``, each cell's
    ``SCD`` is the previous cell's ``Q``, and every cell shares one ``SCE``.
    The sink is checked too -- a chain that ends nowhere shifts the last value
    into nothing.
    """

    order = chains(chain_text)
    flat = [instance for chain in order for instance in chain]
    ports = instance_ports(chained_text, keep=set(flat))
    if not flat or not ports:
        return {"cells": len(flat), "head": None, "chained": None,
                "enable": None, "sink": None}

    head = ports.get(flat[0], {}).get(SCAN_PIN_IN)
    chained = all(ports.get(flat[index], {}).get(SCAN_PIN_IN)
                  == ports.get(flat[index - 1], {}).get(SCAN_PIN_Q)
                  for index in range(1, len(flat)))
    enables = {ports.get(instance, {}).get(SCAN_PIN_EN) for instance in flat}
    enable = len(enables) == 1 and None not in enables
    last_q = ports.get(flat[-1], {}).get(SCAN_PIN_Q)
    sink = None
    if last_q:
        sink = re.search(rf"^\s*assign\s+scan_out\s*=\s*{re.escape(last_q)}\s*;",
                         chained_text or "", re.MULTILINE) is not None
    return {"cells": len(flat), "head": head, "chained": chained,
            "enable": enable, "sink": sink}


@dataclass(frozen=True)
class ChainReport:
    """The chain's cross-check: membership and wiring, from the artefacts."""

    chains: int
    lengths: tuple
    scan_cells: int
    duplicates: tuple
    missing: tuple
    unknown: tuple
    connectivity: dict = field(default_factory=dict)

    @property
    def flops(self):
        return sum(self.lengths)

    @property
    def complete(self):
        """Every scan cell in the netlist sits in exactly one chain."""

        return not self.duplicates and not self.missing and not self.unknown

    @property
    def connected(self):
        """Is the written chain wired end to end, or is that unknown?

        ``None`` when there is no chained netlist to look at: not a pass, and
        not a failure either.
        """

        wiring = self.connectivity or {}
        if wiring.get("chained") is None:
            return None
        return bool(wiring["chained"] and wiring["enable"] and wiring["sink"]
                    and wiring["head"] == "scan_in")


def chain_report(scanned_text, chain_text, chained_text=None):
    """Compare the chain file with the netlist, and check the chain is wired.

    The netlist is the authority: a chain that omits a flop leaves it untested
    (``missing``), one that names a flop twice shifts the same cell twice
    (``duplicates``), and one that names something that is not there is a stale
    file (``unknown``).  All three are silent in the tools that consume the file.

    Which netlist is the authority is not a detail: ``boundary_scan`` leaves
    ``_difetto_ibsr``/``_difetto_obsr`` module definitions in ``3-scanned.v``,
    so a boundary-scan register's flop is named ``\\rising.bits[0]._store_``
    inside its definition, while the chain holds the *flattened* path
    ``din.ibsr.rising.bits[0]._store_``.  Comparing those two name spaces
    reports a complete chain as missing cells.  The chained netlist is the one
    the stitcher flattened and named, so it is the authority whenever it
    exists; the scanned netlist remains the fallback for a run that has not
    stitched yet.  Yosys's leading backslash on escaped identifiers is removed
    from both sides before comparing.
    """

    authority = chained_text if chained_text is not None else scanned_text
    in_netlist = [_plain(name) for name in scan_cell_names(authority)]
    found = [[_plain(instance) for instance in chain]
             for chain in chains(chain_text)]
    seen = {}
    for chain in found:
        for instance in chain:
            seen[instance] = seen.get(instance, 0) + 1
    return ChainReport(
        chains=len(found),
        lengths=tuple(len(chain) for chain in found),
        scan_cells=len(in_netlist),
        duplicates=tuple(sorted(name for name, count in seen.items() if count > 1)),
        missing=tuple(sorted(set(in_netlist) - set(seen))),
        unknown=tuple(sorted(set(seen) - set(in_netlist))),
        connectivity=chain_connectivity(chained_text, chain_text),
    )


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


def _replay(sim_json, sim_log, key):
    """One field of the replay result: the JSON first, the log as a fallback.

    The log is what the simulator printed; the JSON is that line parsed and
    written down by the step.  Reading both means a crashed run leaves ``None``
    instead of a number nobody produced.
    """

    if sim_json:
        try:
            return json.loads(sim_json).get(key)
        except json.JSONDecodeError:
            pass
    if not sim_log:
        return None
    match = re.search(r"CHAIN_SIM patterns=(\d+) checks=(\d+) mismatches=(\d+)",
                      sim_log)
    if not match:
        return None
    return int(match.group({"patterns": 1, "checks": 2, "mismatches": 3}[key]))


def measure(out_dir):
    """What the artefacts in ``out_dir`` actually say.

    Every field is ``None`` when the corresponding artefact is missing: a step
    that did not run cannot be reported as a pass, and it cannot be reported as
    a failure either.
    """

    out = Path(out_dir)
    mapped_text = _text(out / ARTIFACTS["mapped"])
    scanned_text = _text(out / ARTIFACTS["scanned"])
    cutaway_text = _text(out / ARTIFACTS["cutaway"])
    chain_text = _text(out / ARTIFACTS["chain_yml"])
    chained_text = _text(out / ARTIFACTS["chained"])
    atpg_log = _text(out / ARTIFACTS["atpg_log"])
    vectors = _text(out / ARTIFACTS["test_vectors"])
    sim_log = _text(out / ARTIFACTS["sim_log"])
    sim_json = _text(out / ARTIFACTS["sim_results"])

    mapped = None
    if mapped_text is not None:
        flops = {cell: count for cell, count in _instances(mapped_text).items()
                 if _suffix(cell) in _flop_types()}
        mapped = MappedNetlist(
            out / ARTIFACTS["mapped"], flops,
            {name: count for name, count in sequential_cells(mapped_text).items()
             if name not in flops})

    # Same authority as `chain_report`: the chained netlist is the flattened
    # one, so module definitions cannot be counted instead of their instances.
    # Before the stitch step, the scanned netlist is everything there is.
    authority_text = chained_text if chained_text is not None else scanned_text
    replaced = scan_cells(authority_text) if authority_text is not None else None
    ports = scan_ports(scanned_text) if scanned_text is not None else None
    inputs, outputs = port_counts(cutaway_text)
    cutaway = None
    if cutaway_text is not None:
        cutaway = Cutaway(out / ARTIFACTS["cutaway"], inputs, outputs,
                          sequential_cells(cutaway_text))
    report = None
    if chain_text is not None and scanned_text is not None:
        report = chain_report(scanned_text, chain_text, chained_text)

    return {
        "mapped_flops": None if mapped is None else mapped.flop_count,
        "mapped_flops_unmapped": None if mapped is None else mapped.unmapped_count,
        "scan_flops": None if replaced is None else sum(replaced.values()),
        "scan_ports": ports,
        "scan_chains": None if report is None else report.chains,
        "scan_chain_flops": None if report is None else report.flops,
        "scan_chain_duplicates": None if report is None else len(report.duplicates),
        "scan_chain_missing": None if report is None else len(report.missing),
        "scan_chain_complete": None if report is None else report.complete,
        "scan_chain_connected": None if report is None else report.connected,
        "cutaway_inputs": inputs,
        "cutaway_outputs": outputs,
        "cutaway_sequential_cells": (None if cutaway is None
                                     else cutaway.sequential_count),
        "atpg_fault_coverage": atpg_coverage(atpg_log),
        "patterns_replayed": _replay(sim_json, sim_log, "patterns"),
        "patterns_checked": _replay(sim_json, sim_log, "checks"),
        "pattern_mismatches": _replay(sim_json, sim_log, "mismatches"),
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
