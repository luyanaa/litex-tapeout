#!/usr/bin/env python3
"""Check the pad ring against the real IO LEF before a PnR run is attempted.

LibreLane's ``pad_cfg.tcl`` places pads with pure arithmetic on the LEF sizes,
``DIE_AREA`` and the ``PAD_*`` lists, and it calls ``exit 1`` when a side does
not fit or when the remaining corner spacing is not a multiple of the pad site
width.  That failure otherwise only appears deep inside an OpenROAD run.  This
script reproduces the same arithmetic from the real LEF, so a bad pad
assignment or a bad ``DIE_AREA`` is caught in seconds and can be a test.

It also checks two things the placer cannot: that every ``PAD_*`` instance
really exists in the wrapper, and that every IO cell has its four supply pins
bound (an unbound supply pin leaves the ring with no rail to abut).
"""

from __future__ import annotations

import argparse
import math
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "flow/ihp130/vexriscv_chip/pad_contract.yaml"
CONFIG = ROOT / "flow/ihp130/vexriscv_chip/config.yaml"
PAD_RING = ROOT / "flow/ihp130/vexriscv_chip/pad_ring.yaml"
WRAPPER = ROOT / "flow/ihp130/vexriscv_chip/chip_top.v"

SIDES = {"PAD_SOUTH": "south", "PAD_EAST": "east",
         "PAD_NORTH": "north", "PAD_WEST": "west"}
HORIZONTAL = {"PAD_SOUTH", "PAD_NORTH"}
SUPPLY_PINS = ("vdd", "vss", "iovdd", "iovss")


def lef_sizes(text):
    """``(sites, macros)`` name -> (width, height) in microns."""

    sites, macros = {}, {}
    for match in re.finditer(r"^SITE\s+(\S+)(.*?)^END\s+\1", text, re.M | re.S):
        size = re.search(r"SIZE\s+([\d.]+)\s+BY\s+([\d.]+)", match.group(2))
        if size:
            sites[match.group(1)] = (float(size.group(1)), float(size.group(2)))
    for match in re.finditer(r"^MACRO\s+(\S+)(.*?)^END\s+\1", text, re.M | re.S):
        size = re.search(r"SIZE\s+([\d.]+)\s+BY\s+([\d.]+)", match.group(2))
        if size:
            macros[match.group(1)] = (float(size.group(1)), float(size.group(2)))
    return sites, macros


def tcl_var(text, name):
    match = re.search(rf'set ::env\({name}\)\s+"?([^"\n]+)"?', text)
    return match.group(1).strip() if match else None


def _round3(value):
    return round(value * 1000) / 1000


def wrapper_cells(text):
    """Instance name -> master, tolerating a ``(* keep *)`` attribute."""

    cells = {}
    for match in re.finditer(
            r"^\s*(?:\(\*[^)]*\*\)\s*)?(\w+)\s+(\w+)\s*\(", text, re.M):
        cells[match.group(2)] = match.group(1)
    return cells


def check(io_lef, io_tcl, contract_path=CONTRACT, config_path=CONFIG,
          pad_ring_path=PAD_RING, wrapper_path=WRAPPER):
    """Return ``(report_lines, failures)``."""

    sites, macros = lef_sizes(Path(io_lef).read_text(encoding="utf-8"))
    pdk = Path(io_tcl).read_text(encoding="utf-8")
    site_name = tcl_var(pdk, "PAD_SITE_NAME")
    corner_site = tcl_var(pdk, "PAD_CORNER_SITE_NAME")
    edge_spacing = float(tcl_var(pdk, "PAD_EDGE_SPACING"))
    site_width = sites[site_name][0]
    corner_width, corner_height = sites[corner_site]

    contract = yaml.safe_load(Path(contract_path).read_text(encoding="utf-8"))
    config = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
    ring = yaml.safe_load(Path(pad_ring_path).read_text(encoding="utf-8"))
    wrapper = Path(wrapper_path).read_text(encoding="utf-8")
    cells = wrapper_cells(wrapper)

    x0, y0, x1, y1 = config["DIE_AREA"]
    die_width, die_height = x1 - x0, y1 - y0

    failures = []
    report = []
    for key, side in SIDES.items():
        names = ring.get(key) or []
        total = 0.0
        for name in names:
            if name not in cells:
                failures.append(f"{key}: {name} is not instantiated in "
                                f"{Path(wrapper_path).name}")
                continue
            master = cells[name]
            if master not in macros:
                failures.append(f"{key}: {name} uses unknown master {master}")
                continue
            total += macros[master][0]

        if key in HORIZONTAL:
            available = die_width - edge_spacing * 2 - corner_width * 2
        else:
            available = die_height - edge_spacing * 2 - corner_height * 2

        if total > available:
            failures.append(f"{key}: pads need {total} um but the side offers "
                            f"{available} um")
            report.append(f"{key:10s} pads={len(names):2d} used={total:7.1f} "
                          f"avail={available:7.1f} DOES NOT FIT")
            continue

        fill = available - total
        count = len(names)
        between = _round3(math.floor(fill / (count + 1) / site_width) * site_width)
        corner = _round3((fill - between * (count - 1)) / 2)
        quantised = _round3(math.floor(corner / site_width) * site_width)
        ok = corner == quantised
        if not ok:
            failures.append(
                f"{key}: corner spacing {corner} um is not a multiple of the "
                f"{site_width} um pad site width; pad_cfg.tcl would exit 1")
        report.append(
            f"{key:10s} pads={count:2d} used={total:7.1f} avail={available:7.1f} "
            f"fill={fill:7.1f} between={between:6.1f} corner={corner:8.3f} "
            f"{'ok' if ok else 'FAIL'}")

    # Drift: the generated placement must equal the contract's side assignment.
    expected = {}
    for entry in list(contract["pads"]) + list(contract.get("supply_pads", [])):
        expected.setdefault(entry["side"], []).append(entry["name"])
    for key, side in SIDES.items():
        if sorted(ring.get(key) or []) != sorted(expected.get(side, [])):
            failures.append(
                f"{key}: placement {ring.get(key)} does not match the contract "
                f"side '{side}' {expected.get(side, [])}")

    # Supply binding: every IO cell declares vdd/vss/iovdd/iovss.
    for entry in list(contract["pads"]) + list(contract.get("supply_pads", [])):
        block = re.search(
            rf"{re.escape(entry['cell'])}\s+{re.escape(entry['name'])}\s*\((.*?)\);",
            wrapper, re.S)
        if block is None:
            failures.append(f"{entry['name']}: instance not found in the wrapper")
            continue
        bound = set(re.findall(r"\.(\w+)\s*\(", block.group(1)))
        for pin in SUPPLY_PINS:
            if pin not in bound:
                failures.append(f"{entry['name']}: supply pin {pin} is unbound")

    return report, failures


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pdk-root", type=Path, default=None,
                        help="ihp-sg13cmos5l directory; resolved from the repo "
                             "when omitted")
    args = parser.parse_args()

    pdk = args.pdk_root
    if pdk is None:
        try:
            from litex_tapeout.pdk import DEFAULT_PROCESS, resolve
            pdk = resolve(DEFAULT_PROCESS).pdk_dir
        except Exception as error:  # pragma: no cover - environment dependent
            print(f"cannot resolve the PDK: {error}")
            return 2
    io_lef = pdk / "libs.ref/sg13cmos5l_io/lef/sg13cmos5l_io.lef"
    io_tcl = pdk / "libs.tech/librelane/sg13cmos5l_io/config.tcl"
    if not io_lef.is_file() or not io_tcl.is_file():
        print(f"IO pad library not found under {pdk}")
        return 2

    report, failures = check(io_lef, io_tcl)
    for line in report:
        print(line)
    if failures:
        print(f"\n{len(failures)} blocking problem(s):")
        for item in failures:
            print(f"  - {item}")
        return 1
    print("\npad ring geometry and supply binding are consistent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
