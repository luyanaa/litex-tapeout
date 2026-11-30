"""DC nodal analysis (EMIR) over an analog topology, and its SPICE netlist.

The ERC rules in ``analog_erc.py`` used to price a net by summing every metal
segment and every via.  That is wrong in two ways that cancel out on a simple
chain and are badly wrong on a real supply:

* a **series** via stack carries the full current in every via; only vias at the
  *same location* share it,
* summing segment resistances does not give the voltage at a consumer, because a
  branch divides current.

So the network is solved instead: ``G V = I`` with one node per
``(x, y, layer)`` point, one resistor per segment (sheet resistance times
length/width) and one per via (LEF resistance), a declared current injected at
the source endpoint and extracted at the sink endpoints.  Per-edge currents,
per-node voltages, the worst IR drop and the ground-return current all come out
of the same solution, and the same network is emitted as SPICE so the ERC and
the simulator cannot drift apart.

Refusing to guess: without a sheet resistance per layer, without a declared
current, or with a graph that is not connected, the analysis returns
``unproven`` with the reason instead of a number.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

__all__ = [
    "EmirError",
    "Edge",
    "Network",
    "Solution",
    "build_network",
    "solve",
]


class EmirError(ValueError):
    """The network cannot be solved as declared."""


@dataclass(frozen=True)
class Edge:
    """One resistive element between two nodes."""

    a: tuple
    b: tuple
    ohms: float
    kind: str          # "metal" | "via"
    layer: str
    index: int
    vias_at_location: int = 1   # parallel vias at this point (1 for a metal edge)


@dataclass
class Network:
    name: str
    nodes: list = field(default_factory=list)
    edges: list = field(default_factory=list)
    source: tuple | None = None
    sinks: list = field(default_factory=list)
    current_a: float | None = None
    problems: list = field(default_factory=list)

    def is_solvable(self):
        return not self.problems and self.source is not None and self.sinks and self.current_a


@dataclass
class Solution:
    voltages: dict
    edge_currents: list      # [(Edge, amps)]
    worst_sink_drop_v: float
    worst_sink: tuple
    total_current_a: float
    return_current_a: float

    def via_currents(self):
        """Current per via location: parallel vias share, series vias do not.

        Returns ``[{"layer", "at", "amps", "per_via_amps", "vias"}]``.
        """
        grouped = {}
        for edge, amps in self.edge_currents:
            if edge.kind != "via":
                continue
            key = (edge.layer, edge.a if edge.a[2] == edge.layer else edge.b)
            grouped.setdefault(key, {"node": key[1], "layer": edge.layer,
                                     "amps": abs(amps), "vias": edge.vias_at_location})
        return [
            {"layer": entry["layer"], "node": entry["node"], "amps": entry["amps"],
             "vias": entry["vias"], "per_via_amps": entry["amps"] / max(entry["vias"], 1)}
            for entry in grouped.values()
        ]


def _layer_of_via(name, layer_order):
    """``Via1`` connects the first two routing layers, ``Via2`` the next two."""
    match = re.search(r"(\d+)", name)
    if not match or not layer_order:
        return None
    index = int(match.group(1))
    if 1 <= index < len(layer_order):
        return layer_order[index - 1], layer_order[index]
    return None


def build_network(topology, intent, tech_facts, *, declared_sheet=None):
    """Turn a parsed topology into a resistive network, or explain why not."""
    name = getattr(topology, "net_name", "net")
    network = Network(name=name, current_a=intent.get("current_a"))
    sheet = dict(declared_sheet or intent.get("sheet_resistance_ohm") or {})
    if not sheet:
        network.problems.append("no sheet resistance declared for any layer")
    layer_order = list((tech_facts or {}).get("layer_order") or [])
    if not layer_order:
        # Infer the stack from the route itself: the segments are listed in the
        # order the net visits them, which is what Via1/Via2 numbering refers to.
        for segment in topology.segments:
            if segment.layer not in layer_order:
                layer_order.append(segment.layer)
    layer_ohms = ((tech_facts or {}).get("layers") or {})
    via_ohms = ((tech_facts or {}).get("vias") or {})
    cut_ohms = ((tech_facts or {}).get("cuts") or {})

    nodes = set()

    def add_node(point, layer):
        identifier = (point[0], point[1], layer)
        nodes.add(identifier)
        return identifier

    for segment in topology.segments:
        first, last = segment.ends()
        a = add_node(first, segment.layer)
        b = add_node(last, segment.layer)
        per_square = sheet.get(segment.layer)
        if per_square is None:
            network.problems.append(f"no sheet resistance for {segment.layer}")
            continue
        length_um = segment.length / 1000.0
        width_um = segment.width / 1000.0
        if width_um <= 0:
            network.problems.append(
                f"{name}: segment {segment.index} has no width, so it has no resistance")
            continue
        network.edges.append(Edge(a=a, b=b, ohms=per_square * length_um / width_um,
                                  kind="metal", layer=segment.layer,
                                  index=segment.index))

    locations = {}
    for via in topology.vias:
        locations.setdefault(tuple(via.at), []).append(via)
    for point, vias in locations.items():
        first = vias[0]
        layers = _layer_of_via(first.name, layer_order)
        if layers is None:
            network.problems.append(
                f"{name}: cannot map via {first.name} onto two routing layers")
            continue
        resistance = (via_ohms.get(first.name) or {}).get("resistance")
        if resistance is None:
            for cut in sorted(cut_ohms, key=len, reverse=True):
                if first.name.startswith(cut):
                    resistance = (cut_ohms[cut] or {}).get("resistance")
                    break
        if resistance is None:
            network.problems.append(f"{name}: no via resistance for {first.name}")
            continue
        a = add_node(point, layers[0])
        b = add_node(point, layers[1])
        network.edges.append(Edge(a=a, b=b, ohms=resistance, kind="via",
                                  layer=first.name, index=first.index,
                                  vias_at_location=len(vias)))

    network.nodes = sorted(nodes)

    # Endpoints: the source injects, the iterms extract.
    def endpoint_node(endpoint):
        point = endpoint.at
        candidates = [node for node in network.nodes
                      if node[0] == point[0] and node[1] == point[1]]
        preferred = [node for node in candidates if node[2] == endpoint.layer]
        chosen = (preferred or candidates)
        return chosen[0] if chosen else None

    bterms = [e for e in topology.endpoints if e.kind == "bterm"]
    iterms = [e for e in topology.endpoints if e.kind == "iterm"]
    if bterms:
        network.source = endpoint_node(bterms[0])
    network.sinks = [node for node in (endpoint_node(e) for e in iterms) if node]
    if network.source is None:
        network.problems.append("no top-level port to inject current at")
    if not network.sinks:
        network.problems.append("no macro terminal to extract current at")
    if network.current_a is None:
        network.problems.append("no current declared, so there is nothing to solve")
    return network


def solve(network):
    """Solve ``G V = I``; raises when the network is not solvable as declared."""
    if not network.is_solvable():
        raise EmirError(
            f"{network.name}: cannot solve: " + "; ".join(network.problems or ["incomplete"]))

    index = {node: position for position, node in enumerate(network.nodes)}
    size = len(network.nodes)
    conductance = [[0.0] * size for _ in range(size)]
    injection = [0.0] * size

    for edge in network.edges:
        if edge.ohms <= 0:
            raise EmirError(f"{network.name}: edge {edge.index} has no resistance")
        g = 1.0 / edge.ohms
        i, j = index[edge.a], index[edge.b]
        conductance[i][i] += g
        conductance[j][j] += g
        conductance[i][j] -= g
        conductance[j][i] -= g

    source = index[network.source]
    sinks = [index[node] for node in network.sinks]
    current = network.current_a
    injection[source] += current
    for sink in sinks:
        injection[sink] -= current / len(sinks)

    # Ground the source, solve the reduced system, then shift the source to 0 V.
    keep = [position for position in range(size) if position != source]
    matrix = [[conductance[row][column] for column in keep] for row in keep]
    rhs = [injection[row] for row in keep]
    solution = _gauss(matrix, rhs, network.name)
    voltages = {network.nodes[source]: 0.0}
    for position, value in zip(keep, solution):
        voltages[network.nodes[position]] = value

    edge_currents = []
    for edge in network.edges:
        drop = voltages[edge.a] - voltages[edge.b]
        edge_currents.append((edge, drop / edge.ohms))

    drops = {network.nodes[position]: -voltages[network.nodes[position]] for position in sinks}
    worst = max(drops.values()) if drops else 0.0
    worst_node = max(drops, key=drops.get) if drops else None
    return Solution(voltages=voltages, edge_currents=edge_currents,
                    worst_sink_drop_v=worst, worst_sink=worst_node,
                    total_current_a=current,
                    return_current_a=abs(sum(amps for edge, amps in edge_currents
                                             if edge.kind == "metal")))


def _gauss(matrix, rhs, name):
    size = len(rhs)
    for column in range(size):
        pivot = max(range(column, size), key=lambda row: abs(matrix[row][column]))
        if abs(matrix[pivot][column]) < 1e-18:
            raise EmirError(f"{name}: the network is not connected (singular at {column})")
        matrix[column], matrix[pivot] = matrix[pivot], matrix[column]
        rhs[column], rhs[pivot] = rhs[pivot], rhs[column]
        for row in range(column + 1, size):
            factor = matrix[row][column] / matrix[column][column]
            if factor == 0.0:
                continue
            for k in range(column, size):
                matrix[row][k] -= factor * matrix[column][k]
            rhs[row] -= factor * rhs[column]
    solution = [0.0] * size
    for row in range(size - 1, -1, -1):
        total = rhs[row] - sum(matrix[row][k] * solution[k] for k in range(row + 1, size))
        solution[row] = total / matrix[row][row]
    return solution


def spice_netlist(network, solution=None, *, title=None):
    """Emit the solved network as a flat SPICE fragment.

    Flat, not a subcircuit: the caller drives it with its own sources, and the
    node names are the ones this module uses, so a mismatch between the ERC
    network and the simulated network is impossible by construction.
    """
    solution = solution or solve(network)
    labels = {}
    for position, node in enumerate(network.nodes):
        labels[node] = "src" if node == network.source else f"n{position}"
    lines = [f"* EMIR network for {network.name}" + (f" ({title})" if title else "")]
    for index, (edge, amps) in enumerate(solution.edge_currents, start=1):
        # ngspice does not accept a trailing comment on an element line
        lines.append(f"* Re{index}: {edge.kind} {edge.layer} {abs(amps) * 1000:.4f} mA")
        lines.append(f"Re{index} {labels[edge.a]} {labels[edge.b]} {edge.ohms:.6e}")
    lines.append(f"* injection {solution.total_current_a * 1000:.4f} mA at src")
    for sink in network.sinks:
        lines.append(f"* sink {labels[sink]} at {solution.voltages[sink]:.6e} V")
    return lines
