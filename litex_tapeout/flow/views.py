#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import re
import subprocess
from pathlib import Path


def prepare_views(contract, source_root, output):
    output.mkdir(parents=True, exist_ok=True)
    spice = _source(contract, source_root, "schematic_spice")
    pins = _pins(spice, contract["pins"])
    cell = contract["cell"]
    gds = _source(contract, source_root, "gds") if not contract.get("lef") else None
    bounds = _bounds(gds, cell) if gds else {"width": 0, "height": 0}
    lef = output / f"{cell}.lef"
    liberty = output / f"{cell}.lib"
    lef.write_text(_lef(cell, pins, bounds, contract.get("lef")), encoding="utf-8")
    liberty.write_text(_liberty(cell, pins, contract.get("liberty")), encoding="utf-8")
    return {"lef": lef, "liberty": liberty, "bounds": bounds, "pins": pins}


def _source(contract, source_root, key):
    path = Path(contract[key])
    if path.is_absolute() and path.is_file():
        return path
    rooted = Path(contract.get('source_root', '.'))
    for candidate in (Path.cwd() / path, rooted / path, source_root / path):
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(path)


def _pins(spice, expected):
    for line in spice.read_text(encoding="utf-8").splitlines():
        if ".subckt " in line:
            pins = line.split()[2:]
            if pins != expected:
                raise ValueError(f"SPICE pins {pins} do not match {expected}")
            return pins
        if ".ends" in line:
            break
    raise ValueError("SPICE subcircuit header is missing")


def _bounds(gds, cell):
    script = Path("/tmp/litex_tapeout_gds_bounds.py")
    script.write_text(
        "import pya\n"
        "layout = pya.Layout()\n"
        f"layout.read({str(gds)!r})\n"
        f"cell = layout.cell({cell!r})\n"
        "box = cell.bbox()\n"
        "print(box.left, box.bottom, box.right, box.top, layout.dbu)\n",
        encoding="utf-8",
    )
    result = subprocess.run(["klayout", "-b", "-r", str(script)], check=True, text=True, capture_output=True)
    left, bottom, right, top, dbu = map(float, result.stdout.split())
    return {
        "width": (right - left) * dbu,
        "height": (top - bottom) * dbu,
    }


def _lef(cell, pins, bounds, provided):
    if provided:
        return Path(provided).read_text(encoding="utf-8")
    width = bounds["width"]
    height = bounds["height"]
    lines = [
        "VERSION 5.8 ;",
        "BUSBITCHARS \"[]\" ;",
        "DIVIDERCHAR \"/\" ;",
        "UNITS",
        "  DATABASE MICRONS 1000 ;",
        "END UNITS",
        f"MACRO {cell}",
        "  CLASS BLOCK ;",
        "  ORIGIN 0 0 ;",
        f"  SIZE {width:.3f} BY {height:.3f} ;",
        "  SYMMETRY X Y ;",
    ]
    for index, pin in enumerate(pins):
        direction = "OUTPUT" if pin == "vref" else "INOUT"
        y = min(1.0 + index, height)
        lines.extend([
            f"  PIN {pin}",
            f"    DIRECTION {direction} ;",
            "    USE SIGNAL ;",
            "    PORT",
            "      LAYER Metal1 ;",
            f"        RECT 0.000 {y:.3f} 1.000 {y + 1:.3f} ;",
            "      END",
            "    END",
            "  END",
        ])
    lines.extend([f"END {cell}", "END LIBRARY", ""])
    return "\n".join(lines)


def _liberty(cell, pins, provided):
    if provided:
        return Path(provided).read_text(encoding="utf-8")
    lines = [
        "library(generated_analog) {",
        "  delay_model : table_lookup;",
        "  time_unit : \"1ns\";",
        "  voltage_unit : \"1V\";",
        f"  cell({cell}) {{",
        "    area : 1;",
    ]
    for pin in pins:
        direction = "output" if pin == "vref" else "input"
        lines.extend([f"    pin({pin}) {{", f"      direction : {direction};", "    }"])
    lines.extend(["  }", "}", ""])
    return "\n".join(lines)
