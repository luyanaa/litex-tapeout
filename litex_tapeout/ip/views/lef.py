#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import re
from pathlib import Path


_RECT = re.compile(r"RECT\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s*;")


def emit_lef(cell, gds_cell, pins, geometry, pin_class=None):
    pin_class = {} if pin_class is None else pin_class
    offset_x, offset_y = geometry["offset"]
    lines = [
        "VERSION 5.8 ;",
        'BUSBITCHARS "[]" ;',
        'DIVIDERCHAR "/" ;',
        "UNITS",
        "  DATABASE MICRONS 1000 ;",
        "END UNITS",
        f"MACRO {cell}",
        "  CLASS BLOCK ;",
        "  ORIGIN 0 0 ;",
        f"  FOREIGN {gds_cell} {offset_x:.3f} {offset_y:.3f} ;",
        f"  SIZE {geometry['width']:.3f} BY {geometry['height']:.3f} ;",
    ]
    for pin in pins:
        direction, use = pin_use(pin, pin_class)
        lines.extend([
            f"  PIN {pin}",
            f"    DIRECTION {direction} ;",
            f"    USE {use} ;",
            "    PORT",
            f"      LAYER {geometry['layer']} ;",
        ])
        for x0, y0, x1, y1 in geometry["pins"][pin]:
            lines.append(f"        RECT {x0:.3f} {y0:.3f} {x1:.3f} {y1:.3f} ;")
        lines.extend(["    END", f"  END {pin}"])
    if geometry.get("obs"):
        lines.extend(["  OBS", f"    LAYER {geometry['layer']} ;"])
        for x0, y0, x1, y1 in geometry["obs"]:
            lines.append(f"      RECT {x0:.3f} {y0:.3f} {x1:.3f} {y1:.3f} ;")
        lines.append("  END")
    lines.extend([f"END {cell}", "END LIBRARY", ""])
    return "\n".join(lines)


def pin_use(pin, pin_class):
    kind = pin_class.get(pin)
    if kind == "power":
        return "INOUT", "POWER"
    if kind == "ground":
        return "INOUT", "GROUND"
    if kind == "clock":
        return "INPUT", "CLOCK"
    if kind in {"vref", "analog_io", "differential", "phy"}:
        return ("OUTPUT" if kind == "vref" else "INOUT"), "ANALOG"
    if kind == "digital":
        return "INPUT", "SIGNAL"
    return ("OUTPUT" if pin == "vref" else "INOUT"), "SIGNAL"


def lef_pin_rects(text):
    pins = {}
    current = None
    for line in text.splitlines():
        match = re.match(r"\s*PIN\s+(\S+)", line)
        if match:
            current = match.group(1)
            pins.setdefault(current, [])
            continue
        if current and line.strip() == f"END {current}":
            current = None
            continue
        rect = _RECT.search(line)
        if current and rect:
            pins[current].append(tuple(float(rect.group(index)) for index in range(1, 5)))
    return pins


def lef_obs_rects(text):
    rects = []
    in_obs = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "OBS":
            in_obs = True
            continue
        if in_obs and stripped == "END":
            break
        if in_obs:
            rect = _RECT.search(line)
            if rect:
                rects.append(tuple(float(rect.group(index)) for index in range(1, 5)))
    return rects


def foreign_offset(text):
    match = re.search(r"FOREIGN\s+\S+\s+([-\d.]+)\s+([-\d.]+)\s*;", text)
    if not match:
        return None
    return (float(match.group(1)), float(match.group(2)))


def preserve_text(path):
    return Path(path).read_text(encoding="utf-8")
