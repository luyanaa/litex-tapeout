#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import re

from litex_tapeout.ip.macro import SUPPLY_KINDS, check_macro


STEPS = (
    "CheckMacroContract",
    "ApplyAnalogConstraints",
    "RouteAnalogNets",
    "CheckAnalogConnectivity",
    "ExtractAnalogBoundary",
)

_NO_BUFFER = {"analog_io", "differential", "vref", "power", "ground", "phy"}
_OPTIMIZER = ("buf", "inv", "tiehi", "tielo", "dly", "buf_")
_NET = re.compile(
    r"^\s*-\s+(\S+)\s+(.*?)\s+\+\s+USE\s+(\S+)\s*$",
    re.M,
)
_CONN = re.compile(r"\(\s*(\S+)\s+(\S+)\s*\)")


def emit_librelane(instances):
    """Convert bound macros into LibreLane config. Supply strings do not finish analog PDN."""
    lines = ["MACROS:"]
    connections = []
    for instance in instances:
        macro = instance["macro"]
        lines.append(f"  {macro.name}:")
        for key in ("gds", "lef", "vh", "lib"):
            value = macro.views.get(key)
            if not value:
                continue
            lines.append(f"    {key}:")
            if isinstance(value, dict):
                for corner, paths in value.items():
                    lines.append(f"      {corner!r}:")
                    for path in paths:
                        lines.append(f"        - dir::{path}")
            else:
                for path in value if isinstance(value, (list, tuple)) else (value,):
                    lines.append(f"      - dir::{path}")
        lines.append("    instances:")
        lines.append(f"      {instance['name']}:")
        x, y = instance["location"]
        lines.append(f"        location: [{x}, {y}]")
        lines.append(f"        orientation: {instance['orientation']}")
        supplies = {pin.name: instance["supply_nets"][pin.name]
                    for pin in macro.pins if pin.kind in SUPPLY_KINDS and pin.name in instance["supply_nets"]}
        power = next((pin.name for pin in macro.pins if pin.kind == "power" and pin.name in supplies), None)
        ground = next((pin.name for pin in macro.pins if pin.kind == "ground" and pin.name in supplies), None)
        if power and ground:
            connections.append(
                f"{instance['name']} {power} {ground} {supplies[power]} {supplies[ground]}"
            )
    if connections:
        lines.append("PDN_MACRO_CONNECTIONS:")
        lines.extend(f"  - {item!r}" for item in connections)
    lines.append("# PDN_MACRO_CONNECTIONS only names nets. EMIR, ripple, and isolation are still open.")
    return {
        "config": "\n".join(lines) + "\n",
        "analog_pdn_complete": False,
        "pdn_connections": connections,
    }


def run_analog_steps(instances, routes=(), mode="flat", pex_gaps=()):
    if mode == "hierarchical":
        reason = "hierarchical chip integration is not in phase 1"
        return {step: [reason] for step in STEPS}
    results = {step: [] for step in STEPS}
    for instance in instances:
        results["CheckMacroContract"].extend(check_macro(instance["macro"]))
    results["ApplyAnalogConstraints"].extend(_constraints(instances, mode))
    results["RouteAnalogNets"].extend(check_routes(routes))
    results["CheckAnalogConnectivity"].extend(_connectivity(instances, routes))
    results["ExtractAnalogBoundary"].extend(_boundary(instances, pex_gaps))
    return results


def check_routes(routes):
    """Reject digital optimization on nets whose pin kind forbids buffering."""
    errors = []
    for route in routes:
        if route["kind"] not in _NO_BUFFER:
            continue
        for cell in route.get("cells", ()):
            lowered = cell.lower()
            if any(token in lowered for token in _OPTIMIZER):
                errors.append(
                    f"{route['net']}: {cell} is a digital optimizer on a {route['kind']} net"
                )
    return errors


def parse_def_routes(def_text, pin_kinds, cell_types):
    routes = []
    for name, body, _use in _NET.findall(def_text):
        connections = _CONN.findall(body)
        kinds = [pin_kinds.get(conn) for conn in connections if pin_kinds.get(conn)]
        if not kinds:
            continue
        cells = [cell_types[inst] for inst, _pin in connections if inst in cell_types]
        routes.append({"net": name, "kind": kinds[0], "cells": cells, "connections": connections})
    return routes


def _constraints(instances, mode):
    errors = []
    for instance in instances:
        macro = instance["macro"]
        if macro.kind != "analog":
            continue
        if mode == "island" and macro.keepout_um <= 0:
            errors.append(f"{instance['name']}: island mode has no keepout")
        if not any(pin.kind in _NO_BUFFER for pin in macro.pins):
            errors.append(f"{instance['name']}: analog macro has no constrained nets")
    return errors


def constraint_text(instances):
    lines = []
    for instance in instances:
        for pin in instance["macro"].pins:
            if pin.kind in _NO_BUFFER:
                lines.append(f"set_dont_touch [get_nets {{{instance['name']}/{pin.name}}}]")
    return "\n".join(lines) + ("\n" if lines else "")


def _connectivity(instances, routes):
    errors = []
    routed = {route["net"]: route for route in routes}
    for instance in instances:
        for pin in instance["macro"].pins:
            if pin.kind not in SUPPLY_KINDS:
                continue
            net = instance["supply_nets"].get(pin.name)
            if net is None:
                errors.append(f"{instance['name']}.{pin.name}: analog supply has no PDN net")
                continue
            route = routed.get(net)
            if route and any("tie" in cell.lower() for cell in route.get("cells", ())):
                errors.append(f"{instance['name']}.{pin.name}: tied to a digital tie cell, not a supply net")
    return errors


def _boundary(instances, pex_gaps):
    errors = []
    for instance in instances:
        macro = instance["macro"]
        if macro.kind != "analog":
            continue
        if not macro.views.get("pex_spice") or macro.name in pex_gaps or instance["name"] in pex_gaps:
            errors.append(f"{instance['name']}: boundary extraction is incomplete without a full PEX netlist")
    return errors

_COMPONENT = re.compile(r"^\s*-\s+(\S+)\s+(\S+)\s+\+")


def component_masters(def_text):
    masters = {}
    section = False
    for line in def_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("COMPONENTS"):
            section = True
            continue
        if stripped.startswith("END COMPONENTS"):
            break
        if not section:
            continue
        match = _COMPONENT.match(line)
        if match and not match.group(2).startswith("("):
            masters[match.group(1)] = match.group(2)
    return masters


def routes_from_def(def_text, contracts):
    classes = {contract["cell"]: contract.get("pin_class", {}) for contract in contracts}
    masters = component_masters(def_text)
    pin_kinds = {}
    for instance, master in masters.items():
        for pin, kind in classes.get(master, {}).items():
            pin_kinds[(instance, pin)] = kind
    return parse_def_routes(def_text, pin_kinds, masters)
