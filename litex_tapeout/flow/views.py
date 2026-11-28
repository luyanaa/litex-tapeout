#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

from pathlib import Path

from litex_tapeout.ip.views.gds import extract_pin_conductors
from litex_tapeout.ip.views.lef import emit_lef, lef_pin_rects, preserve_text
from litex_tapeout.ip.views.liberty import emit_liberty
from litex_tapeout.verify.crossview import physical_errors


def prepare_views(contract, source_root, output):
    output.mkdir(parents=True, exist_ok=True)
    pins = list(contract["pins"])
    cell = contract["cell"]
    pin_class = contract.get("pin_class", {})
    gds = _source(contract, source_root, "gds")
    geometry = extract_pin_conductors(
        gds,
        contract.get("gds_cell", cell),
        pins,
        contract.get("pin_layer"),
    )
    lef_path = output / f"{cell}.lef"
    if contract.get("lef"):
        text = Path(contract["lef"]).read_text(encoding="utf-8")
        errors = physical_errors(text, geometry, pin_class)
        if errors:
            raise ValueError("BLOCKED: " + "; ".join(errors))
    else:
        text = emit_lef(cell, contract.get("gds_cell", cell), pins, geometry, pin_class)
    lef_path.write_text(text, encoding="utf-8")
    liberty_path = output / f"{cell}.lib"
    liberty_path.write_text(
        emit_liberty(
            cell,
            pins,
            geometry,
            contract.get("liberty"),
            pin_class,
            contract.get("timing_paths", False),
        ),
        encoding="utf-8",
    )
    return {
        "lef": lef_path,
        "liberty": liberty_path,
        "bounds": geometry,
        "pins": pins,
        "geometry": geometry,
    }


def uncovered_pins(lef_text, conductors):
    """Compatibility wrapper: a rectangle must hit the extracted conductor."""
    from litex_tapeout.ip.views.lef import lef_pin_rects as ports

    errors = []
    for pin, rects in ports(lef_text).items():
        metal = [tuple(rect) for rect in conductors.get(pin, [])]
        if not metal:
            errors.append(f"{pin}: LEF pin has no GDS conductor")
            continue
        for rect in rects:
            if not any(_overlaps(rect, other) for other in metal):
                errors.append(f"{pin}: LEF rectangle {rect} does not cover a GDS conductor")
    return errors


def _source(contract, source_root, key):
    path = Path(contract[key])
    if path.is_absolute() and path.is_file():
        return path
    rooted = Path(contract.get("source_root", "."))
    for candidate in (Path.cwd() / path, rooted / path, source_root / path):
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(path)


def _overlaps(left, right):
    return left[0] < right[2] and right[0] < left[2] and left[1] < right[3] and right[1] < left[3]


__all__ = [
    "extract_pin_conductors",
    "lef_pin_rects",
    "prepare_views",
    "preserve_text",
    "uncovered_pins",
]
