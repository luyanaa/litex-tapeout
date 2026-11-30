"""Lower a real SPEF interconnect network into a SPICE subcircuit.

``boundary.py`` already selects the boundary SPEF and proves that the extracted
R/C network connects the actual terminals.  That file is still not something a
simulator can use: it is SPEF.  This module converts it without throwing the
topology away -- total R and total C are not enough, because the point of using
extracted parasitics is to keep *which* node couples to *which* node (reference
kickback, RC delay, and coupling into the reference all depend on it).

What is handled explicitly:

* units (``*R_UNIT``/``*C_UNIT``, ``1 OHM``/``1 KOHM``, ``1 PF``/``1 FF``),
* ``*NAME_MAP`` indirection and the ``*DELIMITER`` in terminal names,
* ground capacitors (one node) versus coupling capacitors (two nodes),
* coupling to a node of another *lowered* net (kept exact, one node per net),
* coupling to a net that is not part of the simulation (folded onto the ground
  node and counted in the report, never silently dropped),
* duplicate coupling entries, which some writers emit once per net,
* macro-internal device PEX, which is *not* part of this network: the caller
  passes ``exclude_instances`` and the report states what was excluded so the
  same capacitance is not counted twice.

The output is one ``.subckt`` per net, with the terminals as ports, so it can be
combined with per-macro PEX netlists and driven from a testbench.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

_RESISTANCE_SCALE = {"OHM": 1.0, "KOHM": 1e3, "MOHM": 1e6, "MEGAOHM": 1e6}
_CAPACITANCE_SCALE = {"PF": 1e-12, "FF": 1e-15, "NF": 1e-9, "UF": 1e-6}


class SpefSpiceError(ValueError):
    """The SPEF cannot be lowered into a faithful SPICE network."""


@dataclass
class NetNetwork:
    """One lowered net: namespaced nodes, resistors and capacitors."""

    name: str
    subckt: str
    ports: list = field(default_factory=list)
    resistors: list = field(default_factory=list)   # (node_a, node_b, value_ohm)
    capacitors: list = field(default_factory=list)  # (node_a, node_b|None, farads)
    nodes: set = field(default_factory=set)

    def to_spice(self, ground):
        def resistor_name(index):
            return f"R{index}"

        def capacitor_name(index):
            return f"C{index}"

        lines = [f".subckt {self.subckt} {' '.join(self.ports)}"]
        for index, (left, right, value) in enumerate(self.resistors, start=1):
            lines.append(f"{resistor_name(index)} {left} {right} {value:.6e}")
        for index, (left, right, value) in enumerate(self.capacitors, start=1):
            if right is None:
                lines.append(f"{capacitor_name(index)} {left} {ground} {value:.6e}")
            else:
                lines.append(f"{capacitor_name(index)} {left} {right} {value:.6e}")
        lines.append(".ends")
        return lines

    def total_resistance(self):
        return sum(value for _, _, value in self.resistors)

    def total_capacitance(self):
        # A coupling capacitor is written once per pair; count it once.
        seen = set()
        total = 0.0
        for left, right, value in self.capacitors:
            key = (frozenset((left, right or "")), value)
            if key in seen:
                continue
            seen.add(key)
            total += value
        return total


def lower(spef, output, *, nets=None, ground="0", subckt_prefix="", foreign_ground=None,
          exclude_instances=()):
    """Convert a boundary SPEF into SPICE subcircuits and a JSON-ready report.

    ``nets`` restricts the lowering to those SPEF nets (``None`` lowers all of
    them).  ``foreign_ground`` overrides the node used for coupling capacitors
    whose far end belongs to a net that is not lowered; by default that node is
    the declared ``ground``.
    """
    spef = Path(spef)
    text = spef.read_text(encoding="utf-8")
    units = _units(text)
    delimiter = _delimiter(text)
    name_map = _name_map(text)
    ground_node = ground if foreign_ground is None else foreign_ground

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
    # Every net declared in the file, so a coupling node can be attributed to
    # the net that owns it instead of guessing from the delimiter.
    declared = sorted({expand(match.group(1))
                       for match in re.finditer(r"^\*D_NET\s+(\S+)", text, re.MULTILINE)},
                      key=len, reverse=True)

    def owning_net(expanded):
        for candidate in declared:
            if expanded == candidate or expanded.startswith(candidate + delimiter):
                return candidate
        return None

    networks = {}
    coupling_folded = []
    coupling_exact = []
    coupling_duplicates = []
    seen_coupling = set()
    for block in re.finditer(r"^\*D_NET\s+(\S+)\s+(\S+)[^\n]*\n(.*?)^\*END\s*$",
                             text, re.M | re.DOTALL):
        name = expand(block.group(1))
        if requested is not None and name not in requested:
            continue
        body = block.group(3)
        # SPEF net bodies are line-oriented sections; only the section header
        # starts with '*', the entries are "index value..." lines.
        sections = {}
        current = None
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
                    # "*P" / "*I" / "*C" / "*N" are *CONN entries, not sections.
                    sections["CONN"].append(stripped)
                continue
            if current is not None:
                sections[current].append(stripped)

        ports = []
        for entry in sections.get("CONN", []):
            fields = entry.split()
            if fields[0] in ("*P", "*I") and len(fields) >= 2:
                identifier = _sanitize(expand(fields[1]))
                if identifier not in ports:
                    ports.append(identifier)
        if not ports:
            raise SpefSpiceError(f"{name}: SPEF net has no *CONN terminal to become a port")
        subckt = f"{subckt_prefix}{_sanitize(name)}"
        network = NetNetwork(name=name, subckt=subckt, ports=ports)
        for port in ports:
            network.nodes.add(port)

        def node(raw, owner):
            expanded = expand(raw)
            identifier = _sanitize(expanded)
            if any(expanded == prefix or expanded.startswith(prefix + delimiter)
                   for prefix in excluded):
                raise SpefSpiceError(
                    f"{owner}: node {expanded} belongs to excluded instance(s) {sorted(excluded)}; "
                    f"macro-internal PEX must not be lowered twice"
                )
            network.nodes.add(identifier)
            return identifier

        for entry in sections.get("RES", []):
            fields = entry.split()
            if len(fields) != 4:
                raise SpefSpiceError(f"{name}: unsupported *RES entry {entry!r}")
            left = node(fields[1], f"{name} *RES")
            right = node(fields[2], f"{name} *RES")
            if left == right:
                raise SpefSpiceError(f"{name}: resistor with identical nodes {left}")
            network.resistors.append((left, right, _value(fields[3], units["R"], name)))

        for entry in sections.get("CAP", []):
            fields = entry.split()
            if len(fields) == 3:
                left = node(fields[1], f"{name} *CAP")
                network.capacitors.append((left, None, _value(fields[2], units["C"], name)))
            elif len(fields) == 4:
                left = node(fields[1], f"{name} *CAP")
                value = _value(fields[3], units["C"], name)
                expanded_right = expand(fields[2])
                key = (frozenset((expand(fields[1]), expanded_right)), value)
                # Some writers emit the same coupling once per net.
                if key in seen_coupling:
                    coupling_duplicates.append(name)
                    continue
                seen_coupling.add(key)
                right_net = owning_net(expanded_right)
                # A far node that belongs to no declared net is an internal node
                # of this same net: keep it, it is real topology and not coupling.
                internal = right_net is None or right_net == name
                if internal or requested is None or right_net in requested:
                    right = _sanitize(expanded_right)
                    network.nodes.add(right)
                    network.capacitors.append((left, right, value))
                    if not internal:
                        coupling_exact.append(name)
                else:
                    network.capacitors.append((left, None, value))
                    coupling_folded.append((name, left, expanded_right))
            else:
                raise SpefSpiceError(f"{name}: unsupported *CAP entry {entry!r}")

        if not network.resistors and not network.capacitors:
            raise SpefSpiceError(f"{name}: SPEF net has no RC to lower")
        networks[name] = network

    if not networks:
        raise SpefSpiceError("no SPEF net was selected for lowering")

    lines = ["* lowered from " + str(spef)]
    for name in networks:
        lines.extend(networks[name].to_spice(ground))
        lines.append("")
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")

    for name, network in networks.items():
        unreferenced = [
            port for port in network.ports
            if not any(port in (left, right) for left, right, _ in network.resistors)
            and not any(port == left for left, _, _ in network.capacitors)
        ]
        if unreferenced:
            raise SpefSpiceError(
                f"{name}: port(s) {unreferenced} are not part of the lowered RC network"
            )

    return {
        "spef": str(spef),
        "sha256": hashlib.sha256(spef.read_bytes()).hexdigest(),
        "output": str(output),
        "units": units,
        "ground": ground,
        "nets": {
            name: {
                "subckt": network.subckt,
                "ports": list(network.ports),
                "nodes": len(network.nodes),
                "resistors": len(network.resistors),
                "capacitors": len(network.capacitors),
                "total_resistance_ohm": network.total_resistance(),
                "total_capacitance_f": network.total_capacitance(),
            }
            for name, network in networks.items()
        },
        # Anything the conversion had to fold is reported, not hidden.
        "coupling_exact_nets": sorted(set(coupling_exact)),
        "coupling_folded_to_ground": [
            {"net": name, "node": node, "far_node": far}
            for name, node, far in coupling_folded
        ],
        "coupling_duplicates_dropped": sorted(set(coupling_duplicates)),
        "ground_node": ground_node,
        "excluded_instances": sorted(excluded),
    }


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
    mapping = {}
    section = False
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
        value = float(text)
    except ValueError:
        raise SpefSpiceError(f"{net}: invalid extracted value {text!r}") from None
    value *= scale
    if value != value or value in (float("inf"), float("-inf")):
        raise SpefSpiceError(f"{net}: nonfinite extracted value")
    return value


def _sanitize(name):
    """A SPICE-safe node/port name that stays traceable to the SPEF name."""
    return re.sub(r"[^A-Za-z0-9_.]", "_", name)
