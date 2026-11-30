"""Multi-endpoint topology model for explicit (fixed) analog routes.

The first generation of the fixed-route contract could describe exactly one
thing::

    Macro ITerm  --metals/vias-->  Top-level BTerm

That is enough for BGP ``vref`` -> pad, and it is not enough for anything that
comes next.  A real analog net is a *tree*: one reference source drives several
consumers (ADC, LDO, comparator), some of them off-chip through their own
landings, and the sensitive ones may need a shield.  Validating "exactly one
ITerm and exactly one BTerm" per net forces every new analog IP to change the
routing engine, so the abstraction is upgraded here to the three things that
actually characterise such a net:

1. **An expected endpoint set** -- any number of macro ITerms and top-level
   BTerms (or none), each with the layer and point where the route must land.
2. **A connected metal/via graph** -- segments joined by coincident points on
   one layer (a same-layer T-junction, i.e. a branch) or by a declared via
   between two layers.  The graph must be a single connected component, with no
   dangling segment ends and no unused vias.
3. **Electrical constraints** -- per-layer minimum width, a length budget, a
   resistance budget from an explicit sheet resistance, symmetry with a paired
   net, and an optional shield net.

Everything here is pure Python on DBU integers, so the model can be validated
before any database exists, and the ODB layer only has to confirm that what it
finds in the design still matches the model.

Backward compatibility: a route with no ``endpoints`` key keeps the original
meaning -- the single bound macro ITerm plus the single declared port are the
endpoint set -- so existing contracts (and their evidence) are unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass

#: Route fields accepted by the current schema.
ROUTE_FIELDS = {"segments", "vias", "ports", "endpoints", "constraints"}
#: Constraint fields accepted by the current schema.
CONSTRAINT_FIELDS = {
    "min_width",
    "max_length_um",
    "max_resistance_ohm",
    "sheet_resistance_ohm",
    "symmetrical_with",
    "symmetry_tolerance_um",
    "shield",
}
_ENDPOINT_KINDS = {"iterm", "bterm"}


class AnalogTopologyError(ValueError):
    """A fixed-route contract that cannot describe an actual analog net."""


@dataclass(frozen=True)
class Endpoint:
    """One terminal the route must reach, in DBU."""

    kind: str        # "iterm" or "bterm"
    name: str        # "u_bandgap:vref" or "vref"
    layer: str
    at: tuple


@dataclass(frozen=True)
class Segment:
    """One orthogonal polyline on a single layer, in DBU."""

    index: int
    layer: str
    width: int
    points: tuple

    def contains(self, point):
        """True when ``point`` lies on this polyline (endpoints included)."""
        for first, second in zip(self.points, self.points[1:]):
            if first[0] == second[0] == point[0]:
                if min(first[1], second[1]) <= point[1] <= max(first[1], second[1]):
                    return True
            elif first[1] == second[1] == point[1]:
                if min(first[0], second[0]) <= point[0] <= max(first[0], second[0]):
                    return True
        return len(self.points) == 1 and self.points[0] == point

    def ends(self):
        return (self.points[0], self.points[-1])

    @property
    def length(self):
        total = 0
        for first, second in zip(self.points, self.points[1:]):
            total += abs(second[0] - first[0]) + abs(second[1] - first[1])
        return total


@dataclass(frozen=True)
class Via:
    """One declared via: a name and the DBU point where it joins two layers."""

    index: int
    name: str
    at: tuple


class AnalogTopology:
    """Endpoint set + connected metal/via graph + electrical constraints."""

    def __init__(self, net_name, segments, vias, ports, endpoints, constraints, *, declared_endpoints):
        self.net_name = net_name
        self.segments = tuple(segments)
        self.vias = tuple(vias)
        self.ports = dict(ports)          # BTerm name -> {"layer", "rect" (DBU)}
        self.endpoints = tuple(endpoints)
        self.constraints = dict(constraints)
        self.declared_endpoints = declared_endpoints

    # -- queries ---------------------------------------------------------

    def endpoint_set(self):
        return frozenset((endpoint.kind, endpoint.name) for endpoint in self.endpoints)

    def iterm_endpoints(self):
        return tuple(e for e in self.endpoints if e.kind == "iterm")

    def bterm_endpoints(self):
        return tuple(e for e in self.endpoints if e.kind == "bterm")

    def length(self):
        return sum(segment.length for segment in self.segments)

    def resistance(self):
        """Estimated DC resistance in ohms from the declared sheet resistance."""
        sheet = self.constraints.get("sheet_resistance_ohm")
        if not sheet:
            return None
        total = 0.0
        for segment in self.segments:
            per_square = sheet.get(segment.layer)
            if per_square is None:
                raise AnalogTopologyError(
                    f"{self.net_name}: constraints.sheet_resistance_ohm has no entry for "
                    f"segment layer {segment.layer!r}"
                )
            if segment.width <= 0:
                raise AnalogTopologyError(f"{self.net_name}: segment width must be positive")
            total += per_square * segment.length / segment.width
        return total

    def width_profile(self):
        return tuple((segment.layer, segment.width) for segment in self.segments)

    # -- graph -----------------------------------------------------------

    def _segment_layers_at(self, point):
        return {segment.layer for segment in self.segments if segment.contains(point)}

    def _vias_at(self, point):
        return [via for via in self.vias if via.at == point]

    def check_graph(self):
        """Prove the declared geometry is one connected, fully terminated graph."""
        if not self.segments:
            raise AnalogTopologyError(f"{self.net_name}: route declares no segments")

        # 0. Every edge must be orthogonal: a fixed route is Manhattan metal.
        for segment in self.segments:
            for first, second in zip(segment.points, segment.points[1:]):
                if first[0] != second[0] and first[1] != second[1]:
                    raise AnalogTopologyError(
                        f"{self.net_name}: segment {segment.index} edge {first}->{second} is not "
                        f"orthogonal"
                    )

        # 1. Every segment end must be terminated: an endpoint landing, a via, or
        #    a coincident point of another segment on the same layer.
        for segment in self.segments:
            for point in segment.ends():
                others = [other for other in self.segments
                          if other.index != segment.index and other.contains(point)]
                same_layer = [other for other in others if other.layer == segment.layer]
                endpoint = [e for e in self.endpoints if e.at == point and e.layer == segment.layer]
                port = self._port_at(point, segment.layer)
                via = [v for v in self._vias_at(point)
                       if segment.layer in self._via_layers(v)]
                if same_layer or endpoint or port or via:
                    continue
                crossing = sorted({other.layer for other in others} - {segment.layer})
                if crossing:
                    raise AnalogTopologyError(
                        f"{self.net_name}: segment {segment.index} meets {crossing} at {point} "
                        f"without a via"
                    )
                raise AnalogTopologyError(
                    f"{self.net_name}: segment {segment.index} has a dangling end at {point} "
                    f"on {segment.layer}"
                )

        # 2. Declared vias must join exactly the two layers of the segments that
        #    meet at that point, and must not be unused.
        for via in self.vias:
            layers = self._segment_layers_at(via.at)
            if len(layers) < 2:
                raise AnalogTopologyError(
                    f"{self.net_name}: via {via.name} at {via.at} joins "
                    f"{sorted(layers) or 'no segments'}, so it is unused or ineffective"
                )
            if len(self._vias_at(via.at)) > 1:
                raise AnalogTopologyError(
                    f"{self.net_name}: multiple vias at {via.at}; one connection per junction"
                )

        # 3. Build the connection graph and require a single component.
        parent = list(range(len(self.segments)))

        def find(index):
            while parent[index] != index:
                parent[index] = parent[parent[index]]
                index = parent[index]
            return index

        def union(left, right):
            left, right = find(left), find(right)
            if left != right:
                parent[right] = left

        for first in self.segments:
            for second in self.segments:
                if second.index <= first.index:
                    continue
                shared = [point for point in first.ends() if second.contains(point)]
                if shared:
                    if first.layer == second.layer:
                        union(first.index, second.index)
                    elif self._vias_at(shared[0]):
                        union(first.index, second.index)
                    else:
                        raise AnalogTopologyError(
                            f"{self.net_name}: segments {first.index} and {second.index} meet at "
                            f"{shared[0]} across {first.layer}/{second.layer} without a via"
                        )
                elif first.layer == second.layer:
                    # A branch may also touch the interior of another segment.
                    if any(second.contains(point) for point in first.ends()) or any(
                        first.contains(point) for point in second.ends()
                    ):
                        union(first.index, second.index)
        roots = {find(segment.index) for segment in self.segments}
        if len(roots) != 1:
            raise AnalogTopologyError(
                f"{self.net_name}: route graph is split into {len(roots)} disconnected components"
            )

        # 4. Every endpoint must be anchored on the graph, and every declared
        #    BTerm endpoint must land inside its port rectangle.
        for endpoint in self.endpoints:
            if endpoint.kind == "bterm":
                port = self.ports.get(endpoint.name)
                if port is None:
                    raise AnalogTopologyError(
                        f"{self.net_name}: endpoint {endpoint.name} has no routing.ports entry"
                    )
                if port["layer"] != endpoint.layer:
                    raise AnalogTopologyError(
                        f"{self.net_name}: endpoint {endpoint.name} is on {endpoint.layer} "
                        f"but its port is on {port['layer']}"
                    )
                if not _point_in_rect(endpoint.at, port["rect"]):
                    raise AnalogTopologyError(
                        f"{self.net_name}: endpoint {endpoint.name} at {endpoint.at} is outside "
                        f"its declared port rectangle"
                    )
            anchored = any(
                segment.layer == endpoint.layer and segment.contains(endpoint.at)
                for segment in self.segments
            )
            if not anchored:
                raise AnalogTopologyError(
                    f"{self.net_name}: endpoint {endpoint.kind} {endpoint.name} at "
                    f"{endpoint.at} is not on a {endpoint.layer} segment"
                )
        return True

    def _via_layers(self, via):
        """Layers a via bridges, derived from the segments meeting at it."""
        return self._segment_layers_at(via.at)

    def _port_at(self, point, layer):
        for name, port in self.ports.items():
            if port["layer"] == layer and _point_in_rect(point, port["rect"]):
                return name
        return None

    # -- electrical ------------------------------------------------------

    def check_electrical(self, other_topologies=None):
        """Enforce the declared electrical constraints (widths, budget, shield)."""
        constraints = self.constraints
        min_width = constraints.get("min_width") or {}
        if not isinstance(min_width, dict):
            raise AnalogTopologyError(f"{self.net_name}: constraints.min_width must be a mapping")
        for segment in self.segments:
            floor = min_width.get(segment.layer)
            if floor is not None and segment.width < floor:
                raise AnalogTopologyError(
                    f"{self.net_name}: segment {segment.index} width {segment.width} DBU is below "
                    f"the {segment.layer} minimum {floor} DBU"
                )
        max_length = constraints.get("max_length_um")
        if max_length is not None:
            # Distances in the contract are declared in the same unit as the
            # coordinates (microns) and are converted to DBU by :func:`parse`.
            if self.length() > max_length:
                raise AnalogTopologyError(
                    f"{self.net_name}: route length {self.length()} DBU exceeds the "
                    f"declared budget {max_length} DBU"
                )
        resistance = self.resistance()
        max_resistance = constraints.get("max_resistance_ohm")
        if max_resistance is not None:
            if resistance is None:
                raise AnalogTopologyError(
                    f"{self.net_name}: constraints.max_resistance_ohm requires "
                    f"constraints.sheet_resistance_ohm"
                )
            if resistance > max_resistance:
                raise AnalogTopologyError(
                    f"{self.net_name}: estimated resistance {resistance:.3f} ohm exceeds the "
                    f"declared budget {max_resistance} ohm"
                )
        shield = constraints.get("shield")
        if shield is not None:
            if not isinstance(shield, str) or not shield:
                raise AnalogTopologyError(f"{self.net_name}: constraints.shield must name a net")
            if shield == self.net_name:
                raise AnalogTopologyError(f"{self.net_name}: a net cannot shield itself")
            if other_topologies is not None and shield not in other_topologies:
                raise AnalogTopologyError(
                    f"{self.net_name}: shield net {shield!r} has no fixed-route contract"
                )
        pair = constraints.get("symmetrical_with")
        if pair is not None:
            if not isinstance(pair, str) or not pair:
                raise AnalogTopologyError(
                    f"{self.net_name}: constraints.symmetrical_with must name a net"
                )
            if other_topologies is None or pair not in other_topologies:
                raise AnalogTopologyError(
                    f"{self.net_name}: symmetrical partner {pair!r} has no fixed-route contract"
                )
            other = other_topologies[pair]
            tolerance = constraints.get("symmetry_tolerance_um")
            if tolerance is None:
                raise AnalogTopologyError(
                    f"{self.net_name}: constraints.symmetrical_with requires "
                    f"constraints.symmetry_tolerance_um"
                )
            if self.width_profile() != other.width_profile():
                raise AnalogTopologyError(
                    f"{self.net_name}: width profile differs from symmetrical partner {pair!r}"
                )
            delta = abs(self.length() - other.length())
            if delta > tolerance:
                raise AnalogTopologyError(
                    f"{self.net_name}: length differs from symmetrical partner {pair!r} by "
                    f"{delta} DBU, above the {tolerance} DBU tolerance"
                )
        return True

    # -- encoding --------------------------------------------------------

    def chains(self):
        """Decompose the graph into encoder paths.

        Returns a list of chains; a chain is a list of ``(segment, points)``
        pairs in traversal order.  A chain grows while the next segment starts
        (or, reversed, ends) at the current tail, which is either a shared point
        on the next layer -- the graph check already proved a via is there --
        or the junction point of a branch written as its own segment.  Every
        other segment starts a new chain, which is exactly how an ODB ``dbWire``
        encodes a tree: one PATH per branch.

        Branches must therefore be written as a segment whose first point is the
        junction on the through segment.  A T-junction drawn as one polyline that
        another polyline touches in its interior is rejected, because a wire
        path cannot start in the middle of a segment without a junction opcode,
        which the explicit-route decoder refuses by design.
        """
        remaining = list(self.segments)
        chains = []
        while remaining:
            segment = remaining.pop(0)
            chain = [(segment, list(segment.points))]
            grown = True
            while grown:
                grown = False
                tail = chain[-1][1][-1]
                for candidate in list(remaining):
                    if candidate.points[0] == tail:
                        remaining.remove(candidate)
                        chain.append((candidate, list(candidate.points)))
                        grown = True
                        break
                    if candidate.points[-1] == tail:
                        remaining.remove(candidate)
                        chain.append((candidate, list(reversed(candidate.points))))
                        grown = True
                        break
            chains.append(chain)
        return chains

    def endpoints_at(self, point, layer):
        return [endpoint for endpoint in self.endpoints
                if endpoint.at == point and endpoint.layer == layer]


def validate_schema(net_name, route):
    """Validate the route schema without a database (DBU-agnostic)."""
    if not isinstance(route, dict):
        raise AnalogTopologyError(f"{net_name}: routing must be an object")
    unknown = set(route) - ROUTE_FIELDS
    if unknown:
        raise AnalogTopologyError(f"{net_name}: unsupported routing fields {sorted(unknown)}")
    segments = route.get("segments")
    if not isinstance(segments, list) or not segments:
        raise AnalogTopologyError(f"{net_name}: routing.segments must be a non-empty list")
    for index, segment in enumerate(segments):
        if not isinstance(segment, dict) or set(segment) != {"layer", "width", "points"}:
            raise AnalogTopologyError(
                f"{net_name}: segment {index} requires only layer, width, and points"
            )
        if not isinstance(segment["layer"], str) or not segment["layer"]:
            raise AnalogTopologyError(f"{net_name}: segment {index} has no routing layer")
        _positive(segment["width"], f"{net_name}: segment {index} width")
        points = segment["points"]
        if not isinstance(points, list) or len(points) < 2:
            raise AnalogTopologyError(
                f"{net_name}: segment {index} must contain at least two points"
            )
        for point_index, point in enumerate(points):
            _pair(point, f"{net_name}: segment {index} point {point_index}")
        for first, second in zip(points, points[1:]):
            if tuple(first) == tuple(second):
                raise AnalogTopologyError(f"{net_name}: segment {index} contains a zero-length edge")
    vias = route.get("vias")
    if not isinstance(vias, list):
        raise AnalogTopologyError(f"{net_name}: routing.vias must be a list")
    for index, via in enumerate(vias):
        if not isinstance(via, dict) or set(via) != {"name", "at"}:
            raise AnalogTopologyError(f"{net_name}: via {index} requires only name and at")
        if not isinstance(via["name"], str) or not via["name"]:
            raise AnalogTopologyError(f"{net_name}: via {index} has no real technology via name")
        _pair(via["at"], f"{net_name}: via {index} location")
    ports = route.get("ports")
    if not isinstance(ports, dict):
        raise AnalogTopologyError(f"{net_name}: routing.ports must be an object")
    for port_name, port in ports.items():
        if not isinstance(port_name, str) or not port_name or not isinstance(port, dict):
            raise AnalogTopologyError(
                f"{net_name}: each route port must map an actual BTerm name to metadata"
            )
        if set(port) != {"layer", "rect"} or not isinstance(port["layer"], str):
            raise AnalogTopologyError(f"{net_name}.{port_name}: port requires layer and rect")
        rect = port["rect"]
        if not isinstance(rect, (list, tuple)) or len(rect) != 4:
            raise AnalogTopologyError(
                f"{net_name}.{port_name}: rect must contain x0,y0,x1,y1"
            )
        values = [_finite(value, f"{net_name}.{port_name}: port coordinate") for value in rect]
        if values[0] >= values[2] or values[1] >= values[3]:
            raise AnalogTopologyError(
                f"{net_name}.{port_name}: port rectangle must have positive area"
            )
    endpoints = route.get("endpoints")
    if endpoints is not None:
        if not isinstance(endpoints, list) or not endpoints:
            raise AnalogTopologyError(
                f"{net_name}: routing.endpoints must be a non-empty list when present"
            )
        seen = set()
        for index, endpoint in enumerate(endpoints):
            if not isinstance(endpoint, dict) or set(endpoint) != {"kind", "name", "layer", "at"}:
                raise AnalogTopologyError(
                    f"{net_name}: endpoint {index} requires only kind, name, layer, and at"
                )
            if endpoint["kind"] not in _ENDPOINT_KINDS:
                raise AnalogTopologyError(
                    f"{net_name}: endpoint {index} kind {endpoint['kind']!r} is not "
                    f"one of {sorted(_ENDPOINT_KINDS)}"
                )
            if not isinstance(endpoint["name"], str) or not endpoint["name"]:
                raise AnalogTopologyError(f"{net_name}: endpoint {index} has no name")
            if not isinstance(endpoint["layer"], str) or not endpoint["layer"]:
                raise AnalogTopologyError(f"{net_name}: endpoint {index} has no layer")
            _pair(endpoint["at"], f"{net_name}: endpoint {index} location")
            key = (endpoint["kind"], endpoint["name"])
            if key in seen:
                raise AnalogTopologyError(
                    f"{net_name}: endpoint {endpoint['kind']} {endpoint['name']} is declared twice"
                )
            seen.add(key)
    constraints = route.get("constraints")
    if constraints is not None:
        if not isinstance(constraints, dict):
            raise AnalogTopologyError(f"{net_name}: routing.constraints must be an object")
        unknown = set(constraints) - CONSTRAINT_FIELDS
        if unknown:
            raise AnalogTopologyError(
                f"{net_name}: unsupported routing constraints {sorted(unknown)}"
            )
        for key, value in constraints.items():
            if key in {"max_length_um", "max_resistance_ohm", "symmetry_tolerance_um"}:
                _positive(value, f"{net_name}: constraint {key}")
            elif key in {"min_width", "sheet_resistance_ohm"}:
                if not isinstance(value, dict) or not value:
                    raise AnalogTopologyError(
                        f"{net_name}: constraint {key} must be a non-empty layer mapping"
                    )
                for layer, number in value.items():
                    if not isinstance(layer, str) or not layer:
                        raise AnalogTopologyError(
                            f"{net_name}: constraint {key} has an invalid layer name"
                        )
                    _positive(number, f"{net_name}: constraint {key}[{layer!r}]")
            elif key in {"symmetrical_with", "shield"}:
                if not isinstance(value, str) or not value:
                    raise AnalogTopologyError(
                        f"{net_name}: constraint {key} must name a net"
                    )
    return True


def parse(net_name, route, dbu, bound_iterms=()):
    """Build an :class:`AnalogTopology` from a validated route contract.

    ``bound_iterms`` is the set of ``(instance, lef_pin)`` pairs that the net
    actually binds in the manifest.  When the contract declares no
    ``endpoints``, the endpoint set is derived from those bindings plus the
    declared ports (the original single-endpoint meaning).
    """
    validate_schema(net_name, route)
    segments = tuple(
        Segment(
            index=index,
            layer=spec["layer"],
            width=_dbu(spec["width"], dbu, f"{net_name}: segment {index} width"),
            points=tuple(_dbu_point(point, dbu, net_name) for point in spec["points"]),
        )
        for index, spec in enumerate(route["segments"])
    )
    vias = tuple(
        Via(index=index, name=spec["name"], at=_dbu_point(spec["at"], dbu, net_name))
        for index, spec in enumerate(route["vias"])
    )
    ports = {
        name: {
            "layer": spec["layer"],
            "rect": tuple(_dbu(value, dbu, f"{net_name}.{name} port coordinate")
                          for value in spec["rect"]),
        }
        for name, spec in route["ports"].items()
    }
    constraints = {}
    for key, value in (route.get("constraints") or {}).items():
        if key in {"max_length_um", "symmetry_tolerance_um"}:
            # Distances follow the coordinate unit (microns).
            constraints[key] = _dbu(value, dbu, f"{net_name}: constraint {key}")
        elif key == "min_width":
            constraints[key] = {
                layer: _dbu(number, dbu, f"{net_name}: constraint {key}[{layer}]")
                for layer, number in value.items()
            }
        elif key in {"max_resistance_ohm", "sheet_resistance_ohm"}:
            # Ohms are not a length: keep the declared numbers.
            constraints[key] = (
                value if key == "sheet_resistance_ohm"
                else _finite(value, f"{net_name}: constraint {key}")
            )
            if key == "sheet_resistance_ohm":
                constraints[key] = {
                    layer: _finite(number, f"{net_name}: constraint {key}[{layer}]")
                    for layer, number in value.items()
                }
        else:
            constraints[key] = value

    declared = route.get("endpoints")
    if declared is not None:
        endpoints = tuple(
            Endpoint(
                kind=spec["kind"],
                name=spec["name"],
                layer=spec["layer"],
                at=_dbu_point(spec["at"], dbu, net_name),
            )
            for spec in declared
        )
        declared_iterms = {(e.name.split(":", 1)[0], e.name.split(":", 1)[1])
                           for e in endpoints if e.kind == "iterm" and ":" in e.name}
        bound = {(instance, pin) for instance, pin in bound_iterms}
        missing = bound - declared_iterms
        if missing:
            raise AnalogTopologyError(
                f"{net_name}: declared endpoints miss the bound macro ITerm(s) "
                f"{sorted(f'{instance}:{pin}' for instance, pin in missing)}"
            )
        extra = declared_iterms - bound
        if extra:
            raise AnalogTopologyError(
                f"{net_name}: declared endpoints name unbound macro ITerm(s) "
                f"{sorted(f'{instance}:{pin}' for instance, pin in extra)}"
            )
    else:
        # Backward compatibility: one macro ITerm and the declared ports.
        if len(bound_iterms) != 1:
            raise AnalogTopologyError(
                f"{net_name}: a fixed route with {len(bound_iterms)} bound macro ITerms must "
                f"declare routing.endpoints (the endpoint set is ambiguous otherwise)"
            )
        instance, pin = next(iter(bound_iterms))
        if len(ports) != 1:
            raise AnalogTopologyError(
                f"{net_name}: a fixed route without routing.endpoints must declare exactly one "
                f"port, found {len(ports)}"
            )
        port_name, port = next(iter(ports.items()))
        last_segment = segments[-1]
        endpoints = (
            Endpoint("iterm", f"{instance}:{pin}", segments[0].layer, segments[0].points[0]),
            Endpoint("bterm", port_name, port["layer"], last_segment.points[-1]),
        )
    return AnalogTopology(
        net_name=net_name,
        segments=segments,
        vias=vias,
        ports=ports,
        endpoints=endpoints,
        constraints=constraints,
        declared_endpoints=declared is not None,
    )


def _point_in_rect(point, rect):
    return rect[0] <= point[0] <= rect[2] and rect[1] <= point[1] <= rect[3]


def _dbu(value, dbu, owner):
    return int(round(_finite(value, owner) * dbu))


def _dbu_point(point, dbu, owner):
    x, y = point
    return (_dbu(x, dbu, owner), _dbu(y, dbu, owner))


def _finite(value, owner):
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise AnalogTopologyError(f"{owner} must be a number") from error
    if number != number or number in (float("inf"), float("-inf")):
        raise AnalogTopologyError(f"{owner} must be finite")
    return number


def _positive(value, owner):
    if _finite(value, owner) <= 0:
        raise AnalogTopologyError(f"{owner} must be positive")


def _pair(value, owner):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise AnalogTopologyError(f"{owner} must be an (x, y) pair")
    _finite(value[0], owner)
    _finite(value[1], owner)
