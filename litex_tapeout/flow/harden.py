#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import yaml

from litex_tapeout.pdk import DEFAULT_PROCESS, pdk_root, resolve


ROOT = Path(__file__).resolve().parents[2]
TARGETS = ("core", "vexriscv", "vexriscv_chip", "chip", "tinytapeout")
IP_KINDS = ("macro", "analog")
PROFILES = TARGETS
LIBRELANE_SHELL = Path("/opt/librelane")
DFT_MANIFEST = "dft_inputs.json"
DFT_GATE = "Difetto.Chain"

#: Explicit design -> process -> flow/build/results directory name.  Both IHP
#: processes share the historical ``ihp130`` layout; sky130A has its own config
#: and slug.  A design/process pair without an entry is refused, not guessed.
FLOW_SLUGS = {
    "core": {
        "ihp-sg13cmos5l": "ihp130",
        "ihp-sg13g2": "ihp130",
        "sky130A": "sky130",
        "gf180mcuD": "gf180",
        "ics55": "ics55",
    },
    # The plain (non-DFT) VexRiscv Classic flow exists per process; on
    # ihp-sg13cmos5l the vexriscv profile means the DFT pipeline instead, so
    # no IHP entry lives here.
    "vexriscv": {
        "sky130A": "sky130",
        "gf180mcuD": "gf180",
    },
}


def _flow_slug(design, process):
    processes = FLOW_SLUGS.get(design)
    if processes is None:
        raise ValueError(f"unknown flow design {design}")
    try:
        return processes[process]
    except KeyError:
        supported = ", ".join(sorted(processes))
        raise ValueError(
            f"no {design} flow config for {process}; supported processes: {supported}"
        ) from None


def main():
    parser = argparse.ArgumentParser(description="Run a LiteX tapeout integration target.")
    parser.add_argument("profile")
    parser.add_argument("--pdk", default=None, help="PDK variant. Default is ihp-sg13cmos5l.")
    parser.add_argument("--scl", default=None, help="Standard-cell variant inside the selected PDK.")
    parser.add_argument("--run", action="store_true", help="Invoke LibreLane. Default is plan only.")
    parser.add_argument("--to", help="Last VexRiscv step (fresh runs default to Difetto.Chain).")
    parser.add_argument("--from", dest="from_step", help="First step on explicit VexRiscv resume.")
    parser.add_argument("--resume-run", type=Path, help="Previously generated build/ihp130/dft_pnr_<id> directory.")
    parser.add_argument("--with-initial-state", type=Path, help="Explicit state_out.json inside that run's runs/ directory.")
    parser.add_argument("--core-result", type=Path, help="Scan-inserted vexriscv.nl.v file or unambiguous result directory for the chip.")
    args = parser.parse_args()
    if any((args.to, args.from_step, args.resume_run, args.with_initial_state)):
        if args.profile != "vexriscv":
            parser.error("stop/resume options are only supported for vexriscv")
    if args.core_result and args.profile != "vexriscv_chip":
        parser.error("--core-result is only supported for vexriscv_chip")
    try:
        _validate_resume_options(args.resume_run, args.with_initial_state, args.from_step)
    except ValueError as error:
        parser.error(str(error))
    run_tag = _new_core_run_tag(args.pdk) if args.profile == "core" else None
    try:
        print(plan_for(args.profile, process=args.pdk, scl=args.scl, run_tag=run_tag))
    except ValueError as error:
        print(error)
        raise SystemExit(2) from None
    if args.profile not in ("core", "vexriscv", "vexriscv_chip"):
        raise SystemExit(2)
    if args.run:
        if args.profile == "core":
            _run_core(process=args.pdk, scl=args.scl, run_tag=run_tag)
        elif args.profile == "vexriscv_chip":
            _run_vexriscv_chip(process=args.pdk, scl=args.scl, core_result=args.core_result)
        elif args.profile == "vexriscv" and args.pdk is not None and args.pdk != DEFAULT_PROCESS:
            if args.resume_run or args.with_initial_state or args.from_step:
                parser.error("scan-inserted resume state does not exist outside "
                             "the IHP DFT pipeline; non-IHP vexriscv runs are plain Classic flow")
            _run_vexriscv_plain(args.pdk, args.scl, to=args.to)
        else:
            _run_vexriscv(process=args.pdk, scl=args.scl, to=args.to,
                         from_step=args.from_step, resume_run=args.resume_run,
                         initial_state=args.with_initial_state)

def plan_for(profile, process=None, scl=None, run_tag=None):
    if profile in IP_KINDS:
        raise ValueError(
            f"{profile} is an IP kind, not an integration target. "
            "Bind digital and analog macros inside core, chip, or tinytapeout."
        )
    process = DEFAULT_PROCESS if process is None else process
    if profile == "vexriscv" and process != DEFAULT_PROCESS:
        # The DFT pipeline is IHP-only; elsewhere vexriscv is the plain
        # Classic flow over banked hard macros (see FLOW_SLUGS).
        _flow_slug("vexriscv", process)
        chosen = resolve(process, scl=scl)
        return "\n".join([
            "profile: vexriscv",
            f"pdk: {chosen.process}",
            f"scl: {chosen.scl}",
            f"process: {chosen.label}",
            f"devices: {'SiGe HBT enabled' if chosen.hbt else 'no SiGe HBT'}",
            "target: VexRiscv minimal core with UART, timer, CSR bridge, and banked sky130 OpenRAM macros",
            "software: no BIOS or Linux image; RTL2GDS only",
            "dft: NONE — scan insertion, MBIST and ASIC JTAG test access are IHP-only today",
            "macro timing: sky130 OpenRAM macros ship a single TT liberty; ss/ff corners reuse it, so macro-pin STA is not multi-corner signoff",
            f"config: flow/{_flow_slug('vexriscv', chosen.process)}/vexriscv/config.yaml",
            "status: implemented",
        ])
    if profile in ("vexriscv", "vexriscv_chip"):
        chosen = _resolve_vexriscv(process, scl)
    else:
        if profile == "core":
            _flow_slug("core", process)
        chosen = resolve(process, scl=scl)
    hbt = "SiGe HBT enabled" if chosen.hbt else "no SiGe HBT"
    if profile == "core":
        slug = _flow_slug("core", chosen.process)
        analog = chosen.process == DEFAULT_PROCESS
        run_tag = run_tag or _new_core_run_tag(chosen.process)
        config = f"flow/{slug}/config.yaml"
        design = "standard-cell CSR peripheral"
        flow = "Classic"
        status = "implemented"
        if analog:
            config += f" + {(_core_output_dir(chosen.process) / 'analog-config.json').as_posix()}"
            design = (
                "mixed_top: LiteX CSR peripheral plus bandgap_top u_bandgap "
                "fixed at (50, 60) R0"
            )
            flow = "LitexAnalog"
            status = "integration experiment; device PEX signoff failed"
        lines = [
            "profile: core",
            f"pdk: {chosen.process}",
            f"scl: {chosen.scl}",
            f"process: {chosen.label}",
            f"devices: {hbt}",
            f"flow: {flow}",
            f"config: {config}",
            f"target: {design}",
        ]
        if analog:
            lines.extend(
                [
                    "analog domains: AVDD/AVSS separate from digital VDD/VSS; vref is a routed analog output",
                    "device PEX: FAILED (recorded pnpMPA omission; this is not tapeout signoff)",
                ]
            )
        command = _core_librelane_command(chosen, run_tag, analog)
        lines.extend(
            [
                f"command: nix-shell deps/librelane --run \"{command}\"",
                f"run tag: {run_tag}",
                f"status: {status}",
            ]
        )
        return "\n".join(lines)

    plans = {
        "vexriscv": [
            "profile: vexriscv",
            f"pdk: {chosen.process}",
            f"scl: {chosen.scl}",
            f"process: {chosen.label}",
            f"devices: {hbt}",
            "target: VexRiscv minimal core with UART, timer, CSR bridge, and two 1024x32 SRAM macros",
            "software: no BIOS or Linux image; RTL2GDS only",
            "dft: RTL/config/SDC generated in unique build/ihp130/dft_pnr_<id>/ (tracked config unchanged)",
            "gate: fresh runs stop at Difetto.Chain for a pre-CTS gate-level check; resume needs explicit run, state and first step",
            "test access: JTAG TAP, MBIST, scan capture and loader pads are bound in the netlist; the scan chain shifts on the ATE-driven sys_clk",
            "signoff: KLayout DRC and timing; LVS is not part of this phase",
            (
                "command: nix-shell /opt/librelane --run 'librelane "
                "build/ihp130/dft_pnr_<id>/config.dft.yaml "
                f"--pdk {chosen.process} --scl {chosen.scl} --to Difetto.Chain ...'"
            ),
            "status: implemented",
        ],
        "vexriscv_chip": [
            "profile: vexriscv_chip",
            f"pdk: {chosen.process}",
            f"scl: {chosen.scl}",
            f"process: {chosen.label}",
            f"devices: {hbt}",
            "target: VexRiscv core inside an SG13CMOS5L pad ring with IO cells and bondpads",
            "signal pads: 19 (clk, reset, test control, MBIST, scan, UART, loader, JTAG)",
            "pad contract: flow/ihp130/vexriscv_chip/pad_contract.yaml; wrapper, pad ring and SDC are generated",
            "core netlist: the scan-inserted output of the vexriscv DFT run; the chip flow refuses without it",
            "dft: scan insertion happens at core level (DifettoPNR), not on the pad ring",
            "software: no BIOS or Linux image; RTL2GDS only",
            "signoff: KLayout DRC and timing; LVS uses KLayout extraction + Netgen",
            (
                "command: nix-shell /opt/librelane --run 'librelane "
                "build/ihp130/dft_pnr_<id>/config.chip.yaml "
                "build/ihp130/dft_pnr_<id>/core_netlist.yaml "
                "build/ihp130/dft_pnr_<id>/pad_ring.yaml "
                f"--pdk {chosen.process} --scl {chosen.scl} ...'"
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

def _core_output_dir(process=None):
    override = os.environ.get("LITEX_TAPEOUT_IHP_DIR")
    if override:
        return Path(override)
    process = DEFAULT_PROCESS if process is None else process
    slug = _flow_slug("core", process)
    if process == DEFAULT_PROCESS:
        return Path(f"build/{slug}/core_analog")
    return Path(f"build/{slug}/min_soc")


def _new_core_run_tag(process=None):
    mode = "analog" if process in (None, DEFAULT_PROCESS) else "digital"
    return f"core-{mode}-{time.time_ns()}"


def _core_librelane_command(chosen, run_tag, analog):
    slug = _flow_slug("core", chosen.process)
    config = f"flow/{slug}/config.yaml"
    if analog:
        config += f" {_core_output_dir(chosen.process) / 'analog-config.json'}"
    return (
        f"librelane {config} "
        f"--design-dir flow/{slug} "
        "--manual-pdk "
        f"--pdk-root {chosen.root} "
        f"--pdk {chosen.process} --scl {chosen.scl} "
        f"--run-tag {run_tag} "
        f"--save-views-to results/{slug}/core/{run_tag}"
    )

def _resolve_vexriscv(process, scl):
    process = DEFAULT_PROCESS if process is None else process
    scl = "sg13cmos5l_stdcell" if scl is None else scl
    if process != DEFAULT_PROCESS or scl != "sg13cmos5l_stdcell":
        raise ValueError("VexRiscv DFT currently requires ihp-sg13cmos5l SRAM and scan cells")
    # resolve() has a legacy in-place PDK compatibility fix. Do not let these
    # runs patch an installed PDK: ask for an already prepared LibreLane PDK.
    config = pdk_root() / process / "libs.tech/librelane" / scl / "config.tcl"
    if not config.is_file() or "::env(LIB)" not in config.read_text():
        raise ValueError(f"provide a LibreLane-compatible PDK config with LIB at {config}; "
                         "the runner will not modify the installed PDK")
    return resolve(process, scl=scl)


def _new_dft_dir():
    parent = ROOT / "build/ihp130"
    parent.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="dft_pnr_", dir=parent))


def _vexriscv_env(chosen):
    env = os.environ.copy()
    env.update(PDK_ROOT=str(chosen.root), LITEX_TAPEOUT_WITH_MBIST="1",
               LITEX_TAPEOUT_WITH_DFT="1", LITEX_TAPEOUT_WITH_ASIC_JTAG="1")
    return env


def _relocate_config(value, base_dir, replacements):
    """Resolve dir:: against the original config, including nested macro views."""
    if isinstance(value, dict):
        return {key: _relocate_config(item, base_dir, replacements)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_relocate_config(item, base_dir, replacements) for item in value]
    if isinstance(value, str) and value.startswith("dir::"):
        path = (base_dir / value[5:]).resolve()
        return str(replacements.get(path, path))
    return value


def _vexriscv_base(out):
    source = ROOT / "flow/ihp130/vexriscv/config.yaml"
    old = ROOT / "build/ihp130/vexriscv"
    replacements = {(old / name).resolve(): out / name for name in
                    ("vexriscv.v", "VexRiscv_Min.v", "sram_bb.v", "vexriscv.sdc")}
    config = _relocate_config(yaml.safe_load(source.read_text()), source.parent,
                              replacements)
    # A transition sweep is only a controlled experiment if the number the
    # resizer works to and the number in the SDC come from the same flag:
    # ``examples/gen_vexriscv_soc.py`` puts it in the SDC, this puts it in the
    # flow configuration (and through it in the chip-level STA script).  Unset
    # means the checked-in value, which ``tests/test_vexriscv_soc.py`` pins.
    sweep = os.environ.get("LITEX_TAPEOUT_MAX_TRANSITION_NS")
    if sweep is not None and sweep.strip() != "":
        config["MAX_TRANSITION_CONSTRAINT"] = float(sweep)
    return config


def _validate_resume_options(resume_run, initial_state, from_step):
    if any((resume_run, initial_state, from_step)) and not all((resume_run, initial_state, from_step)):
        raise ValueError("resume requires --resume-run, --with-initial-state and --from together; "
                         "omit all three for fresh synthesis")


def _input_record(out, chosen, env):
    """Content hashes, not timestamps: an explicit state cannot excuse stale RTL."""
    # Only inputs: gate-level check reports added later must not invalidate a run.
    files = {out / name for name in ("config.yaml", "config.dft.yaml",
                                     "scan_mapping.json", "mbist_plan.json")}
    files.add(ROOT / "flow/ihp130/vexriscv/config.yaml")
    files.add(ROOT / "examples/gen_vexriscv_soc.py")
    files.add(ROOT / "sim/sram/march.py")
    files.add(Path(env["DIFETTO_PLUGIN"]))
    # Include local elaboration/flow sources as well as their generated outputs.
    # Added/deleted sources also change the record; dirty work is never reset.
    for directory in (ROOT / "litex_tapeout", ROOT / "deps/litex/litex",
                      ROOT / "deps/difetto/librelane_plugin_difetto"):
        files.update(path for path in directory.rglob("*")
                     if path.suffix in (".py", ".tcl", ".v") and path.is_file())

    def config_files(value):
        if isinstance(value, dict):
            for item in value.values():
                config_files(item)
        elif isinstance(value, list):
            for item in value:
                config_files(item)
        elif isinstance(value, str):
            if value.startswith("pdk_dir::"):
                value = str(chosen.root / chosen.process / value[9:])
            if value.startswith("/"):
                path = Path(value)
                if not path.is_file():
                    raise ValueError(f"missing DFT input {path}; provide it before running LibreLane")
                files.add(path)

    config_files(yaml.safe_load((out / "config.dft.yaml").read_text()))
    pdk_config = chosen.root / chosen.process / "libs.tech/librelane" / chosen.scl
    files.update(pdk_config.rglob("*.tcl"))
    return {
        "pdk": chosen.process, "scl": chosen.scl, "pdk_root": str(chosen.root),
        "environment": {key: env.get(key, "") for key in
                        ("DIFETTO_PLUGIN", "PYTHONPATH")},
        "sha256": {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
                   for path in sorted(files)},
    }


def _resume_dft(resume_run, initial_state, chosen, env):
    out = Path(resume_run).resolve()
    manifest = out / DFT_MANIFEST
    if not manifest.is_file():
        raise ValueError(f"no {manifest}; resume only a generated DFT run, or start fresh")
    if json.loads(manifest.read_text()) != _input_record(out, chosen, env):
        raise ValueError("DFT inputs changed since this run; refuse stale synthesis. "
                         "Start a new run without resume options.")
    state = Path(initial_state).resolve()
    if not state.is_relative_to(out / "runs") or state.name != "state_out.json" or not state.is_file():
        raise ValueError(f"initial state must be an existing state_out.json inside {out / 'runs'}")
    data = json.loads(state.read_text())
    if not isinstance(data, dict) or not any(data.get(key) for key in ("nl", "odb")):
        raise ValueError(f"{state} has no netlist/database state; choose a completed step")
    for key in ("nl", "odb"):
        if data.get(key):
            view = Path(data[key]).resolve()
            if not view.is_file() or not view.is_relative_to(out / "runs"):
                raise ValueError(f"{state}: {key} must name an existing view from the same run")
    return out, state


def _vexriscv_command(chosen, out, tag, config, results):
    for destination in (out / "runs" / tag, results / tag):
        if destination.exists():
            raise ValueError(f"run destination already exists: {destination}; start a new run, do not overwrite")
    return ["librelane", str(config), "--manual-pdk", "--pdk-root", str(chosen.root),
            "--pdk", chosen.process, "--scl", chosen.scl, "--design-dir", str(out),
            "--run-tag", tag, "--save-views-to", str(results / tag)]


def _run_vexriscv(process=None, scl=None, *, to=None, from_step=None,
                  resume_run=None, initial_state=None):
    try:
        from litex_tapeout.flow import dft_run, variants

        _validate_resume_options(resume_run, initial_state, from_step)
        chosen = _resolve_vexriscv(process, scl)
        env = _vexriscv_env(chosen)
        _check_dft_dependencies(env)
        if resume_run:
            out, initial_state = _resume_dft(resume_run, initial_state, chosen, env)
            tag = f"{out.name}-resume-{time.time_ns()}"
        else:
            out = _new_dft_dir()
            tag = out.name
            env["LITEX_TAPEOUT_VEXRISCV_DIR"] = str(out)
            subprocess.check_call([sys.executable, str(ROOT / "examples/gen_vexriscv_soc.py")],
                                  cwd=ROOT, env=env)
            variants.write_variants(_vexriscv_base(out), out,
                                    dft_run.contract(process=chosen.process, root=chosen.root))
            (out / DFT_MANIFEST).write_text(json.dumps(_input_record(out, chosen, env), indent=2) + "\n")
            to = to or DFT_GATE
        command = _vexriscv_command(chosen, out, tag, out / variants.DFT_NAME, _dft_results_dir())
        for step in ("Odb.CheckDesignAntennaProperties", "KLayout.XOR", "Magic.SpiceExtraction",
                     "Netgen.LVS", "Checker.LVS", "Checker.IllegalOverlap"):
            command += ["--skip", step]
        if to:
            command += ["--to", to]
        if initial_state:
            command += ["--from", from_step, "--with-initial-state", str(initial_state)]
        print(f"DFT inputs: {out}\nrun tag: {tag}\nresults: {_dft_results_dir() / tag}")
        _run_librelane(command, env)
        return out
    except (ImportError, OSError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"VexRiscv DFT run failed: {error}. Check the selected PDK, "
                         "LiteX Python dependencies and /opt/librelane DFT environment; "
                         "no dependencies were installed automatically.") from error


def _run_vexriscv_plain(process, scl, *, to=None, resume_options=()):
    """Classic (non-DFT) VexRiscv flow for processes without scan insertion.

    The DFT pipeline is IHP-only: scan flop mapping, the macro BIST collar
    and the Difetto steps are all sg13cmos5l-shaped.  For other processes the
    same design runs through the plain Classic flow from
    ``flow/<slug>/vexriscv/config.yaml`` — no scan, no MBIST, no JTAG test
    access.  DFT-only resume machinery is refused by the caller.
    """
    try:
        chosen = resolve(process, scl=scl)
        slug = _flow_slug("vexriscv", chosen.process)
        design_dir = ROOT / "flow" / slug / "vexriscv"
        out = (ROOT / "build" / slug / "vexriscv").resolve()
        env = os.environ.copy()
        env["PDK_ROOT"] = str(chosen.root)
        env["LITEX_TAPEOUT_PDK"] = chosen.process
        env["LITEX_TAPEOUT_VEXRISCV_DIR"] = str(out)
        subprocess.check_call(
            [sys.executable, str(ROOT / "examples/gen_vexriscv_soc.py")],
            cwd=ROOT, env=env)
        tag = f"vexriscv-plain-{time.time_ns()}"
        results = ROOT / "results" / slug / "vexriscv"
        command = _vexriscv_command(
            chosen, design_dir, tag, design_dir / "config.yaml", results)
        # Magic streamout is off for this flow (the OpenRAM macro internals
        # escape as orphan top cells); the antenna-properties check consumes
        # the Magic LEF, which therefore never exists.
        command += ["--skip", "Odb.CheckDesignAntennaProperties"]
        if to:
            command += ["--to", to]
        print(f"design inputs: {out}\nrun tag: {tag}\nresults: {results / tag}")
        subprocess.check_call(
            ["nix-shell", "deps/librelane", "--run", shlex.join(command)],
            cwd=ROOT, env=env)
        return out
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"VexRiscv run failed: {error}") from error


def _run_librelane(command, env):
    if shutil.which("nix-shell") is None or not LIBRELANE_SHELL.is_dir():
        raise ValueError("nix-shell and /opt/librelane are required; provide the approved shell first")
    # Nix shell hooks may replace these variables. Restore the explicit plugin,
    # prepend the caller's Python modules, and retain Nix's own Python packages.
    exports = []
    if env.get("DIFETTO_PLUGIN"):
        exports.append(f"export DIFETTO_PLUGIN={shlex.quote(env['DIFETTO_PLUGIN'])}")
    if env.get("PYTHONPATH"):
        exports.append(f"export PYTHONPATH={shlex.quote(env['PYTHONPATH'])}:\"${{PYTHONPATH:-}}\"")
    inner = "; ".join([*exports, shlex.join(command)])
    subprocess.check_call(["nix-shell", str(LIBRELANE_SHELL), "--run", inner], cwd=ROOT, env=env)


def _check_dft_dependencies(env):
    plugin = env.get("DIFETTO_PLUGIN", "")
    if not plugin or not Path(plugin).is_absolute() or not Path(plugin).is_file():
        raise ValueError("export DIFETTO_PLUGIN as the absolute path to a built difetto.so "
                         "compatible with /opt/librelane's pyosys")
    if not env.get("PYTHONPATH"):
        raise ValueError("export PYTHONPATH to the Difetto Python plugin and its dependencies "
                         "before using nix-shell /opt/librelane")
    probe = (
        "import os, shutil; import librelane_plugin_difetto; "
        "from librelane.flows import Flow; from pyosys import libyosys as ys; "
        "assert Flow.factory.get('DifettoPNR'), 'DifettoPNR is not registered'; "
        "assert all(shutil.which(t) for t in ('librelane', 'openroad')), 'missing LibreLane/OpenROAD'; "
        "ys.Design().run_pass(ys.StringVector(['plugin', '-i', os.environ['DIFETTO_PLUGIN']]))"
    )
    try:
        _run_librelane(["python3", "-c", probe], env)
    except subprocess.CalledProcessError as error:
        raise ValueError("DFT dependency probe failed in nix-shell /opt/librelane; "
                         "check PYTHONPATH and a DIFETTO_PLUGIN built for that pyosys ABI") from error


def _run_vexriscv_chip(process=None, scl=None, *, core_result=None):
    try:
        # Validate before generating anything: never silently choose an old run.
        core = _dft_core_netlist(core_result)
        if core is None:
            raise ValueError("the chip flow needs the scan-inserted core netlist; "
                             "run vexriscv first and pass --core-result /path/to/vexriscv.nl.v")
        chosen = _resolve_vexriscv(process, scl)
        env = _vexriscv_env(chosen)
        out = _new_dft_dir()
        env["LITEX_TAPEOUT_VEXRISCV_DIR"] = str(out)
        subprocess.check_call([sys.executable, str(ROOT / "examples/gen_vexriscv_soc.py")],
                              cwd=ROOT, env=env)
        subprocess.check_call([
            sys.executable, str(ROOT / "scripts/gen_chip_wrapper.py"),
            "--wrapper", str(out / "chip_top.v"), "--pad-ring", str(out / "pad_ring.yaml"),
            "--sdc", str(out / "chip_top.sdc")], cwd=ROOT, env=env)
        source = ROOT / "flow/ihp130/vexriscv_chip/config.yaml"
        replacements = {(source.parent / name).resolve(): out / name for name in
                        ("chip_top.v", "pad_ring.yaml", "chip_top.sdc")}
        replacements[(ROOT / "build/ihp130/vexriscv/sram_bb.v").resolve()] = out / "sram_bb.v"
        config = _relocate_config(yaml.safe_load(source.read_text()), source.parent, replacements)
        config_path = out / "config.chip.yaml"
        config_path.write_text(yaml.safe_dump(config, sort_keys=False))
        fragments = _write_chip_fragments(core, out=out)
        command = _vexriscv_command(chosen, out, out.name, config_path,
                                    ROOT / "results/ihp130/vexriscv_chip")
        command[2:2] = [str(path) for path in fragments]
        for step in ("KLayout.XOR", "KLayout.Filler", "KLayout.Density", "Checker.KLayoutDensity",
                     "Magic.SpiceExtraction", "Netgen.LVS", "Checker.LVS"):
            command += ["--skip", step]
        _run_librelane(command, env)
        return out
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"VexRiscv chip run failed: {error}") from error


def _dft_results_dir():
    return ROOT / "results/ihp130/vexriscv_dft"


def _dft_core_netlist(core_result=None):
    """Select a result explicitly, or keep the legacy lookup only if unambiguous.

    File/interface validation is not a substitute for the pre-CTS scan check.
    """
    results = Path(core_result).resolve() if core_result is not None else _dft_results_dir()
    if not results.exists():
        if core_result is None:
            return None
        raise ValueError(f"--core-result does not exist: {results}")
    if results.is_file():
        candidates = {results}
    else:
        candidates = {path.resolve() for pattern in
                      ("**/final/**/vexriscv*.nl.v", "**/vexriscv.nl.v")
                      for path in results.glob(pattern) if path.is_file()}
    if len(candidates) != 1:
        if not candidates and core_result is None:
            return None
        raise ValueError(f"found {len(candidates)} core netlists under {results}; "
                         "pass --core-result with one explicit vexriscv.nl.v file")
    core = candidates.pop()
    if not core.name.endswith(".nl.v"):
        raise ValueError(f"--core-result must be a scan-inserted .nl.v result, not RTL: {core}")
    text = re.sub(r"/\*.*?\*/|//[^\n]*", "", core.read_text(), flags=re.S)
    module = re.search(r"\bmodule\s+vexriscv\b(.*?)\bendmodule\b", text, re.S)
    if module is None:
        raise ValueError(f"{core} does not contain module vexriscv")
    for direction, port in (("input", "scan_in"), ("output", "scan_out")):
        declaration = re.search(
            rf"\b{direction}\s+(?:(?:wire|reg|logic)\s+)?(\[[^]]+\]\s*)?{port}\b",
            module[1])
        if declaration is None or (declaration[1] and re.sub(r"\s", "", declaration[1]) != "[0:0]"):
            raise ValueError(f"{core} must expose one scalar scan_in/scan_out pair")
    return core


def _write_chip_fragments(core_netlist, *, out=None):
    """Configuration fragments the chip run is given after ``config.yaml``.

    LibreLane merges configurations in order, so these override ``config.yaml``
    without it having to name a path that only exists after another run.  The
    pad ring is one of them for the same reason: it is generated from the pad
    contract, and a hand-written copy in ``config.yaml`` would drift.
    """

    generated = out is not None
    out = Path(out) if generated else ROOT / "build/ihp130/vexriscv_chip"
    rtl = out if generated else ROOT / "build/ihp130/vexriscv"
    wrapper = out if generated else ROOT / "flow/ihp130/vexriscv_chip"
    out.mkdir(parents=True, exist_ok=True)
    core_fragment = out / "core_netlist.yaml"
    core_fragment.write_text(yaml.safe_dump({"VERILOG_FILES": [
        str(wrapper / "chip_top.v"), str(core_netlist),
        str(rtl / "VexRiscv_Min.v"), str(rtl / "sram_bb.v"),
    ]}, sort_keys=False), encoding="utf-8")
    return [core_fragment, wrapper / "pad_ring.yaml"]


def _run_core(process=None, scl=None, run_tag=None):
    process = DEFAULT_PROCESS if process is None else process
    _flow_slug("core", process)
    chosen = resolve(process, scl=scl)
    env = os.environ.copy()
    env["PDK_ROOT"] = str(chosen.root)
    env["LITEX_TAPEOUT_PDK"] = chosen.process
    analog = chosen.process == DEFAULT_PROCESS
    pythonpath = []
    if analog:
        pythonpath.append(str(ROOT))
    if chosen.process == "ics55":
        # The ICS55.KLayoutLVS step is a LibreLane plugin shipped inside the
        # PDK checkout (libs.tech/librelane/librelane_plugin_ics55); the PDK's
        # own counter example documents that this directory must be on
        # PYTHONPATH.  $PDK_ROOT/ics55 resolves through the symlink farm.
        pythonpath.append(str(chosen.root / "ics55" / "libs.tech" / "librelane"))
    if pythonpath:
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (*pythonpath, env.get("PYTHONPATH"))))
    env["LITEX_TAPEOUT_IHP_DIR"] = str(_core_output_dir(chosen.process))
    run_tag = run_tag or _new_core_run_tag(chosen.process)
    generator = [sys.executable, "examples/gen_ihp_csr.py"]
    if analog:
        generator.append("--analog")
    subprocess.check_call(generator, cwd=ROOT, env=env)
    command = _core_librelane_command(chosen, run_tag, analog)
    subprocess.check_call(["nix-shell", "deps/librelane", "--run", command], cwd=ROOT, env=env)

if __name__ == "__main__":
    main()
