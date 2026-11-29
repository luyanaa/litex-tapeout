#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import re


_BUS = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\[(\d+):(\d+)\]$")
_ANALOG = {"analog_io", "differential", "vref", "power", "ground", "phy"}
_LEF_USE = {
    "power": "POWER",
    "ground": "GROUND",
    "clock": "CLOCK",
    "digital": "SIGNAL",
    "analog_io": "ANALOG",
    "differential": "ANALOG",
    "vref": "ANALOG",
    "phy": "ANALOG",
}


def expand_pins(names):
    expanded = []
    for name in names:
        match = _BUS.fullmatch(name)
        if not match:
            expanded.append(name)
            continue
        base, left, right = match.group(1), int(match.group(2)), int(match.group(3))
        start, stop = sorted((left, right))
        expanded.extend(f"{base}[{index}]" for index in range(start, stop + 1))
    return expanded


def check_cross_view(spec):
    """Views may use explicit maps. Equality of every raw pin list is not required."""
    errors = []
    verilog = set(expand_pins(spec["verilog"]))
    lef = set(expand_pins(spec["lef"]))
    cdl = set(expand_pins(spec["cdl"]))
    labels = set(expand_pins(spec["gds_labels"]))
    for pin in spec["pins"]:
        kind = pin["kind"]
        functional = set(expand_pins([pin["name"]]))
        physical = set(expand_pins([pin.get("lef", pin["name"])]))
        if kind not in {"power", "ground"} and not functional <= verilog:
            errors.append(f"{pin['name']}: functional view is missing this pin")
        if not physical <= lef:
            errors.append(f"{pin['name']}: LEF has no pin {pin.get('lef', pin['name'])}")
        if kind in {"power", "ground"} and pin["name"] not in cdl and not physical <= cdl:
            errors.append(f"{pin['name']}: CDL is missing this supply")
        if kind not in {"power", "ground"} and not physical <= cdl and not functional <= cdl:
            errors.append(f"{pin['name']}: CDL is missing this pin")
        if not physical <= labels:
            errors.append(f"{pin['name']}: GDS has no label on {pin.get('lef', pin['name'])}")
        for lef_name in physical:
            use = spec["lef_use"].get(lef_name)
            if use != _LEF_USE[kind]:
                errors.append(f"{pin['name']}: LEF USE {use} does not match {kind}")
                break
            if kind in _ANALOG and lef_name in spec.get("liberty", ()):
                errors.append(f"{pin['name']}: Liberty cannot model analog behavior")
                break
    for layer in spec.get("required_obs", ()):
        if layer not in spec.get("obs", ()):
            errors.append(f"LEF OBS is missing {layer}")
    return errors


def check_placement(die, instances):
    errors = []
    boxes = []
    for instance in instances:
        if instance["orientation"] not in instance["allowed"]:
            errors.append(f"{instance['name']}: orientation {instance['orientation']} is not allowed")
        width, height = instance["w"], instance["h"]
        if instance["orientation"] in {"E", "W", "FE", "FW"}:
            width, height = height, width
        box = (instance["x"], instance["y"], instance["x"] + width, instance["y"] + height)
        if box[0] < die[0] or box[1] < die[1] or box[2] > die[2] or box[3] > die[3]:
            errors.append(f"{instance['name']}: outside the die")
        for name, other in boxes:
            if _overlap(box, other):
                errors.append(f"{instance['name']} overlaps {name}")
        boxes.append((instance["name"], box))
    return errors


def _overlap(left, right):
    return left[0] < right[2] and right[0] < left[2] and left[1] < right[3] and right[1] < left[3]
