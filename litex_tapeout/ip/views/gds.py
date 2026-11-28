#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import json
import subprocess
import tempfile
from pathlib import Path


DEFAULT_LAYER = {"gds": 8, "purpose": 0, "text": 2, "name": "Metal1"}

_SCRIPT = """
import json
from pathlib import Path
import pya

layout = pya.Layout()
layout.read(__GDS__)
top = layout.cell(__CELL__)
if top is None:
    raise SystemExit("GDS cell was not found")
drawing = layout.find_layer(__LAYER__, __PURPOSE__)
labels = layout.find_layer(__LAYER__, __TEXT__)
if drawing is None or drawing < 0 or labels is None or labels < 0:
    raise SystemExit("pin layer is missing")
dbu = layout.dbu
box = top.bbox()
offset = (box.left * dbu, box.bottom * dbu)
wanted = set(__PINS__)
pins = {pin: [] for pin in wanted}
seen = {pin: set() for pin in wanted}
label_points = {pin: [] for pin in wanted}
metal = []
metal_seen = set()
for shape in top.shapes(drawing).each():
    polygon = shape.polygon
    bounds = polygon.bbox()
    if polygon.area() != bounds.area():
        continue
    rect = (
        round(bounds.left * dbu, 3),
        round(bounds.bottom * dbu, 3),
        round(bounds.right * dbu, 3),
        round(bounds.top * dbu, 3),
    )
    if rect not in metal_seen:
        metal_seen.add(rect)
        metal.append(rect)
for shape in top.shapes(labels).each():
    if not shape.is_text() or shape.text.string not in wanted:
        continue
    pin = shape.text.string
    point = shape.text.trans.disp
    label_points[pin].append((round(point.x * dbu, 3), round(point.y * dbu, 3)))
    probe = pya.Region(pya.Box(point.x - 1, point.y - 1, point.x + 1, point.y + 1))
    for metal_shape in top.shapes(drawing).each():
        polygon = metal_shape.polygon
        region = pya.Region(polygon)
        if region.overlapping(probe).count() == 0 and region.interacting(probe).count() == 0:
            continue
        bounds = polygon.bbox()
        if polygon.area() != bounds.area():
            continue
        rect = (
            round((bounds.left - box.left) * dbu, 3),
            round((bounds.bottom - box.bottom) * dbu, 3),
            round((bounds.right - box.left) * dbu, 3),
            round((bounds.top - box.bottom) * dbu, 3),
        )
        if rect not in seen[pin]:
            seen[pin].add(rect)
            pins[pin].append(list(rect))
Path(__OUT__).write_text(json.dumps({
    "offset": [round(offset[0], 3), round(offset[1], 3)],
    "width": round((box.right - box.left) * dbu, 3),
    "height": round((box.top - box.bottom) * dbu, 3),
    "labels": {pin: points[0] if len(points) == 1 else points for pin, points in label_points.items() if points},
    "pins": pins,
    "metal_absolute": [list(rect) for rect in metal],
}), encoding="utf-8")
"""


def extract_pin_conductors(gds, cell, pins, layer=None):
    """Label coordinates stay in GDS microns. Pin rectangles are relative to the lower-left."""
    layer = DEFAULT_LAYER if layer is None else layer
    with tempfile.TemporaryDirectory() as directory:
        script = Path(directory) / "pins.py"
        output = Path(directory) / "pins.json"
        script.write_text(
            _SCRIPT
            .replace("__GDS__", repr(str(gds)))
            .replace("__CELL__", repr(cell))
            .replace("__LAYER__", str(int(layer["gds"])))
            .replace("__PURPOSE__", str(int(layer["purpose"])))
            .replace("__TEXT__", str(int(layer["text"])))
            .replace("__PINS__", repr(list(pins)))
            .replace("__OUT__", repr(str(output))),
            encoding="utf-8",
        )
        result = subprocess.run(["klayout", "-b", "-r", str(script)], text=True, capture_output=True, check=False)
        if result.returncode != 0 or not output.is_file():
            raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "GDS pin extraction failed")
        geometry = json.loads(output.read_text(encoding="utf-8"))
    geometry["layer"] = layer["name"]
    geometry["obs"] = obstruction_rects(geometry)
    missing = [pin for pin in pins if not geometry["pins"].get(pin)]
    if missing:
        raise ValueError("BLOCKED: " + ", ".join(missing) + " has no recognizable GDS pin conductor")
    return geometry


def obstruction_rects(geometry):
    """Metal that is not a labeled pin landing. Pin access rectangles are removed, not blocked."""
    holes = []
    offset_x, offset_y = geometry["offset"]
    for rects in geometry["pins"].values():
        for x0, y0, x1, y1 in rects:
            holes.append((x0 + offset_x, y0 + offset_y, x1 + offset_x, y1 + offset_y))
    remaining = []
    for rect in geometry["metal_absolute"]:
        pieces = [tuple(rect)]
        for hole in holes:
            pieces = [piece for item in pieces for piece in _subtract(item, hole)]
        remaining.extend(piece for piece in pieces if not any(_overlaps(piece, hole) for hole in holes))
    local = []
    for x0, y0, x1, y1 in remaining:
        if x1 - x0 < 0.001 or y1 - y0 < 0.001:
            continue
        local.append((
            round(x0 - offset_x, 3),
            round(y0 - offset_y, 3),
            round(x1 - offset_x, 3),
            round(y1 - offset_y, 3),
        ))
    return local


def _subtract(rect, hole):
    if not _overlaps(rect, hole):
        return [rect]
    x0, y0, x1, y1 = rect
    hx0, hy0, hx1, hy1 = hole
    ix0, iy0 = max(x0, hx0), max(y0, hy0)
    ix1, iy1 = min(x1, hx1), min(y1, hy1)
    pieces = []
    if iy0 > y0:
        pieces.append((x0, y0, x1, iy0))
    if iy1 < y1:
        pieces.append((x0, iy1, x1, y1))
    if ix0 > x0:
        pieces.append((x0, iy0, ix0, iy1))
    if ix1 < x1:
        pieces.append((ix1, iy0, x1, iy1))
    return pieces


def _overlaps(left, right):
    return left[0] < right[2] and right[0] < left[2] and left[1] < right[3] and right[1] < left[3]
