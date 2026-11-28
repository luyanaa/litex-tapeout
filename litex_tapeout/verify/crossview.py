#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

from litex_tapeout.ip.views.lef import foreign_offset, lef_obs_rects, lef_pin_rects, pin_use


def physical_errors(lef, geometry, pin_class=None):
    pin_class = {} if pin_class is None else pin_class
    errors = []
    offset = foreign_offset(lef)
    if offset is None:
        errors.append("PHY-001: LEF is missing the GDS FOREIGN origin offset")
        return errors
    if _away(offset, geometry["offset"]):
        errors.append("PHY-001: FOREIGN offset does not match the GDS bounding-box origin")
    if "SYMMETRY X" in lef or "SYMMETRY Y" in lef or "SYMMETRY R90" in lef:
        errors.append("PHY-001: only the N/R0 orientation is allowed")
    ports = lef_pin_rects(lef)
    absolute = {}
    for pin, rects in ports.items():
        absolute[pin] = [_shift(rect, offset) for rect in rects]
        for label in _labels(geometry["labels"].get(pin)):
            if not any(_contains_point(rect, label) for rect in absolute[pin]):
                errors.append(f"PHY-001: {pin} label {label} is not on a LEF conductor")
        direction, use = pin_use(pin, pin_class)
        if pin_class.get(pin) in {"power", "ground", "vref"} and f"USE {use}" not in _pin_block(lef, pin):
            errors.append(f"PWR-001: {pin} must be USE {use}, not a digital signal")
    names = list(absolute)
    for index, pin in enumerate(names):
        for other in names[index + 1:]:
            for left in absolute[pin]:
                for right in absolute[other]:
                    if _overlaps(left, right):
                        errors.append(f"PHY-002: {pin} shorts {other}")
    lef_obs = lef_obs_rects(lef)
    for rect in geometry.get("obs", ()):
        if not any(_contains_rect(outer, rect) for outer in lef_obs):
            errors.append(f"PHY-003: internal metal {rect} is not covered by LEF OBS")
            break
    return errors


def _pin_block(lef, pin):
    start = lef.find(f"PIN {pin}")
    if start < 0:
        return ""
    end = lef.find(f"END {pin}", start)
    return lef[start:end]


def _labels(value):
    if not value:
        return []
    if isinstance(value[0], (int, float)):
        return [value]
    return value


def _shift(rect, offset):
    return (rect[0] + offset[0], rect[1] + offset[1], rect[2] + offset[0], rect[3] + offset[1])


def _contains_point(rect, point, tolerance=0.02):
    x, y = point
    return rect[0] - tolerance <= x <= rect[2] + tolerance and rect[1] - tolerance <= y <= rect[3] + tolerance


def _contains_rect(outer, inner, tolerance=0.01):
    return (
        outer[0] <= inner[0] + tolerance
        and outer[1] <= inner[1] + tolerance
        and outer[2] >= inner[2] - tolerance
        and outer[3] >= inner[3] - tolerance
    )


def _overlaps(left, right):
    return left[0] < right[2] and right[0] < left[2] and left[1] < right[3] and right[1] < left[3]


def _away(left, right):
    return abs(left[0] - right[0]) > 0.01 or abs(left[1] - right[1]) > 0.01
