"""Generate a profile's DFT variant and report honestly whether it can run.

`variants.py` derives the two configurations; this module is the part that knows
which *design* they are for and what the machine can actually do.  Two rules it
keeps:

* the contract is built from the real macro pins (the SRAM blackbox port list
  plus the LEF power pins), not from a hand-typed list, so a pin that changes in
  the macro changes what gets excluded from boundary scan;
* nothing is reported as verified because a flow exists.  ``evidence()`` says
  ``ready`` when the tools are present and the configurations were written, and
  every DFT rule stays ``unproven`` until an actual run produces a netlist,
  patterns and coverage.  This repository already has one example of a vacuous
  pass (an X-filled array comparing equal); a status field that can only say
  "ready to try" is the cheap defence against a second one.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import yaml

from ..ip.ihp_sram import _SIGNAL_PORTS  # the macro's blackbox port list
from ..ip.ihp_sram import MACRO as SRAM_MACRO
from ..pdk import DEFAULT_PROCESS, pdk_root
from . import dft, scan_chain, variants

__all__ = [
    "PROFILES",
    "Pin",
    "Definition",
    "Instance",
    "sram_pins",
    "sram_definition",
    "sram_instances",
    "library_cells",
    "contract",
    "netlist_bindings",
    "prepare",
    "capabilities",
    "shell_command",
    "yosys_pass_available",
    "evidence",
    "main",
]

ROOT = Path(__file__).resolve().parents[2]

#: The shell that actually has both halves: LibreLane and difetto's `sdff_cut`.
#: Composing it here (``flake.nix``) is deliberate -- neither upstream shell can
#: do it alone, and `nix-shell deps/librelane` has no DFT plugin while
#: `nix-shell deps/difetto` cannot even be evaluated (its default.nix is a
#: function whose arguments come from an outer layer).
NIX_FLAKES = "nix --extra-experimental-features \"nix-command flakes\""
SHELL = f"{NIX_FLAKES} develop . -c"


def shell_command(inner):
    """Wrap a command so it runs inside the composed DFT shell."""

    return f"{SHELL} {inner}"

#: Profiles that have a LibreLane configuration in the repository.
PROFILES = {"vexriscv": Path("flow/ihp130/vexriscv/config.yaml")}

STDCELL_LIBRARY = "sg13cmos5l_stdcell"
SRAM_LIBRARY = "sg13cmos5l_sram"

#: Pins that exist on the macro but not in the synthesis blackbox: they are real
#: supply connections, and they must never receive a boundary scan register.
POWER_PINS = {"VDD!": "supply", "VDDARRAY!": "supply", "VSS!": "ground"}

#: The macro's own test access port, as named by IHP.
TEST_PIN_PREFIX = "A_BIST_"

#: The net ``TestModeController`` drives once a scan session is owned.  Difetto
#: needs a *net* name, and the pad signal is not the right one: ``scan_enable``
#: reaches the core through a 2-FF synchroniser and is then gated by the
#: ownership FSM, so binding the chain to the pad would let it shift with no
#: owner.  The name is verified against the generated netlist by
#: :func:`netlist_bindings` rather than trusted.
OWNER_QUALIFIED_SCAN_ENABLE = "test_mode_scan_enable"
#: The functional chain must shift on the pad signal.  The test-mode
#: controller's owner-qualified net is itself built from scanned state
#: (``test_mode_fsm_state``, ``owner_mode``, ``scan_session``), so binding the
#: chain SCE to it makes the chain stop as soon as those stages are shifted.
#: The SRAM collar keeps the owner-qualified net in RTL.
SCAN_ENABLE_PAD = "scan_enable"

#: The module scan insertion is confined to at chip level.  Without
#: ``DFT_TOP_MODULE`` the chip flow would try to put boundary scan registers on
#: the pad cells, which have no logic to scan.
CHIP_DFT_TOP_MODULE = "vexriscv"


@dataclass(frozen=True)
class Pin:
    name: str
    electrical: str


@dataclass(frozen=True)
class Definition:
    name: str
    pins: tuple


@dataclass(frozen=True)
class Instance:
    instance: str
    definition: Definition


def sram_pins():
    """Every pin of the SRAM macro, classified the way the DFT contract reads it."""

    pins = []
    for _direction, name, _width in _SIGNAL_PORTS:
        if name == "CLK":
            electrical = "clock"
        elif name.startswith(TEST_PIN_PREFIX):
            electrical = "test"
        else:
            electrical = "digital"
        pins.append(Pin(name, electrical))
    pins.extend(Pin(name, electrical) for name, electrical in POWER_PINS.items())
    return tuple(pins)


def sram_definition():
    return Definition(SRAM_MACRO, sram_pins())


def sram_instances(names=("u_rom", "u_ram")):
    """One instance per SRAM macro the generated SoC contains."""

    definition = sram_definition()
    return tuple(Instance(name, definition) for name in names)


def _library_dir(library, process=DEFAULT_PROCESS, root=None):
    directory = (Path(root) if root is not None else pdk_root()) / process / "libs.ref" / library
    if not directory.is_dir():
        raise FileNotFoundError(f"{process}/{library} is not installed at {directory}")
    return directory


def library_cells(process=DEFAULT_PROCESS, root=None):
    """The standard cell library the scan mapping must be valid against."""

    lef = _library_dir(STDCELL_LIBRARY, process, root) / "lef"
    lefs = sorted(lef.glob("*.lef"))
    if not lefs:
        raise FileNotFoundError(f"no LEF under {lef}")
    cells = set()
    for path in lefs:
        try:
            cells |= dft.read_library_cells(path)
        except dft.DftError:
            # the technology LEF carries layers, not cells; it is not an error
            continue
    if not cells:
        raise dft.DftError(f"no cells found in the LEF of {lef}")
    return cells  # the LEF of the IHP library is the authoritative list


def contract(instances=None, process=DEFAULT_PROCESS, root=None, **kwargs):
    """The DFT contract, with the scan chain bound to the ``scan_enable`` pad.

    The chain SCE is the pad signal: the owner-qualified net is a function of
    scanned controller state, so it cannot stay high while the chain shifts.
    The SRAM collar keeps the owner-qualified net in RTL; ``scan_enable_wire``
    can still be overridden for a design without that constraint.
    """

    kwargs.setdefault("scan_enable_wire", SCAN_ENABLE_PAD)
    # First silicon uses the ATE-driven system clock for both shift and
    # capture: the scan cells keep their functional clock and the tester takes
    # over ``sys_clk``.  There is no separate scan clock pad to declare.
    kwargs.setdefault("scan_clock", "sys_clk")
    # The TAP, JTAG PHY and March engine are clocked by the tester, not by the
    # system clock.  Scanning them would split the chain by clock edge, so the
    # functional chain is confined to the system domain.
    kwargs.setdefault("scan_exclude_clocks", (
        "bist_clk", "jtag_tck", "jtag_neg_clk"))
    return dft.dft_contract(
        sram_instances() if instances is None else instances,
        library_cells(process, root), STDCELL_LIBRARY,
        reset_pins=kwargs.pop(
            "reset_pins", ("sys_rst", "test_reset", "jtag_trst_n")),
        clock_pins=kwargs.pop(
            "clock_pins", ("sys_clk", "bist_clk", "jtag_tck")),
        control_pins=kwargs.pop("control_pins", (
            "scan_capture", "mbist_start", "jtag_tms", "jtag_tdi", "jtag_tdo",
            "jtag_tdo_oe", "serial_rx", "serial_tx",
            "serial_loader_rx", "serial_loader_tx")),
        **kwargs)


def netlist_bindings(netlist, module="vexriscv",
                     scan_enable_wire=SCAN_ENABLE_PAD,
                     pad_signal="scan_enable"):
    """Check that the net Difetto will bind to really exists.

    Returns ``{"problems": [...], "nets": {...}}``.  The default binding is the
    ``scan_enable`` pad itself: the functional chain must not depend on scanned
    controller state.  When a different (owner-qualified) net is requested, the
    check additionally requires it to be a separate net from the pad.
    """

    text = Path(netlist).read_text(encoding="utf-8", errors="replace")
    body = _module_body(text, module)
    problems = []
    if body is None:
        return {"problems": [f"module {module!r} is not in {netlist}"], "nets": {}}

    declared = set(re.findall(r"^\s*(?:wire|reg)\s+(?:\[[^\]]*\]\s*)?"
                              r"([A-Za-z_]\w*)\s*;", body, re.M))
    ports = set(re.findall(r"^\s*(?:input|output|inout)\s+(?:wire\s+)?"
                           r"(?:\[[^\]]*\]\s*)?([A-Za-z_]\w*)", body, re.M))
    if scan_enable_wire not in declared and scan_enable_wire not in ports:
        problems.append(
            f"{scan_enable_wire!r} is not a net in {module}; synthesis renamed "
            f"or removed it, so DFT_SCAN_ENABLE_PATTERN would not resolve")
    if pad_signal not in ports:
        problems.append(f"{pad_signal!r} is not a port of {module}")

    # A separate owner-qualified net must not be a direct alias of the pad.
    if scan_enable_wire != pad_signal:
        direct = re.search(
            rf"assign\s+{re.escape(scan_enable_wire)}\s*=\s*"
            rf"(?:\{{[^}}]*\}}\s*)?{re.escape(pad_signal)}\s*;", body)
        if direct:
            problems.append(
                f"{scan_enable_wire!r} is a direct alias of the pad signal "
                f"{pad_signal!r}; the ownership gate is not in the path")
    return {
        "problems": problems,
        "nets": {
            "scan_enable_wire": scan_enable_wire,
            "declared": scan_enable_wire in declared,
            "port": scan_enable_wire in ports,
            "pad_signal": pad_signal,
        },
    }


def _module_body(text, module):
    match = re.search(rf"^\s*module\s+{re.escape(module)}\b(.*?)^\s*endmodule\b",
                      text, re.M | re.S)
    return match.group(1) if match else None


def prepare(out_dir, profile="vexriscv", root=None, contract_obj=None):
    """Write the DFT-off and DFT-on configurations of one profile."""

    try:
        relative = PROFILES[profile]
    except KeyError:
        raise ValueError(f"unknown profile {profile}; known: "
                         f"{', '.join(sorted(PROFILES))}") from None
    base = yaml.safe_load((ROOT / relative).read_text(encoding="utf-8"))
    c = contract(root=root) if contract_obj is None else contract_obj
    paths = variants.write_variants(base, Path(out_dir), c)
    return {
        "profile": profile,
        "base": paths["base"],
        "dft": paths["dft"],
        "mapping": Path(out_dir) / variants.MAPPING_NAME,
        "contract": c,
    }


def yosys_pass_available(pass_name="sdff_cut", timeout=30):
    """Does the yosys on PATH know the pass?

    Two ways to know it: the yosys build carries the plugin itself, or the shell
    exported ``DIFETTO_PLUGIN`` and the pass appears after ``-m``.  The plugin
    cannot be loaded by name -- ``plugin -i difetto`` looks under the datadir
    compiled into the yosys binary (its own store path, not the merged prefix) --
    so the explicit ``-m`` is what a working shell actually uses.
    """

    yosys = shutil.which("yosys")
    if yosys is None:
        return False
    plugin = os.environ.get("DIFETTO_PLUGIN")
    argv = [yosys] + (["-m", plugin] if plugin and Path(plugin).is_file() else [])
    argv += ["-p", f"help {pass_name}"]
    try:
        result = subprocess.run(argv, text=True, capture_output=True,
                                timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return pass_name in (result.stdout + result.stderr)


def capabilities(root=None):
    """What this machine can actually do, as data rather than prose."""

    root = ROOT if root is None else Path(root)
    checks = {
        "nix (flakes)": shutil.which("nix"),
        "dft flake": (root / "flake.nix").is_file(),
        "nix-shell": shutil.which("nix-shell"),
        "openroad": shutil.which("openroad"),
        "yosys": shutil.which("yosys"),
        # the ATPG half of the chain: `quaigh` generates the patterns,
        # `nl2bench` writes the BENCH file it reads
        "quaigh": shutil.which("quaigh"),
        "nl2bench": shutil.which("nl2bench"),
        "librelane flake": (root / "deps/librelane/flake.nix").is_file(),
        "difetto flake": (root / "deps/difetto/flake.nix").is_file(),
        "difetto yosys plugin sources": (root / "deps/difetto/yosys-plugin/src").is_dir(),
        "cut.py honours DFT_MACRO_CUT_LIST": dft.cut_script_supports_macro(root / "deps/difetto"),
        "system yosys has sdff_cut": yosys_pass_available("sdff_cut"),
        "system yosys has scan_replace": yosys_pass_available("scan_replace"),
    }
    return {
        "checks": {key: bool(value) if value is not None else None
                   for key, value in checks.items()},
        "missing": sorted(key for key, value in checks.items() if not value),
    }


def evidence(out_dir, profile="vexriscv", caps=None, root=None, netlist=None):
    """A record of what was produced and what is still unproven."""

    prepared = prepare(out_dir, profile, root=root)
    caps = capabilities(root) if caps is None else caps
    recorded = [{"path": str(prepared[key]), "exists": prepared[key].is_file(),
                 "bytes": prepared[key].stat().st_size if prepared[key].is_file() else 0}
                for key in ("base", "dft", "mapping")]
    rules = {rule.id: {"status": rule.status, "detail": rule.detail}
             for rule in prepared["contract"].rules.values()}
    proven = sorted(key for key, value in rules.items() if value["status"] == "pass")
    # What the artefacts in `out_dir` say.  Parsed, not inferred: an artefact
    # that is missing yields `None`, which is how "this was never run" stays
    # distinguishable from "this ran and found nothing".
    measured = scan_chain.measure(out_dir)
    cut_netlist = Path(out_dir) / scan_chain.ARTIFACTS["cutaway"]
    # The scan-enable binding is only worth anything if the net survives into
    # the netlist Difetto reads, so it is checked against a netlist when one is
    # available and left `None` (not "fine") when it is not.
    bindings = (netlist_bindings(netlist) if netlist is not None else None)
    return {
        "profile": profile,
        "status": "blocked" if caps["missing"] else "ready",
        "missing": list(caps["missing"]),
        "capabilities": caps["checks"],
        "artifacts": recorded,
        "blockers": list(prepared["contract"].blockers),
        "rules": rules,
        "rules_proven": proven,
        "scan_enable_bindings": bindings,
        "measurements": {
            # the keys a real DFT run has to fill in
            "atpg_fault_coverage": measured["atpg_fault_coverage"],
            "scan_chains": measured["scan_chains"],
            "scan_flops": measured["scan_flops"],
            "sdff_cut_netlist": str(cut_netlist) if cut_netlist.is_file() else None,
            "mbist_run": None,
            # and what the chain can already say about itself: membership
            # against the netlist (`complete`), the wiring the stitcher checked,
            # and the ports the chain enters and leaves through
            "scan_ports": measured["scan_ports"],
            "scan_chain_flops": measured["scan_chain_flops"],
            "scan_chain_complete": measured["scan_chain_complete"],
            "scan_chain_connected": measured["scan_chain_connected"],
            "mapped_flops": measured["mapped_flops"],
            "mapped_flops_unmapped": measured["mapped_flops_unmapped"],
            "cutaway_inputs": measured["cutaway_inputs"],
            "cutaway_outputs": measured["cutaway_outputs"],
            "cutaway_sequential_cells": measured["cutaway_sequential_cells"],
            "test_vectors": measured["test_vectors"],
            # the replay: how many ATPG vectors were shifted through the chain,
            # how many comparisons that took, and how many disagreed
            "patterns_replayed": measured["patterns_replayed"],
            "patterns_checked": measured["patterns_checked"],
            "pattern_mismatches": measured["pattern_mismatches"],
        },
        "next": shell_command(
            f"librelane {prepared['dft']} --pdk {DEFAULT_PROCESS} "
            f"--scl {STDCELL_LIBRARY}"),
    }


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", default="vexriscv", choices=sorted(PROFILES))
    parser.add_argument("--out", default="build/ihp130/vexriscv/dft")
    parser.add_argument("--json", action="store_true",
                        help="print the evidence record instead of a summary")
    parser.add_argument("--netlist", default=None,
                        help="netlist to check the scan-enable binding against")
    args = parser.parse_args(argv)

    record = evidence(args.out, args.profile, netlist=args.netlist)
    if args.json:
        print(json.dumps(record, indent=2))
    else:
        print(f"profile: {record['profile']}")
        print(f"status: {record['status']}")
        for artifact in record["artifacts"]:
            state = "written" if artifact["exists"] else "MISSING"
            print(f"  {state}: {artifact['path']} ({artifact['bytes']} bytes)")
        if record["missing"]:
            print("missing: " + ", ".join(record["missing"]))
        bindings = record["scan_enable_bindings"]
        if bindings is None:
            print("  scan-enable binding: UNCHECKED (no --netlist given)")
        elif bindings["problems"]:
            for problem in bindings["problems"]:
                print(f"  scan-enable binding: PROBLEM {problem}")
        else:
            print(f"  scan-enable binding: {bindings['nets']['scan_enable_wire']} "
                  f"is a distinct net from {bindings['nets']['pad_signal']}")
        for key, value in record["measurements"].items():
            if value is not None:
                print(f"  measured {key}: {value}")
        print(f"rules proven: {len(record['rules_proven'])}/{len(record['rules'])}")
        print(f"next: {record['next']}")
    return 0 if record["status"] == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
