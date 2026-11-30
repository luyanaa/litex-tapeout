"""Lower a boundary SPEF into SPICE, keeping the cross-net coupling real.

``boundary.py`` already selects the boundary SPEF and proves the extracted R/C
network connects the actual terminals.  This module turns that file into
something a simulator can use, without throwing the topology away.

**One subcircuit for the whole selection, not one per net.**  A coupling
capacitor joins a node of one net to a node of another; if each net became its
own ``.subckt``, both sides would be *local* nodes of different scopes and no
electrical connection would exist at all, while the report would still claim the
coupling had been preserved.  So every selected net is emitted into a single
``analog_interconnect`` subcircuit with globally unique node names, and coupling
between two selected nets becomes a real two-node capacitor.

Handled explicitly, each with a failure mode instead of a silent approximation:

* units (``*R_UNIT``/``*C_UNIT``; ``1 OHM``/``1 KOHM``, ``1 PF``/``1 FF``),
* ``*NAME_MAP`` indirection and the ``*DELIMITER`` in terminal names,
* ground capacitors (one node) versus coupling capacitors (two nodes),
* coupling to a selected net: exact, both nodes in one scope,
* coupling to a net that is *not* selected: folded onto ``foreign_ground`` and
  listed, never silently dropped,
* duplicate records of the same coupling (some writers emit one per net) are
  dropped and listed, while several capacitors on the same pair with different
  values are kept -- those are genuine parallel capacitance,
* negative R or C: refused, because an extracted network cannot have them and a
  negative element usually means a mis-parsed table,
* node-name collisions after sanitising: renamed deterministically and reported,
* macro-internal device PEX: ``exclude_instances`` refuses it, so the same
  capacitance is not counted twice.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

_RESISTANCE_SCALE = {"OHM": 1.0, "KOHM": 1e3, "MOHM": 1e6, "MEGAOHM": 1e6}
_CAPACITANCE_SCALE = {"PF": 1e-12, "FF": 1e-15, "NF": 1e-9, "UF": 1e-6}

DEFAULT_SUBCKT = "analog_interconnect"


class SpefSpiceError(ValueError):
    """The SPEF cannot be lowered into a faithful SPICE network."""


@dataclass
class NetSummary:
    """What one SPEF net contributed to the interconnect."""

    name: str
    ports: list = field(default_factory=list)
    resistors: int = 0
    capacitors: int = 0
    total_resistance_ohm: float = 0.0
    total_capacitance_f: float = 0.0


def lower(spef, output, *, nets=None, ground="0", subckt=DEFAULT_SUBCKT,
          foreign_ground=None, exclude_instances=()):
    """Convert a boundary SPEF into one SPICE subcircuit plus a report."""
    spef = Path(spef)
    text = spef.read_text(encoding="utf-8")
    units = _units(text)
    delimiter = _delimiter(text)
    name_map = _name_map(text)
    foreign_node = ground if foreign_ground is None else foreign_ground

    def expand(name):
        name = name.strip()
        if name in name_map:
            return name_map[name]
        if delimiter in name:
            left, right = name.split(delimiter, 1)
            return name_map.get(left, left) + delimiter + name_map.get(right, right)
        return name

    requested = None if nets is None else {expand(name) for name in nets}
    excluded = {expand(name) for name in exclude_instances}
    declared = sorted({expand(match.group(1))
                       for match in re.finditer(r"^\*D_NET\s+(\S+)", text, re.MULTILINE)},
                      key=len, reverse=True)

    def owning_net(expanded):
        for candidate in declared:
            if expanded == candidate or expanded.startswith(candidate + delimiter):
                return candidate
        return None

    # -- global node registry ------------------------------------------------
    nodes = {}          # global name -> (net, raw)
    renamed = []

    def node(net, raw, owner):
        expanded = expand(raw)
        if any(expanded == prefix or expanded.startswith(prefix + delimiter)
               for prefix in excluded):
            raise SpefSpiceError(
                f"{owner}: node {expanded} belongs to excluded instance(s) {sorted(excluded)}; "
                f"macro-internal PEX must not be lowered twice")
        base = f"{_sanitize(net)}__{_sanitize(expanded)}"
        candidate, suffix = base, 1
        while candidate in nodes and nodes[candidate] != (net, expanded):
            suffix += 1
            candidate = f"{base}_{suffix}"
        if candidate != base:
            renamed.append({"requested": base, "assigned": candidate,
                            "net": net, "node": expanded})
        nodes[candidate] = (net, expanded)
        return candidate

    summaries = {}
    resistors, capacitors = [], []
    coupling_exact, coupling_folded = [], []
    duplicates, parallel = [], []
    seen_coupling = {}
    seen_passive = set()

    for block in re.finditer(r"^\*D_NET\s+(\S+)\s+(\S+)[^\n]*\n(.*?)^\*END\s*$",
                             text, re.M | re.DOTALL):
        name = expand(block.group(1))
        if requested is not None and name not in requested:
            continue
        begin = block.start(3)
        body = block.group(3)
        sections = _sections(body)

        ports = []
        for entry in sections.get("CONN", []):
            fields = entry.split()
            if fields[0] in ("*P", "*I") and len(fields) >= 2:
                ports.append(fields[1])
        if not ports:
            raise SpefSpiceError(f"{name}: SPEF net has no *CONN terminal to become a port")
        summary = NetSummary(name=name)
        summaries[name] = summary
        for raw in ports:
            identifier = node(name, raw, f"{name} *CONN")
            if identifier not in summary.ports:
                summary.ports.append(identifier)

        for entry in sections.get("RES", []):
            fields = entry.split()
            if len(fields) != 4:
                raise SpefSpiceError(f"{name}: unsupported *RES entry {entry!r}")
            left = node(name, fields[1], f"{name} *RES")
            right = node(name, fields[2], f"{name} *RES")
            if left == right:
                raise SpefSpiceError(f"{name}: resistor with identical nodes {left}")
            value = _value(fields[3], units["R"], name)
            resistors.append((left, right, value, name))
            summary.resistors += 1
            summary.total_resistance_ohm += value

        for entry in sections.get("CAP", []):
            fields = entry.split()
            if len(fields) == 3:
                left = node(name, fields[1], f"{name} *CAP")
                value = _value(fields[2], units["C"], name)
                if (left, None, value) in seen_passive:
                    summary.capacitors += 1
                    summary.total_capacitance_f += value
                    continue
                seen_passive.add((left, None, value))
                capacitors.append((left, None, value, name))
                summary.capacitors += 1
                summary.total_capacitance_f += value
            elif len(fields) == 4:
                left = node(name, fields[1], f"{name} *CAP")
                value = _value(fields[3], units["C"], name)
                expanded_right = expand(fields[2])
                key = (frozenset((expand(fields[1]), expanded_right)), value)
                previous_net = seen_coupling.get(key)
                if previous_net is not None:
                    # the same capacitor written twice (some writers do it per net)
                    duplicates.append({"net": name, "also_reported_by": previous_net,
                                       "far_node": expanded_right, "farads": value})
                    continue
                seen_coupling[key] = name
                right_net = owning_net(expanded_right)
                internal = right_net is None or right_net == name
                if internal or requested is None or right_net in requested:
                    # The far node is already net-qualified in the SPEF
                    # ("aggressor:n2"); strip that prefix, otherwise the global
                    # name would carry the net twice and silently create a
                    # second, unconnected node.
                    owner = right_net or name
                    local = (expanded_right[len(owner) + 1:]
                             if expanded_right.startswith(owner + delimiter) else expanded_right)
                    right = node(owner, local, f"{name} *CAP")
                    if (left, right, value) in seen_passive or (right, left, value) in seen_passive:
                        continue
                    seen_passive.add((left, right, value))
                    capacitors.append((left, right, value, name))
                    if not internal:
                        coupling_exact.append({"net": name, "node": left,
                                               "far_net": right_net, "far_node": right,
                                               "farads": value})
                else:
                    if (left, foreign_node, value) in seen_passive:
                        continue
                    seen_passive.add((left, foreign_node, value))
                    capacitors.append((left, foreign_node, value, name))
                    coupling_folded.append({"net": name, "node": left,
                                            "far_net": right_net,
                                            "far_node": expanded_right, "farads": value})
                summary.capacitors += 1
                summary.total_capacitance_f += value
            else:
                raise SpefSpiceError(f"{name}: unsupported *CAP entry {entry!r}")
        del begin

    if not summaries:
        raise SpefSpiceError("no SPEF net was selected for lowering")

    # Several capacitors on the same pair are real parallel capacitance; report
    # them so a reviewer can see it was intended and not double counted.
    pairs = {}
    for left, right, value, net in capacitors:
        pairs.setdefault(frozenset((left, right or foreign_node)), []).append(
            {"net": net, "farads": value})
    for pair, entries in pairs.items():
        if len(entries) > 1:
            parallel.append({"nodes": sorted(pair), "capacitors": entries})

    ports = [port for summary in summaries.values() for port in summary.ports]
    for summary in summaries.values():
        unreferenced = [
            port for port in summary.ports
            if not any(port in (left, right) for left, right, _, _ in resistors)
            and not any(port == left for left, _, _, _ in capacitors)
        ]
        if unreferenced:
            raise SpefSpiceError(
                f"{summary.name}: port(s) {unreferenced} are not part of the lowered RC network")

    lines = [f"* lowered from {spef}", f"* one scope: cross-net coupling is a real capacitor",
             f".subckt {subckt} {' '.join(ports)}"]
    for index, (left, right, value, _) in enumerate(resistors, start=1):
        lines.append(f"R{index} {left} {right} {value:.6e}")
    for index, (left, right, value, _) in enumerate(capacitors, start=1):
        lines.append(f"C{index} {left} {right or foreign_node} {value:.6e}")
    lines.append(".ends")
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return {
        "spef": str(spef),
        "sha256": hashlib.sha256(spef.read_bytes()).hexdigest(),
        "output": str(output),
        "subckt": subckt,
        "units": units,
        "ground": ground,
        "foreign_ground": foreign_node,
        "ports": ports,
        "nodes": len(nodes),
        "renamed_nodes": renamed,
        "nets": {name: {"ports": summary.ports,
                        "resistors": summary.resistors,
                        "capacitors": summary.capacitors,
                        "total_resistance_ohm": summary.total_resistance_ohm,
                        "total_capacitance_f": summary.total_capacitance_f}
                 for name, summary in summaries.items()},
        "coupling_exact": coupling_exact,
        "coupling_folded_to_ground": coupling_folded,
        "coupling_duplicates_dropped": duplicates,
        "parallel_capacitors": parallel,
        "excluded_instances": sorted(excluded),
    }


def _sections(body):
    sections, current = {}, None
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("*"):
            head = stripped.split(None, 1)[0][1:].upper()
            if head in ("CONN", "CAP", "RES", "INDUC", "POWER", "GROUND"):
                current = head
                sections.setdefault(current, [])
            elif current == "CONN" and head in ("P", "I", "C", "N"):
                sections["CONN"].append(stripped)
            continue
        if current is not None:
            sections[current].append(stripped)
    return sections


def _units(text):
    units = {}
    for kind in ("R", "C"):
        match = re.search(rf"^\*{kind}_UNIT\s+(\S+)\s+(\S+)\s*$", text, re.MULTILINE)
        if not match:
            raise SpefSpiceError(f"SPEF is missing *{kind}_UNIT")
        scale, unit = match.group(1), match.group(2).upper()
        table = _RESISTANCE_SCALE if kind == "R" else _CAPACITANCE_SCALE
        if unit not in table:
            raise SpefSpiceError(f"unsupported *{kind}_UNIT unit {unit!r}")
        units[kind] = float(scale) * table[unit]
    return units


def _delimiter(text):
    match = re.search(r"^\*DELIMITER\s+(\S+)", text, re.MULTILINE)
    return match.group(1) if match else ":"


def _name_map(text):
    mapping, section = {}, False
    for line in text.splitlines():
        if line.strip() == "*NAME_MAP":
            section = True
            continue
        if section:
            entry = re.match(r"\s*(\*\d+)\s+(\S+)\s*$", line)
            if entry:
                mapping[entry.group(1)] = entry.group(2)
            elif line.strip() and not line.lstrip().startswith("//"):
                section = False
    return mapping


def _value(text, scale, net):
    try:
        value = float(text) * scale
    except ValueError:
        raise SpefSpiceError(f"{net}: invalid extracted value {text!r}") from None
    if value != value or value in (float("inf"), float("-inf")):
        raise SpefSpiceError(f"{net}: nonfinite extracted value")
    if value <= 0:
        raise SpefSpiceError(
            f"{net}: non-positive extracted value {text!r}; a negative or zero R/C "
            f"cannot come from a physical network and usually means a mis-parsed table")
    return value


def _sanitize(name):
    """A SPICE-safe node/port name that stays traceable to the SPEF name."""
    return re.sub(r"[^A-Za-z0-9_.]", "_", name)
