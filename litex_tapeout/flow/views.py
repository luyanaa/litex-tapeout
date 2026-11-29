#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

from pathlib import Path

from litex_tapeout.ip.macro import resolve_view_path
from litex_tapeout.ip.views.gds import extract_pin_conductors, write_integration_gds
from litex_tapeout.ip.views.lef import emit_lef
from litex_tapeout.ip.views.liberty import emit_liberty
from litex_tapeout.ip.views.technology import physical_layers
from litex_tapeout.verify.crossview import physical_errors


def prepare_views(macro, source_root, output):
    """Prepare a canonical macro's normalized physical and timing views."""
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    source_root = Path(source_root)

    source_cell = macro.gds_cell
    source_names = [_view_pin_name(pin, "gds") for pin in macro.pins]
    if len(set(source_names)) != len(source_names):
        raise ValueError("GDS pin interface maps multiple macro pins to one label")

    gds_source = resolve_view_path(macro, "gds", source_root)
    geometry = extract_pin_conductors(
        gds_source,
        source_cell,
        source_names,
        layers=physical_layers(macro.pdk),
    )
    _canonicalize_pin_names(geometry, macro.pins, source_names)

    integration_gds = write_integration_gds(
        gds_source,
        source_cell,
        macro.cell,
        output / f"{macro.cell}.gds",
    )

    lef_path = output / f"{macro.cell}.lef"
    provided_lef = (
        resolve_view_path(macro, "lef", source_root)
        if macro.views.get("lef")
        else None
    )
    lef_text = (
        Path(provided_lef).read_text(encoding="utf-8")
        if provided_lef is not None
        else emit_lef(macro, geometry)
    )
    errors = physical_errors(
        lef_text,
        geometry,
        pins=macro.pins,
        cell=macro.cell,
        gds_cell=source_cell,
    )
    if errors:
        raise ValueError("BLOCKED: " + "; ".join(errors))
    lef_path.write_text(lef_text, encoding="utf-8")

    provided_liberty = (
        resolve_view_path(macro, "liberty", source_root)
        if macro.views.get("liberty")
        else None
    )
    liberty_path = output / f"{macro.cell}.lib"
    liberty_path.write_text(
        emit_liberty(
            macro.cell,
            macro.pins,
            geometry,
            provided=provided_liberty,
            timing_paths=macro.timing_paths,
        ),
        encoding="utf-8",
    )
    return {
        "gds": integration_gds,
        "lef": lef_path,
        "liberty": liberty_path,
        "bounds": geometry,
        "pins": macro.pins,
        "geometry": geometry,
    }


def _view_pin_name(pin, view):
    return pin.view_names.get(view, pin.name)


def _canonicalize_pin_names(geometry, pins, source_names):
    for key in ("pins", "labels", "conductors", "pin_net_ids"):
        source = geometry[key]
        geometry[key] = {
            pin.name: source[source_name]
            for pin, source_name in zip(pins, source_names)
        }
