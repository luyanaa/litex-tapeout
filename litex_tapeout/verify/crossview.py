#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import re

from litex_tapeout.ip.views.lef import (
    lef_foreign,
    lef_macro_name,
    lef_obs_rects,
    lef_origin,
    lef_pin_rects,
    lef_size,
    pin_use,
)


def physical_errors(lef, geometry, pins=None, cell=None, gds_cell=None):
    pins = tuple(pins or ())
    errors = []

    macro_name = lef_macro_name(lef)
    if macro_name is None:
        errors.append("PHY-001: LEF is missing its MACRO master")
    elif cell is not None and macro_name != cell:
        errors.append(f"PHY-001: LEF MACRO {macro_name} does not match master {cell}")

    foreign = lef_foreign(lef)
    if foreign is None:
        errors.append("PHY-001: LEF is missing its normalized FOREIGN mapping")
    else:
        foreign_name, foreign_origin = foreign
        if cell is not None and foreign_name != cell:
            errors.append(
                f"PHY-001: LEF FOREIGN {foreign_name} does not match logical master {cell}"
            )
        if foreign_origin != (0.0, 0.0):
            errors.append("PHY-001: normalized FOREIGN origin must be 0 0")

    origin = lef_origin(lef)
    if origin != (0.0, 0.0):
        errors.append("PHY-001: LEF ORIGIN must be 0 0")

    if gds_cell is not None and geometry.get("cell") != gds_cell:
        errors.append(
            f"PHY-001: GDS source cell {geometry.get('cell')} does not match {gds_cell}"
        )

    size = lef_size(lef)
    expected_size = (geometry.get("width"), geometry.get("height"))
    if size != expected_size:
        errors.append(
            f"PHY-001: LEF SIZE {size} does not match GDS bounds {expected_size}"
        )

    expected_names = {}
    for pin in pins:
        name = pin.lef_name()
        if name in expected_names:
            errors.append(f"PHY-004: multiple macro pins map to LEF name {name}")
        expected_names[name] = pin
    try:
        ports = lef_pin_rects(lef)
    except ValueError as error:
        return errors + [f"PHY-005: {error}"]
    actual_names = set(ports)
    if expected_names:
        missing = sorted(set(expected_names) - actual_names)
        extra = sorted(actual_names - set(expected_names))
        if missing:
            errors.append("PHY-004: LEF is missing pins " + ", ".join(missing))
        if extra:
            errors.append("PHY-004: LEF has unexpected pins " + ", ".join(extra))

    geometry_pins = geometry.get("pins", {})
    if expected_names:
        missing_geometry = sorted(
            pin.name for pin in pins if not geometry_pins.get(pin.name)
        )
        extra_geometry = sorted(set(geometry_pins) - {pin.name for pin in pins})
        if missing_geometry:
            errors.append(
                "PHY-004: GDS has no label-connected landing for "
                + ", ".join(missing_geometry)
            )
        if extra_geometry:
            errors.append(
                "PHY-004: GDS has unexpected labeled pins "
                + ", ".join(extra_geometry)
            )

    if expected_names:
        labels = geometry.get("labels", {})
        missing_labels = sorted(pin.name for pin in pins if not labels.get(pin.name))
        extra_labels = sorted(set(labels) - {pin.name for pin in pins})
        if missing_labels:
            errors.append(
                "PHY-004: GDS has no top-level label for " + ", ".join(missing_labels)
            )
        if extra_labels:
            errors.append(
                "PHY-004: GDS has unexpected pin labels " + ", ".join(extra_labels)
            )
    obs = lef_obs_rects(lef)
    for pin_name, pin in expected_names.items():
        layer_regions = geometry_pins.get(pin.name, {})
        port_layers = ports.get(pin_name, {})
        if not any(port_layers.values()):
            errors.append(f"PHY-004: {pin_name} has no LEF port geometry")
            continue
        for layer, rects in port_layers.items():
            support = layer_regions.get(layer)
            if not support:
                errors.append(
                    f"PHY-005: {pin_name} has LEF port geometry on unsupported layer {layer}"
                )
                continue
            for rect in rects:
                if _invalid_rect(rect) or _uncovered(rect, support):
                    errors.append(
                        f"PHY-005: {pin_name} LEF port on {layer} is outside its GDS landing region"
                    )
                    break
        _check_label_access(pin, port_layers, geometry, errors)

    for layer, rects in geometry.get("obs", {}).items():
        for rect in rects:
            if _invalid_rect(rect) or _uncovered(rect, obs.get(layer, ())):
                errors.append(
                    f"PHY-003: internal {layer} geometry is not covered by LEF OBS"
                )
                break

    all_ports = {}
    for pin_ports in ports.values():
        for layer, rects in pin_ports.items():
            all_ports.setdefault(layer, []).extend(rects)
    for layer, rects in geometry.get("metal", {}).items():
        coverage = list(obs.get(layer, ())) + all_ports.get(layer, [])
        for rect in rects:
            if _invalid_rect(rect) or _uncovered(rect, coverage):
                errors.append(
                    f"PHY-003: internal {layer} metal is outside LEF OBS and PORT geometry"
                )
                break

    _check_pin_shorts(geometry.get("pin_net_ids", {}), geometry_pins, errors)
    _check_pin_electrical_use(expected_names, lef, errors)
    return errors


def _check_label_access(pin, port_layers, geometry, errors):
    name = pin.lef_name()
    offset = geometry.get("offset", (0.0, 0.0))
    for label in geometry.get("labels", {}).get(pin.name, ()):
        layer = label["layer"]
        point = (
            label["point"][0] - offset[0],
            label["point"][1] - offset[1],
        )
        if not any(_contains_point(rect, point) for rect in port_layers.get(layer, ())):
            errors.append(
                f"PHY-005: {name} GDS label at {point} is not exposed by a LEF port on {layer}"
            )


def _check_pin_shorts(net_ids, pins, errors):
    if set(net_ids) != set(pins):
        errors.append("PHY-002: measured pin net identities are missing or inconsistent")
        return
    owners = {}
    for pin, identity in net_ids.items():
        previous = owners.setdefault(identity, pin)
        if previous != pin:
            errors.append(f"PHY-002: GDS physical net is shared by {previous} and {pin}")


def _check_pin_electrical_use(expected_names, lef, errors):
    blocks = _pin_blocks(lef)
    for name, pin in expected_names.items():
        block = blocks.get(name, "")
        required_use = pin_use(pin)
        if required_use and f"USE {required_use}" not in block:
            errors.append(f"PHY-006: {name} must be USE {required_use}")


def _pin_blocks(lef):
    blocks = {}
    current = None
    lines = []
    for line in lef.splitlines():
        match = re.match(r"\s*PIN\s+(\S+)", line)
        if match:
            current = match.group(1)
            lines = [line]
            continue
        if current is None:
            continue
        lines.append(line)
        if line.strip() == f"END {current}":
            blocks[current] = "\n".join(lines)
            current = None
    return blocks


def _uncovered(rect, covers):
    remaining = [tuple(rect)]
    for cover in covers:
        remaining = [
            piece
            for candidate in remaining
            for piece in _subtract(candidate, cover)
        ]
        if not remaining:
            return []
    return remaining


def _subtract(rect, cover):
    x0, y0, x1, y1 = rect
    cx0, cy0, cx1, cy1 = cover
    ix0, iy0 = max(x0, cx0), max(y0, cy0)
    ix1, iy1 = min(x1, cx1), min(y1, cy1)
    if ix0 >= ix1 or iy0 >= iy1:
        return [rect]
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


def _invalid_rect(rect):
    return len(rect) != 4 or rect[0] >= rect[2] or rect[1] >= rect[3]


def _contains_point(rect, point):
    return rect[0] <= point[0] <= rect[2] and rect[1] <= point[1] <= rect[3]


