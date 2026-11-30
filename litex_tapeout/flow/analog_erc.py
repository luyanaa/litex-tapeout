"""Analog ERC / EMIR rules for the fixed analog routes.

Physical connectivity is necessary and not sufficient: a route that connects the
BGP supply to the pad can still be too narrow, too resistive, too inductive to
the reference, or unshielded against a digital aggressor, and two nets that are
different in the database (``AVSS`` / ``DVSS``) say nothing about the substrate
that actually joins them in silicon.

This module turns that into explicit rules.  Every rule returns one of

``pass``
    the property was computed from real geometry or a real technology fact and
    the declared budget is met,
``fail``
    computed, budget exceeded (with the numbers), or
``unproven``
    the inputs the rule needs are not available.

``unproven`` is never treated as a pass, and an overall result of ``pass``
requires every rule to pass: a check that cannot be made must not look green.
The technology facts come from the pinned PDK's technology LEF (layer width,
via resistance and via current density), the geometry comes from the
endpoint/graph model, and the budgets are declared per net (a rule that needs a
budget that nobody declared is ``unproven``, not silently skipped).

Rules
-----
ANA-PWR-001  analog supply/ground minimum width per layer
ANA-PWR-002  via count and per-via current against the LEF current density
ANA-PWR-003  supply/ground path resistance
ANA-PWR-004  IR drop along a supply path
ANA-PWR-005  ground (return path) bounce
ANA-NET-001  reference net parasitic capacitance
ANA-NET-002  coupling from digital aggressors
ANA-NET-003  shield connectivity and coverage
ANA-SUB-001  substrate and well bias strategy
ANA-SUB-002  guard ring and latch-up provisions
"""

from __future__ import annotations

import re
from pathlib import Path

from litex_tapeout.flow.analog_topology import AnalogTopologyError, parse

RULE_IDS = (
    "ANA-PWR-001", "ANA-PWR-002", "ANA-PWR-003", "ANA-PWR-004", "ANA-PWR-005",
    "ANA-NET-001", "ANA-NET-002", "ANA-NET-003",
    "ANA-SUB-001", "ANA-SUB-002",
)

PASS, FAIL, UNPROVEN = "pass", "fail", "unproven"


class AnalogErcError(ValueError):
    """The ERC request itself is inconsistent (not a rule failure)."""


# -- technology facts ---------------------------------------------------------

def read_technology_facts(tech_lef):
    """Read the layer/via facts the rules need from a technology LEF.

    Returns ``{"layers": {name: {"width", "resistance", "dc_current_density"}},
    "vias": {name: {"resistance", "dc_current_density", "cut_area"}},
    "layer_order": [names in stack order]}``.  Units are the LEF ones: microns,
    ohms per cut, milliampere per square micron.
    """
    text = Path(tech_lef).read_text(encoding="utf-8")
    layers, vias, order = {}, {}, []
    for block in re.finditer(r"^LAYER\s+(\S+)\n(.*?)^END\s+\1", text, re.MULTILINE | re.DOTALL):
        name, body = block.group(1), block.group(2)
        layer_type = re.search(r"TYPE\s+(\S+)", body)
        if layer_type and layer_type.group(1).upper() == "ROUTING":
            order.append(name)
        width = re.search(r"^\s*WIDTH\s+([0-9.]+)", body, re.MULTILINE)
        resistance = re.search(r"^\s*RESISTANCE\s+([0-9.]+)", body, re.MULTILINE)
        density = re.search(r"DCCURRENTDENSITY\s+AVERAGE\s+([0-9.]+)", body)
        layers[name] = {
            "routing": bool(layer_type and layer_type.group(1).upper() == "ROUTING"),
            "width": float(width.group(1)) if width else None,
            "resistance": float(resistance.group(1)) if resistance else None,
            "dc_current_density": float(density.group(1)) if density else None,
        }
    for block in re.finditer(r"^via\s+(\S+)\s+\S+\n(.*?)^end\s+\1", text,
                             re.MULTILINE | re.DOTALL | re.IGNORECASE):
        name, body = block.group(1), block.group(2)
        if "XX" in name:
            continue  # cut-generating template, not a placeable via
        resistance = re.search(r"^\s*RESISTANCE\s+([0-9.]+)", body, re.MULTILINE)
        density = re.search(r"DCCURRENTDENSITY\s+AVERAGE\s+([0-9.]+)", body)
        rects = re.findall(r"RECT\s+(-?[0-9.]+)\s+(-?[0-9.]+)\s+(-?[0-9.]+)\s+(-?[0-9.]+)",
                           body)
        # A single-cut via lists its cut as the smallest RECT in the block.
        cut_areas = [
            (float(x1) - float(x0)) * (float(y1) - float(y0))
            for x0, y0, x1, y1 in rects
        ]
        vias[name] = {
            "resistance": float(resistance.group(1)) if resistance else None,
            "dc_current_density": float(density.group(1)) if density else None,
            # The cut area of a single-cut via is the smallest RECT in the block.
            "cut_area": min(cut_areas) if cut_areas else None,
        }
    # Cut layers: a placeable via name ("Via1_s") is derived from the via
    # template ("Via1_XX"), so its capacity comes from the cut layer facts.
    cuts = {}
    for block in re.finditer(r"^via\s+(\S+)\s+\S+\n(.*?)^end\s+\1", text,
                             re.MULTILINE | re.DOTALL | re.IGNORECASE):
        body = block.group(2)
        sections = re.split(r"^\s*layer\s+(\S+)\s*;", body, flags=re.MULTILINE | re.IGNORECASE)
        for index in range(1, len(sections) - 1, 2):
            cut_layer, section = sections[index], sections[index + 1]
            rects = re.findall(
                r"RECT\s+(-?[0-9.]+)\s+(-?[0-9.]+)\s+(-?[0-9.]+)\s+(-?[0-9.]+)", section)
            if not rects:
                continue
            area = min((float(x1) - float(x0)) * (float(y1) - float(y0))
                       for x0, y0, x1, y1 in rects)
            layer = layers.get(cut_layer) or {}
            if layer.get("routing"):
                continue  # an enclosure rectangle, not a cut
            cuts[cut_layer] = {
                "cut_area": area,
                "resistance": layer.get("resistance"),
                "dc_current_density": layer.get("dc_current_density"),
            }
    if not layers:
        raise AnalogErcError(f"{tech_lef}: no LAYER blocks found")
    return {"layers": layers, "vias": vias, "cuts": cuts, "layer_order": order}


def via_current_limit_ma(tech_facts, via_name, cut_count=1):
    """DC current limit of a via in mA from the LEF density and cut geometry.

    A named via may be listed directly, or be derived from a via template: its
    name then starts with the cut layer (``Via1_s`` -> cut layer ``Via1``).
    """
    vias = (tech_facts or {}).get("vias") or {}
    cuts = (tech_facts or {}).get("cuts") or {}
    fact = vias.get(via_name)
    if fact is None:
        for cut_layer in sorted(cuts, key=len, reverse=True):
            if via_name.startswith(cut_layer):
                fact = cuts[cut_layer]
                break
    if not fact:
        return None
    density = fact.get("dc_current_density")
    area = fact.get("cut_area")
    if density is None or area is None:
        return None
    return density * area * 1000.0 * cut_count


# -- rules --------------------------------------------------------------------

def check(contracts, facts, *, dbu=1000):
    """Run every rule and return ``{rule: {status, detail, values}}``.

    ``contracts`` maps net name to ``{"routing": <route dict>, "electrical_type":
    ..., "iterms": [(instance, pin), ...]}``; ``facts`` is the declared intent::

        {
          "layers": {...},                     # optional; overrides the PDK facts
          "nets": {
            "AVDD": {"current_a": 0.004, "voltage_v": 3.3,
                     "min_width_um": {"Metal2": 0.8},
                     "max_resistance_ohm": 30, "max_ir_drop_v": 0.1,
                     "max_bounce_v": 0.1, "min_via_count": 2},
            "vref": {"current_a": 1e-6, "max_capacitance_pf": 0.5,
                     "return_net": "AVSS"},
          },
          "substrate": {"type": "p-substrate", "ties": ["AVSS"], "wells": {...}},
          "guard_ring": {"macros": ["u_bandgap"], "width_um": 1.0},
          "shield_spacing_um": 1.0,
        }
    """
    tech_facts = {
        "layers": facts.get("layers") or {},
        "vias": facts.get("vias") or {},
        "cuts": facts.get("cuts") or {},
        "layer_order": facts.get("layer_order") or [],
    }
    topologies = {}
    for net_name, contract in contracts.items():
        route = contract.get("routing")
        if route is None:
            continue
        try:
            topologies[net_name] = parse(
                net_name, route, dbu, bound_iterms=tuple(contract.get("iterms") or ()))
        except AnalogTopologyError as error:
            raise AnalogErcError(str(error)) from None

    results = {}
    for net_name, contract in contracts.items():
        kind = contract.get("electrical_type")
        topology = topologies.get(net_name)
        intent = (facts.get("nets") or {}).get(net_name) or {}
        if topology is None:
            continue
        if kind in {"supply", "ground"}:
            results[f"{net_name}:{RULE_IDS[0]}"] = _minimum_width(
                net_name, topology, intent, tech_facts)
            results[f"{net_name}:{RULE_IDS[1]}"] = _via_capacity(
                net_name, topology, intent, tech_facts)
            results[f"{net_name}:{RULE_IDS[2]}"] = _path_resistance(
                net_name, topology, intent, tech_facts)
            if kind == "supply":
                results[f"{net_name}:{RULE_IDS[3]}"] = _ir_drop(
                    net_name, topology, intent, tech_facts)
            else:
                results[f"{net_name}:{RULE_IDS[4]}"] = _ground_bounce(
                    net_name, topology, intent, tech_facts)
        if contract.get("role") == "reference" or kind == "analog":
            results[f"{net_name}:{RULE_IDS[5]}"] = _parasitic_capacitance(
                net_name, topology, intent, tech_facts)
            results[f"{net_name}:{RULE_IDS[6]}"] = _aggressor_coupling(net_name, intent)
            results[f"{net_name}:{RULE_IDS[7]}"] = _shield_coverage(
                net_name, topology, intent, facts, contracts, topologies, tech_facts)
        results[f"{net_name}:{RULE_IDS[8]}"] = _substrate_bias(net_name, facts)
        results[f"{net_name}:{RULE_IDS[9]}"] = _guard_ring(net_name, contract, facts)
    return results


def _status(status, detail, **values):
    return {"status": status, "detail": detail, "values": values}


def _length_um(topology, segment):
    return segment.length / 1000.0


def _width_um(segment):
    return segment.width / 1000.0


def _minimum_width(net_name, topology, intent, tech_facts):
    floors = intent.get("min_width_um") or {}
    if not floors and not tech_facts["layers"]:
        return _status(UNPROVEN, "no width floor declared and no technology facts loaded")
    violations = []
    for segment in topology.segments:
        tech_width = (tech_facts["layers"].get(segment.layer) or {}).get("width")
        floor = floors.get(segment.layer)
        if floor is None and tech_width is None:
            return _status(UNPROVEN,
                           f"{net_name}: no width floor for {segment.layer}")
        floor = max(value for value in (floor, tech_width) if value is not None)
        if _width_um(segment) < floor:
            violations.append((segment.index, segment.layer, _width_um(segment), floor))
    if violations:
        index, layer, width, floor = violations[0]
        return _status(FAIL,
                       f"{net_name}: segment {index} on {layer} is {width:.3f} um wide, below "
                       f"the {floor:.3f} um analog power floor",
                       segment=index, layer=layer, width_um=width, floor_um=floor,
                       violations=len(violations))
    return _status(PASS, f"{net_name}: every segment meets its analog power width floor",
                   segments=len(topology.segments))


def _via_capacity(net_name, topology, intent, tech_facts):
    required = intent.get("min_via_count")
    current = intent.get("current_a")
    if not topology.vias:
        if required:
            return _status(FAIL, f"{net_name}: no via on the path, {required} required")
        if current:
            return _status(UNPROVEN,
                           f"{net_name}: current is declared but the path has no via and no "
                           f"redundancy budget")
        return _status(PASS, f"{net_name}: no via on the path and no current declared")
    limits = []
    for via in topology.vias:
        limit = via_current_limit_ma(tech_facts, via.name)
        if limit is None:
            return _status(UNPROVEN,
                           f"{net_name}: no LEF current density/cut area for via {via.name}")
        limits.append((via.name, limit))
    count = len(topology.vias)
    if required is not None and count < required:
        return _status(FAIL,
                       f"{net_name}: {count} via(s) on the path, {required} required for "
                       f"redundancy", vias=count, required=required)
    if current is None:
        return _status(UNPROVEN,
                       f"{net_name}: via current capacity known but no path current declared",
                       vias=count, limit_ma=min(limit for _, limit in limits))
    per_via_ma = current * 1000.0 / count
    worst = min(limit for _, limit in limits)
    if per_via_ma > worst:
        return _status(FAIL,
                       f"{net_name}: {per_via_ma:.3f} mA per via exceeds the {worst:.3f} mA "
                       f"LEF limit of {min(limits)[0]}",
                       per_via_ma=per_via_ma, limit_ma=worst, vias=count)
    return _status(PASS,
                   f"{net_name}: {per_via_ma:.3f} mA per via within the {worst:.3f} mA limit",
                   per_via_ma=per_via_ma, limit_ma=worst, vias=count)


def _resistance_ohm(topology, tech_facts, intent):
    sheet = intent.get("sheet_resistance_ohm") or facts_layers(tech_facts)
    total = 0.0
    for segment in topology.segments:
        per_square = sheet.get(segment.layer)
        if per_square is None:
            return None, f"no sheet resistance for {segment.layer}"
        total += per_square * _length_um(topology, segment) / _width_um(segment)
    return total, None


def facts_layers(tech_facts):
    """Sheet resistance per layer from the LEF resistance and layer width.

    The LEF ``RESISTANCE`` of a routing layer is ohm/square for the layer, which
    is what the resistance estimate needs.
    """
    sheet = {}
    for name, layer in (tech_facts.get("layers") or {}).items():
        if layer.get("resistance") is not None:
            sheet[name] = layer["resistance"]
    return sheet


def _path_resistance(net_name, topology, intent, tech_facts):
    budget = intent.get("max_resistance_ohm")
    resistance, problem = _resistance_ohm(topology, tech_facts, intent)
    if resistance is None:
        return _status(UNPROVEN, f"{net_name}: {problem}")
    if budget is None:
        return _status(UNPROVEN,
                       f"{net_name}: path resistance is {resistance:.3f} ohm but no budget is "
                       f"declared", resistance_ohm=resistance)
    if resistance > budget:
        return _status(FAIL,
                       f"{net_name}: path resistance {resistance:.3f} ohm exceeds the "
                       f"{budget} ohm budget", resistance_ohm=resistance, budget_ohm=budget)
    return _status(PASS, f"{net_name}: path resistance {resistance:.3f} ohm within budget",
                   resistance_ohm=resistance, budget_ohm=budget)


def _ir_drop(net_name, topology, intent, tech_facts):
    budget = intent.get("max_ir_drop_v")
    current = intent.get("current_a")
    resistance, problem = _resistance_ohm(topology, tech_facts, intent)
    if resistance is None:
        return _status(UNPROVEN, f"{net_name}: {problem}")
    if current is None or budget is None:
        return _status(UNPROVEN,
                       f"{net_name}: IR drop needs a declared current and max_ir_drop_v",
                       resistance_ohm=resistance)
    drop = current * resistance
    share = drop / intent["voltage_v"] if intent.get("voltage_v") else None
    values = {"ir_drop_v": drop, "resistance_ohm": resistance, "budget_v": budget}
    if share is not None:
        values["share_of_supply"] = share
    if drop > budget:
        return _status(FAIL,
                       f"{net_name}: IR drop {drop * 1000:.3f} mV exceeds the {budget * 1000:.3f} mV "
                       f"budget", **values)
    return _status(PASS,
                   f"{net_name}: IR drop {drop * 1000:.3f} mV within budget", **values)


def _ground_bounce(net_name, topology, intent, tech_facts):
    budget = intent.get("max_bounce_v")
    current = intent.get("current_a")
    resistance, problem = _resistance_ohm(topology, tech_facts, intent)
    if resistance is None:
        return _status(UNPROVEN, f"{net_name}: {problem}")
    if current is None or budget is None:
        return _status(UNPROVEN,
                       f"{net_name}: ground bounce needs a declared return current and "
                       f"max_bounce_v", resistance_ohm=resistance)
    bounce = current * resistance
    values = {"bounce_v": bounce, "resistance_ohm": resistance, "budget_v": budget}
    if bounce > budget:
        return _status(FAIL,
                       f"{net_name}: ground bounce {bounce * 1000:.3f} mV exceeds the "
                       f"{budget * 1000:.3f} mV budget", **values)
    return _status(PASS, f"{net_name}: ground bounce {bounce * 1000:.3f} mV within budget",
                   **values)


def _parasitic_capacitance(net_name, topology, intent, tech_facts):
    budget = intent.get("max_capacitance_pf")
    caps = intent.get("capacitance_ff_per_um2") or {}
    if not caps:
        return _status(UNPROVEN,
                       f"{net_name}: no extracted or declared capacitance per area; field "
                       f"solver/parasitic extraction is required for this rule")
    total_pf = 0.0
    for segment in topology.segments:
        per_area = caps.get(segment.layer)
        if per_area is None:
            return _status(UNPROVEN, f"{net_name}: no capacitance density for {segment.layer}")
        area_um2 = _length_um(topology, segment) * _width_um(segment)
        total_pf += area_um2 * per_area / 1000.0
    if budget is None:
        return _status(UNPROVEN,
                       f"{net_name}: capacitance is {total_pf:.4f} pF but no budget is declared",
                       capacitance_pf=total_pf)
    if total_pf > budget:
        return _status(FAIL,
                       f"{net_name}: reference net capacitance {total_pf:.4f} pF exceeds the "
                       f"{budget} pF budget", capacitance_pf=total_pf, budget_pf=budget)
    return _status(PASS,
                   f"{net_name}: reference net capacitance {total_pf:.4f} pF within budget",
                   capacitance_pf=total_pf, budget_pf=budget)


def _aggressor_coupling(net_name, intent):
    aggressors = intent.get("aggressors")
    if not aggressors:
        return _status(UNPROVEN,
                       f"{net_name}: coupling needs the geometry of the digital aggressors; "
                       f"declare them once their routes are fixed (or extract the coupling)")
    return _status(UNPROVEN,
                   f"{net_name}: aggressor list declared but no coupling extraction is wired "
                   f"in; this rule needs field/coupling extraction, not geometry arithmetic")


def _shield_coverage(net_name, topology, intent, facts, contracts, topologies, tech_facts):
    shield = intent.get("shield")
    if shield is None:
        return _status(UNPROVEN,
                       f"{net_name}: no shield declared for this reference net")
    shield_contract = contracts.get(shield)
    if shield_contract is None:
        return _status(FAIL, f"{net_name}: shield {shield!r} is not a fixed-route contract")
    if shield_contract.get("electrical_type") not in {"supply", "ground"}:
        return _status(FAIL,
                       f"{net_name}: shield {shield!r} is not a supply/ground net, so it cannot "
                       f"return the coupled charge")
    shield_topology = topologies.get(shield)
    if shield_topology is None:
        return _status(FAIL, f"{net_name}: shield {shield!r} has no fixed-route geometry")
    spacing = facts.get("shield_spacing_um")
    if spacing is None:
        return _status(UNPROVEN,
                       f"{net_name}: shield {shield!r} exists but no shield_spacing_um is declared")
    layer_order = tech_facts.get("layer_order") or []
    covered = 0.0
    total = 0.0
    for segment in topology.segments:
        total += _length_um(topology, segment)
        for other in shield_topology.segments:
            if not _adjacent(segment.layer, other.layer, layer_order):
                continue
            overlap = _parallel_overlap_um(segment, other, spacing)
            covered += overlap
    coverage = covered / total if total else 0.0
    values = {"coverage": coverage, "shield": shield, "spacing_um": spacing}
    if coverage <= 0:
        return _status(FAIL,
                       f"{net_name}: shield {shield!r} runs on no adjacent layer within "
                       f"{spacing} um of the reference net", **values)
    if coverage < 1.0:
        return _status(FAIL,
                       f"{net_name}: shield {shield!r} covers {coverage * 100:.1f}% of the "
                       f"reference net", **values)
    return _status(PASS, f"{net_name}: shield {shield!r} covers the reference net", **values)


def _adjacent(layer, other, layer_order):
    if not layer_order:
        return layer != other
    try:
        return abs(layer_order.index(layer) - layer_order.index(other)) == 1
    except ValueError:
        return False


def _parallel_overlap_um(reference, shield, spacing_um):
    """Length of the reference segment a shield segment runs beside.

    Two edges are compared only when they are parallel (both horizontal or both
    vertical); the perpendicular offset between their centerlines must be within
    the shield spacing, and the returned length is the overlapping run.
    """
    spacing_dbu = spacing_um * 1000.0
    covered = 0.0
    for first, second in zip(reference.points, reference.points[1:]):
        horizontal = first[1] == second[1]
        for other_first, other_second in zip(shield.points, shield.points[1:]):
            if (other_first[1] == other_second[1]) != horizontal:
                continue
            if horizontal:
                if abs(first[1] - other_first[1]) > spacing_dbu:
                    continue
                low = max(min(first[0], second[0]), min(other_first[0], other_second[0]))
                high = min(max(first[0], second[0]), max(other_first[0], other_second[0]))
            else:
                if abs(first[0] - other_first[0]) > spacing_dbu:
                    continue
                low = max(min(first[1], second[1]), min(other_first[1], other_second[1]))
                high = min(max(first[1], second[1]), max(other_first[1], other_second[1]))
            if high > low:
                covered += (high - low) / 1000.0
    return covered


def _substrate_bias(net_name, facts):
    substrate = facts.get("substrate")
    if not substrate:
        return _status(UNPROVEN,
                       f"{net_name}: no substrate/well strategy declared; distinct AVSS and DVSS "
                       f"nets do not prove electrical isolation in the substrate")
    ties = substrate.get("ties") or []
    if not ties:
        return _status(UNPROVEN, f"{net_name}: substrate strategy declares no tie net")
    known = set(facts.get("nets") or {}) | set(ties)
    wells = substrate.get("wells") or {}
    for well, net in wells.items():
        if net not in known:
            return _status(FAIL, f"{net_name}: well {well!r} is tied to undeclared net {net!r}")
    return _status(PASS,
                   f"{net_name}: substrate {substrate.get('type')!r} tied to {sorted(ties)} with "
                   f"wells {wells}", ties=sorted(ties), wells=wells)


def _guard_ring(net_name, contract, facts):
    guard = facts.get("guard_ring")
    if not guard:
        return _status(UNPROVEN,
                       f"{net_name}: no guard-ring/latch-up declaration; latch-up immunity "
                       f"cannot be inferred from the route")
    macros = set(guard.get("macros") or [])
    instances = {instance for instance, _ in contract.get("iterms") or ()}
    missing = instances - macros
    if missing:
        return _status(FAIL,
                       f"{net_name}: macro(s) {sorted(missing)} have no declared guard ring",
                       missing=sorted(missing))
    if guard.get("width_um") is None:
        return _status(UNPROVEN,
                       f"{net_name}: guard ring declared without a width to check against the "
                       f"PDK latch-up rule")
    return _status(PASS,
                   f"{net_name}: guard ring {guard['width_um']} um declared for {sorted(instances)}",
                   width_um=guard["width_um"])


# -- summary ------------------------------------------------------------------

def summarize(results):
    """Aggregate per-rule results into one status; unproven is never a pass."""
    if not results:
        return {"status": UNPROVEN, "counts": {}, "detail": "no rule produced a result"}
    counts = {PASS: 0, FAIL: 0, UNPROVEN: 0}
    for result in results.values():
        counts[result["status"]] += 1
    if counts[FAIL]:
        status = FAIL
    elif counts[UNPROVEN]:
        status = UNPROVEN
    else:
        status = PASS
    failing = sorted(name for name, result in results.items() if result["status"] == FAIL)
    unproven = sorted(name for name, result in results.items() if result["status"] == UNPROVEN)
    return {"status": status, "counts": counts, "fail": failing, "unproven": unproven}
