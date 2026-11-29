#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import re


_RECT = re.compile(r"RECT\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s*;")
_MACRO = re.compile(r"^\s*MACRO\s+(\S+)", re.MULTILINE)
_FOREIGN = re.compile(
    r"^\s*FOREIGN\s+(\S+)(?:\s+([-\d.]+)\s+([-\d.]+))?\s*;",
    re.MULTILINE,
)
_SIZE = re.compile(r"^\s*SIZE\s+([-\d.]+)\s+BY\s+([-\d.]+)\s*;", re.MULTILINE)
_ORIGIN = re.compile(r"^\s*ORIGIN\s+([-\d.]+)\s+([-\d.]+)\s*;", re.MULTILINE)


def emit_lef(macro, geometry):
    cell = macro.cell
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
        f"  FOREIGN {cell} 0 0 ;",
        f"  SIZE {geometry['width']:.3f} BY {geometry['height']:.3f} ;",
    ]
    for pin in macro.pins:
        name = _view_name(pin, "lef")
        direction = str(pin.direction).upper()
        lines.extend([
            f"  PIN {name}",
            f"    DIRECTION {direction} ;",
            f"    USE {pin_use(pin)} ;",
            "    PORT",
        ])
        layer_rects = geometry["pins"].get(pin.name, {})
        for layer, rects in layer_rects.items():
            lines.append(f"      LAYER {layer} ;")
            for x0, y0, x1, y1 in rects:
                lines.append(f"        RECT {x0:.3f} {y0:.3f} {x1:.3f} {y1:.3f} ;")
        lines.extend(["    END", f"  END {name}"])
    obs = geometry.get("obs", {})
    if any(rects for rects in obs.values()):
        lines.append("  OBS")
        for layer, rects in obs.items():
            if not rects:
                continue
            lines.append(f"    LAYER {layer} ;")
            for x0, y0, x1, y1 in rects:
                lines.append(f"      RECT {x0:.3f} {y0:.3f} {x1:.3f} {y1:.3f} ;")
        lines.append("  END")
    lines.extend([f"END {cell}", "END LIBRARY", ""])
    return "\n".join(lines)


def pin_use(pin):
    electrical_type = str(pin.electrical_type).lower()
    role = str(pin.role).lower()
    if electrical_type == "ground":
        return "GROUND"
    if electrical_type == "supply":
        return "POWER"
    if role == "clock":
        return "CLOCK"
    if electrical_type == "analog":
        return "ANALOG"
    return "SIGNAL"


def lef_macro_name(text):
    match = _MACRO.search(text)
    return None if match is None else match.group(1)


def lef_foreign(text):
    match = _FOREIGN.search(text)
    if match is None:
        return None
    if match.group(2) is None:
        return match.group(1), None
    return match.group(1), (
        float(match.group(2)),
        float(match.group(3)),
    )


def lef_size(text):
    match = _SIZE.search(text)
    if match is None:
        return None
    return float(match.group(1)), float(match.group(2))


def lef_origin(text):
    match = _ORIGIN.search(text)
    if match is None:
        return None
    return float(match.group(1)), float(match.group(2))


def lef_pin_rects(text):
    pins = {}
    current = None
    layer = None
    for line in text.splitlines():
        match = re.match(r"\s*PIN\s+(\S+)", line)
        if match:
            current = match.group(1)
            pins.setdefault(current, {})
            layer = None
            continue
        if current and line.strip() == f"END {current}":
            current = None
            layer = None
            continue
        if not current:
            continue
        match = re.match(r"\s*LAYER\s+(\S+)\s*;", line)
        if match:
            layer = match.group(1)
            pins[current].setdefault(layer, [])
            continue
        if re.search(r"\b(?:POLYGON|PATH|VIA|ITERATE|MASK)\b", line):
            raise ValueError(f"{current}: unsupported LEF port geometry; only unmasked RECT is validated")
        rectangles = list(_RECT.finditer(line))
        if re.search(r"\bRECT\b", line) and not rectangles:
            raise ValueError(f"{current}: invalid LEF RECT geometry")
        for rect in rectangles:
            if layer is None:
                raise ValueError(f"{current}: LEF RECT has no routing layer")
            pins[current][layer].append(tuple(float(rect.group(index)) for index in range(1, 5)))
    return pins


def lef_obs_rects(text):
    layers = {}
    in_obs = False
    layer = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "OBS":
            in_obs = True
            layer = None
            continue
        if in_obs and stripped == "END":
            break
        if not in_obs:
            continue
        match = re.match(r"LAYER\s+(\S+)\s*;", stripped)
        if match:
            layer = match.group(1)
            layers.setdefault(layer, [])
            continue
        rect = _RECT.search(line)
        if layer and rect:
            layers[layer].append(
                tuple(float(rect.group(index)) for index in range(1, 5))
            )
    return layers


def _view_name(pin, view):
    return pin.view_names.get(view, pin.name)
