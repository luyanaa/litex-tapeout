#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import argparse
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

from litex_tapeout.pdk import DEFAULT_PROCESS, resolve


ROOT = Path(__file__).resolve().parents[2]
TARGETS = ("core", "vexriscv", "vexriscv_chip", "chip", "tinytapeout")
IP_KINDS = ("macro", "analog")
PROFILES = TARGETS


def main():
    parser = argparse.ArgumentParser(description="Run a LiteX tapeout integration target.")
    parser.add_argument("profile")
    parser.add_argument("--pdk", default=None, help="PDK variant. Default is ihp-sg13cmos5l.")
    parser.add_argument("--scl", default=None, help="Standard-cell variant inside the selected PDK.")
    parser.add_argument("--run", action="store_true", help="Invoke LibreLane. Default is plan only.")
    args = parser.parse_args()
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
            _run_vexriscv_chip(process=args.pdk, scl=args.scl)
        else:
            _run_vexriscv(process=args.pdk, scl=args.scl)

def plan_for(profile, process=None, scl=None, run_tag=None):
    if profile in IP_KINDS:
        raise ValueError(
            f"{profile} is an IP kind, not an integration target. "
            "Bind digital and analog macros inside core, chip, or tinytapeout."
        )
    chosen = resolve(DEFAULT_PROCESS if process is None else process, scl=scl)
    hbt = "SiGe HBT enabled" if chosen.hbt else "no SiGe HBT"
    if profile == "core":
        analog = chosen.process == DEFAULT_PROCESS
        run_tag = run_tag or _new_core_run_tag(chosen.process)
        config = "flow/ihp130/config.yaml"
        design = "standard-cell CSR peripheral"
        flow = "Classic"
        status = "implemented"
        if analog:
            config += f" + {(_core_output_dir() / 'analog-config.json').as_posix()}"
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
            "dft: enabled variant generated as flow/ihp130/vexriscv/config.dft.yaml",
            "test access: JTAG TAP, MBIST, scan clock/capture, and loader pads are bound in the netlist",
            "signoff: KLayout DRC and timing; LVS is not part of this phase",
            (
                "command: nix --extra-experimental-features \"nix-command flakes\" "
                "develop . -c librelane flow/ihp130/vexriscv/config.dft.yaml "
                f"--pdk {chosen.process} --scl {chosen.scl}"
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
            "signal pads: 20 (clk, reset, test control, MBIST, scan, UART, loader, JTAG)",
            "pad contract: flow/ihp130/vexriscv_chip/pad_contract.yaml; wrapper, pad ring and SDC are generated",
            "core netlist: the scan-inserted output of the vexriscv DFT run; the chip flow refuses without it",
            "dft: scan insertion happens at core level (DifettoPNR), not on the pad ring",
            "software: no BIOS or Linux image; RTL2GDS only",
            "signoff: KLayout DRC and timing; LVS uses KLayout extraction + Netgen",
            (
                "command: nix --extra-experimental-features \"nix-command flakes\" "
                "develop . -c librelane flow/ihp130/vexriscv_chip/config.yaml "
                "build/ihp130/vexriscv_chip/core_netlist.yaml "
                "flow/ihp130/vexriscv_chip/pad_ring.yaml "
                f"--pdk {chosen.process} --scl {chosen.scl}"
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

def _core_output_dir():
    return Path(os.environ.get("LITEX_TAPEOUT_IHP_DIR", "build/ihp130/core_analog"))


def _new_core_run_tag(process=None):
    mode = "analog" if process in (None, DEFAULT_PROCESS) else "digital"
    return f"core-{mode}-{time.time_ns()}"


def _core_librelane_command(chosen, run_tag, analog):
    config = "flow/ihp130/config.yaml"
    if analog:
        config += f" {_core_output_dir() / 'analog-config.json'}"
    return (
        f"librelane {config} "
        "--design-dir flow/ihp130 "
        "--manual-pdk "
        f"--pdk-root {chosen.root} "
        f"--pdk {chosen.process} --scl {chosen.scl} "
        f"--run-tag {run_tag} "
        f"--save-views-to results/ihp130/core/{run_tag}"
    )

def _run_vexriscv(process=None, scl=None):
    chosen = resolve(DEFAULT_PROCESS if process is None else process, scl=scl)
    env = os.environ.copy()
    env["PDK_ROOT"] = str(chosen.root)
    env["LITEX_TAPEOUT_WITH_MBIST"] = "1"
    env["LITEX_TAPEOUT_WITH_DFT"] = "1"
    env["LITEX_TAPEOUT_WITH_ASIC_JTAG"] = "1"
    subprocess.check_call([sys.executable, "examples/gen_vexriscv_soc.py"], cwd=ROOT, env=env)
    from litex_tapeout.flow.dft_run import prepare
    prepared = prepare(ROOT / "flow/ihp130/vexriscv", profile="vexriscv", root=chosen.root)
    if not prepared["dft"].is_file():
        raise SystemExit(f"DFT variant was not generated: {prepared['dft']}")
    command = (
        "librelane flow/ihp130/vexriscv/config.dft.yaml "
        "--manual-pdk "
        f"--pdk-root {chosen.root} "
        f"--pdk {chosen.process} --scl {chosen.scl} "
        "--design-dir flow/ihp130/vexriscv --run-tag vexriscv_dft --overwrite "
        "--skip Odb.CheckDesignAntennaProperties --skip KLayout.XOR "
        "--skip Magic.SpiceExtraction --skip Netgen.LVS "
        "--skip Checker.LVS --skip Checker.IllegalOverlap "
        "--save-views-to results/ihp130/vexriscv_dft"
    )
    _run_librelane(command, env)


def _run_librelane(command, env):
    argv = ["nix", "--extra-experimental-features", "nix-command flakes",
            "develop", ".", "-c", *shlex.split(command)]
    subprocess.check_call(argv, cwd=ROOT, env=env)


def _run_vexriscv_chip(process=None, scl=None):
    chosen = resolve(DEFAULT_PROCESS if process is None else process, scl=scl)
    env = os.environ.copy()
    env["PDK_ROOT"] = str(chosen.root)
    env["LITEX_TAPEOUT_WITH_MBIST"] = "1"
    env["LITEX_TAPEOUT_WITH_DFT"] = "1"
    env["LITEX_TAPEOUT_WITH_ASIC_JTAG"] = "1"
    subprocess.check_call([sys.executable, "examples/gen_vexriscv_soc.py"], cwd=ROOT, env=env)
    subprocess.check_call([sys.executable, "scripts/gen_chip_wrapper.py"], cwd=ROOT, env=env)
    core = _dft_core_netlist()
    if core is None:
        raise SystemExit(
            "the chip flow needs the scan-inserted core netlist from the "
            "`vexriscv` DFT run; run `harden.py vexriscv --run` first "
            f"(looked under {_dft_results_dir()})")
    fragments = _write_chip_fragments(core)
    command = (
        "librelane flow/ihp130/vexriscv_chip/config.yaml "
        + " ".join(str(path) for path in fragments)
        + " --manual-pdk "
        f"--pdk-root {chosen.root} "
        f"--pdk {chosen.process} --scl {chosen.scl} "
        "--design-dir flow/ihp130/vexriscv_chip --run-tag vexriscv_chip --overwrite "
        "--skip KLayout.XOR --skip KLayout.Filler --skip KLayout.Density "
        "--skip Checker.KLayoutDensity --skip Magic.SpiceExtraction "
        "--skip Netgen.LVS --skip Checker.LVS "
        "--save-views-to results/ihp130/vexriscv_chip"
    )
    _run_librelane(command, env)


def _dft_results_dir():
    return ROOT / "results/ihp130/vexriscv_dft"


def _dft_core_netlist():
    """The scan-inserted core netlist the ``vexriscv`` DFT run produced.

    LibreLane writes its final views under ``<run>/final``, so the netlist is
    looked up by name rather than assumed at one fixed depth.  ``None`` means
    the DFT run has not happened, and the chip flow has to refuse rather than
    quietly place and route the RTL core with no scan chains in it.
    """

    results = _dft_results_dir()
    if not results.is_dir():
        return None
    for pattern in ("**/final/nl/vexriscv.nl.v", "**/final/**/vexriscv*.nl.v",
                    "**/vexriscv.nl.v"):
        for candidate in sorted(results.glob(pattern)):
            if candidate.is_file():
                return candidate
    return None


def _write_chip_fragments(core_netlist):
    """Configuration fragments the chip run is given after ``config.yaml``.

    LibreLane merges configurations in order, so these override ``config.yaml``
    without it having to name a path that only exists after another run.  The
    pad ring is one of them for the same reason: it is generated from the pad
    contract, and a hand-written copy in ``config.yaml`` would drift.
    """

    out = ROOT / "build/ihp130/vexriscv_chip"
    out.mkdir(parents=True, exist_ok=True)
    core_fragment = out / "core_netlist.yaml"
    core_fragment.write_text(
        "# Generated by harden.py: the scan-inserted core plus its dependencies.\n"
        "VERILOG_FILES:\n"
        f"  - {ROOT / 'flow/ihp130/vexriscv_chip/chip_top.v'}\n"
        f"  - {core_netlist}\n"
        f"  - {ROOT / 'build/ihp130/vexriscv/VexRiscv_Min.v'}\n"
        f"  - {ROOT / 'build/ihp130/vexriscv/sram_bb.v'}\n",
        encoding="utf-8")
    return [core_fragment, ROOT / "flow/ihp130/vexriscv_chip/pad_ring.yaml"]


def _run_core(process=None, scl=None, run_tag=None):
    chosen = resolve(DEFAULT_PROCESS if process is None else process, scl=scl)
    env = os.environ.copy()
    env["PDK_ROOT"] = str(chosen.root)
    analog = chosen.process == DEFAULT_PROCESS
    if analog:
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(ROOT), env.get("PYTHONPATH"))))
        env["LITEX_TAPEOUT_IHP_DIR"] = str(_core_output_dir())
    run_tag = run_tag or _new_core_run_tag(chosen.process)
    generator = [sys.executable, "examples/gen_ihp_csr.py"]
    if analog:
        generator.append("--analog")
    subprocess.check_call(generator, cwd=ROOT, env=env)
    command = _core_librelane_command(chosen, run_tag, analog)
    subprocess.check_call(["nix-shell", "deps/librelane", "--run", command], cwd=ROOT, env=env)

if __name__ == "__main__":
    main()
