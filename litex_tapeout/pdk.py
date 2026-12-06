#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import re
from dataclasses import dataclass
from pathlib import Path


# Combined IHP-Open-PDK checkout: ihp-sg13cmos5l and ihp-sg13g2 together.
COMBINED_REVISION = "89d42ee6d2fd9b50b86a1aada6fee6673c3e6008"
# Older ciel pin used by the first SG13G2-only harden. It has no CMOS5L tree.
G2_ONLY_REVISION = "c4b8b4e5e7a05f375cca3815d51b3a37721fbf5c"
DEFAULT_PROCESS = "ihp-sg13cmos5l"
HBT_DEVICES = ("npn13g2", "hbt")

PROCESSES = {
    "ihp-sg13cmos5l": {
        "scl": "sg13cmos5l_stdcell",
        "scls": ("sg13cmos5l_stdcell",),
        "hbt": False,
        "label": "IHP SG13CMOS5L (CMOS only, no SiGe HBT)",
        # (cell, input pin, output pin) of the inverter used to build a
        # falling-edge clock domain.  Both SG13 variants have no negedge
        # flip-flop, so a clock inverter cell is the only way to get one.
        "clock_inverter": ("sg13cmos5l_inv_1", "A", "Y"),
    },
    "ihp-sg13g2": {
        "scl": "sg13g2_stdcell",
        "scls": ("sg13g2_stdcell", "ez130_8t_v1p1"),
        "hbt": True,
        "label": "IHP SG13G2 (SiGe HBT)",
        "clock_inverter": ("sg13g2_inv_1", "A", "Y"),
    },
}


def clock_inverter_cell(process=DEFAULT_PROCESS):
    """Return ``(cell, input_pin, output_pin)`` for a hard clock inverter.

    This is pure table lookup on purpose: the ASIC Verilog generator needs the
    cell name before any PDK tree exists on disk, and a missing PDK must not
    turn into a silent fall back to behavioural RTL.
    """
    try:
        spec = PROCESSES[process]
    except KeyError:
        known = ", ".join(sorted(PROCESSES))
        raise ValueError(f"unknown PDK {process}; known processes: {known}") from None
    try:
        return spec["clock_inverter"]
    except KeyError:
        raise ValueError(f"{process} declares no clock inverter cell") from None


@dataclass(frozen=True)
class ResolvedPdk:
    process: str
    scl: str
    root: Path
    pdk_dir: Path
    hbt: bool
    label: str
    configured_voltages: tuple


def pdk_root(revision=COMBINED_REVISION):
    return Path.home() / ".ciel/ciel/ihp-sg13/versions" / revision


def resolve(process=DEFAULT_PROCESS, scl=None, root=None, devices=(), voltage=None):
    """Select one installed PDK variant. The default is CMOS5L without an HBT."""
    try:
        spec = PROCESSES[process]
    except KeyError:
        known = ", ".join(sorted(PROCESSES))
        raise ValueError(f"unknown PDK {process}; known processes: {known}") from None
    root = Path(root) if root is not None else pdk_root()
    pdk_dir = root / process
    if not pdk_dir.is_dir():
        raise ValueError(f"{process} is not installed under {root}")
    scl = spec["scl"] if scl is None else scl
    if scl not in spec["scls"]:
        raise ValueError(f"{scl} is not a standard-cell variant of {process}")
    scl_dir = pdk_dir / "libs.tech" / "librelane" / scl
    config = scl_dir / "config.tcl"
    if not config.is_file():
        raise ValueError(f"{process} SCL {scl} has no LibreLane config at {config}")
    hbt_model = pdk_dir / "libs.tech" / "ngspice" / "models" / "cornerHBT.lib"
    if hbt_model.is_file() != spec["hbt"]:
        state = "present" if hbt_model.is_file() else "absent"
        raise ValueError(f"{process} HBT model is {state}, which does not match {spec['label']}")
    requested = [device for device in devices if device.lower() in HBT_DEVICES or "hbt" in device.lower()]
    if requested and not spec["hbt"]:
        raise ValueError(f"{process} has no SiGe HBT; refused {', '.join(requested)}")
    _ensure_timing_libs(config)
    text = config.read_text(encoding="utf-8")
    voltages = tuple(sorted({item for item in ("1p20V", "1p50V", "1p80V") if item in text}))
    if voltage is not None and voltage not in text:
        raise ValueError(f"{scl} is not configured for {voltage}; selected corners are {voltages or 'none'}")
    return ResolvedPdk(process, scl, root, pdk_dir, spec["hbt"], spec["label"], voltages)


_CELL_LIB = re.compile(r'dict set ::env\(CELL_LIBS\) "(\*_[^"]+)"\s+"(.*?)"', re.S)


def _ensure_timing_libs(config):
    """LibreLane 3 reads LIB. Upstream CMOS5L still publishes only CELL_LIBS."""
    text = config.read_text(encoding="utf-8")
    if "::env(LIB)" in text:
        return
    pairs = _CELL_LIB.findall(text)
    if not pairs:
        raise ValueError(f"{config} has no CELL_LIBS to convert into LIB")
    lines = ["set ::env(LIB) [dict create \\"]
    for corner, raw_path in pairs:
        path = " ".join(raw_path.replace("\\", " ").split())
        lines.append(f'    "{corner}" [list "{path}"] \\')
    lines[-1] = lines[-1][:-2] + "]"
    config.write_text(
        text.rstrip()
        + "\n\n# LibreLane 3 requires LIB in addition to CELL_LIBS.\n"
        + "\n".join(lines)
        + "\n",
        encoding="utf-8",
    )
