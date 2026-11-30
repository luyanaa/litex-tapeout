#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

"""OpenDB execution engine for canonical analog-macro contracts.

This module is imported by the pinned OpenROAD Python interpreter. It deliberately
uses the database and the checked-in technology stack as the source of physical
facts; manifest coordinates and paths describe expectations, never observations.
"""

import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path

from litex_tapeout.ip.macro import is_body_bias_pin, load_instances
from litex_tapeout.ip.views.lef import lef_obs_rects
from litex_tapeout.ip.views.technology import physical_layers
from litex_tapeout.flow.analog_topology import (
    AnalogTopologyError,
    ROUTE_FIELDS,
    parse as parse_route_topology,
    validate_schema as validate_route_schema,
)

_ACTIONS = {"bind", "constraints", "route", "check", "guard", "placements"}
_PROVEN_POLICIES = {"fixed", "no_buffer", "no_tie", "cts_allowed"}
_FORBIDDEN_POLICY_DETAILS = {"autoroute", "shielded", "differential"}
_ORIENTATIONS = {
    "N": "R0", "R0": "R0",
    "W": "R90", "R90": "R90",
    "S": "R180", "R180": "R180",
    "E": "R270", "R270": "R270",
    "FS": "MX", "MX": "MX",
    "FN": "MY", "MY": "MY",
    "FW": "MXR90", "MXR90": "MXR90",
    "FE": "MYR90", "MYR90": "MYR90",
}


class AnalogOdbError(RuntimeError):
    """A requested analog invariant could not be established from OpenDB."""


def run(request):
    """Execute one phase-2 action on the actual OpenDB named by ``request``.

    ``request`` may be the decoded JSON object or a path to its JSON file. The
    return value is the actual evidence report; mutating actions also write the
    requested ODB and DEF files before returning.
    """
    if isinstance(request, (str, Path)):
        request_path = Path(request)
        request = json.loads(request_path.read_text(encoding="utf-8"))
    if not isinstance(request, dict):
        raise TypeError("analog ODB request must be a JSON object")
    action = request.get("action")
    if action not in _ACTIONS:
        raise ValueError(f"unsupported analog ODB action {action!r}")

    import odb

    report_path = _required_path(request, "report")
    report = {"action": action, "errors": []}
    try:
        db, block, instances, contracts, macro_views = _load_context(odb, request)
        report["design_name"] = block.getName()
        report["instances"], report["nets"], report["boundary_nets"], report["placements"] = _export_facts(
            block, instances, contracts, macro_views
        )

        routing_evidence = None
        if action == "bind":
            _bind(block, instances)
            _validate_bindings(block, instances, contracts)
        elif action == "constraints":
            _validate_bindings(block, instances, contracts)
            _apply_protection(block, instances, contracts, macro_views)
        elif action == "route":
            _validate_bindings(block, instances, contracts)
            _route(block, contracts)
            _apply_protection(block, instances, contracts, macro_views)
            routing_evidence = _check_routes(block, instances, contracts, macro_views)
        elif action == "check":
            _validate_bindings(block, instances, contracts)
            _check_protection(block, instances, contracts)
            _check_route_less_supply_proof(block, contracts)
            routing_evidence = _check_routes(block, instances, contracts, macro_views)
        elif action == "guard":
            _validate_bindings(block, instances, contracts)
            _check_protected_topology(block, instances, contracts)
            _apply_protection(block, instances, contracts, macro_views)
            if request.get("physical_check", False):
                routing_evidence = _check_routes(block, instances, contracts, macro_views)
            elif request.get("constraints_ready", True):
                routing_evidence = _check_fixed_route_structure(block, instances, contracts, macro_views)
            projection = request.get("fixed_signal_projection")
            if projection is not None:
                if routing_evidence is None:
                    raise AnalogOdbError("fixed-signal projection requires validated routes")
                report["fixed_signal_projection"] = {
                    "mode": projection,
                    "nets": _project_fixed_signals(block, contracts, projection),
                }
        else:  # placements
            _validate_bindings(block, instances, contracts)

        # Re-read all evidence after mutation. No report field is copied from the
        # requested location, net name, wire list, or route geometry.
        report["instances"], report["nets"], report["boundary_nets"], report["placements"] = _export_facts(
            block, instances, contracts, macro_views
        )
        report["protection"] = _protection_facts(block, instances, contracts)
        if routing_evidence is not None:
            report["routing"] = routing_evidence
        if action in {"bind", "constraints", "route", "guard"}:
            output_odb = _required_path(request, "output_odb")
            output_def = _required_path(request, "output_def")
            output_odb.parent.mkdir(parents=True, exist_ok=True)
            output_def.parent.mkdir(parents=True, exist_ok=True)
            odb.write_db(db, str(output_odb))
            odb.write_def(block, str(output_def))
            report["output_odb"] = str(output_odb)
            report["output_def"] = str(output_def)
        _write_report(report_path, report)
        return report
    except Exception as error:
        report["errors"].append(f"{type(error).__name__}: {error}")
        _write_report(report_path, report)
        raise


def _load_context(odb, request):
    input_odb = _required_path(request, "input_odb")
    manifest_paths = request.get("manifests")
    if not isinstance(manifest_paths, list) or not manifest_paths:
        raise ValueError("manifests must be a non-empty list of canonical instance-manifest paths")
    manifests = []
    for value in manifest_paths:
        path = Path(value)
        if not path.is_absolute():
            raise ValueError(f"manifest path must be absolute: {path}")
        manifests.extend(load_instances(path))
    instances = tuple(manifests)
    if not instances:
        raise ValueError("canonical manifests contain no macro instances")
    names = [instance.name for instance in instances]
    if len(names) != len(set(names)):
        raise ValueError("canonical manifests contain duplicate instance names")

    macros = request.get("macros")
    if not isinstance(macros, dict):
        raise ValueError("macros must map each logical master to its generated view paths")
    macro_views = {}
    for master in {instance.macro.cell for instance in instances}:
        if master not in macros:
            raise ValueError(f"generated MACROS views are missing logical master {master!r}")
        macro_views[master] = _macro_view_paths(master, macros[master])

    db = odb.dbDatabase.create()
    odb.read_db(db, str(input_odb))
    chip = db.getChip()
    if chip is None or chip.getBlock() is None:
        raise AnalogOdbError(f"{input_odb}: ODB has no block")
    block = chip.getBlock()
    design_name = request.get("design_name")
    if design_name and block.getName() != design_name:
        raise AnalogOdbError(
            f"ODB design name {block.getName()!r} does not match requested {design_name!r}"
        )
    contracts = _collect_contracts(instances)
    _validate_actual_instances(block, instances)
    return db, block, instances, contracts, macro_views


def _macro_view_paths(master, value):
    if not isinstance(value, dict):
        raise ValueError(f"{master}: generated macro views must be an object")
    result = {}
    for view in ("gds", "lef", "liberty"):
        if view not in value:
            if view in {"gds", "lef"}:
                raise ValueError(f"{master}: generated {view.upper()} view is required for physical evidence")
            continue
        paths = _flatten_paths(value[view])
        if not paths:
            raise ValueError(f"{master}: generated {view} view has no paths")
        if view == "gds" and len(paths) != 1:
            raise ValueError(f"{master}: streamout placement evidence requires exactly one generated GDS")
        for path in paths:
            if not path.is_absolute():
                raise ValueError(f"{master}: generated {view} path must be absolute: {path}")
            if not path.is_file():
                raise FileNotFoundError(f"{master}: generated {view} does not exist: {path}")
        result[view] = paths
    return result


def _flatten_paths(value):
    if isinstance(value, (str, Path)):
        text = str(value)
        if text.startswith("dir::"):
            raise ValueError(f"parsed LibreLane path still has an unexpanded dir:: prefix: {text}")
        return (Path(value),)
    if isinstance(value, dict):
        paths = []
        for child in value.values():
            paths.extend(_flatten_paths(child))
        return tuple(paths)
    if isinstance(value, (list, tuple)):
        paths = []
        for child in value:
            paths.extend(_flatten_paths(child))
        return tuple(paths)
    raise TypeError(f"view paths must be strings, lists, or mappings; got {type(value).__name__}")


def _collect_contracts(instances):
    contracts = {}
    bindings = defaultdict(list)
    domains = {}
    for instance in instances:
        for pin in instance.macro.pins:
            net = instance.connections[pin.name]
            previous = contracts.setdefault(net.name, net)
            if previous != net:
                raise ValueError(f"conflicting canonical NetContract for {net.name!r}")
            bindings[net.name].append((instance, pin))
            if pin.electrical_type in {"supply", "ground"}:
                role = "body" if is_body_bias_pin(pin) else pin.electrical_type
                domains.setdefault((instance.name, pin.supply_domain),
                                   {"supply": [], "ground": [], "body": [],
                                    "macro": instance.macro})[role].append(
                                       (pin.name, net.name))
    for domain, pins_by_role in domains.items():
        supply_nets = {net for _, net in pins_by_role["supply"]}
        ground_nets = {net for _, net in pins_by_role["ground"]}
        if not supply_nets or not ground_nets:
            raise ValueError(
                f"supply_domain {domain!r} needs at least one supply and one ground net"
            )
        shared = supply_nets & ground_nets
        if shared:
            raise ValueError(
                f"supply_domain {domain!r} uses {sorted(shared)} as both supply and ground"
            )
    for left_domain, left in domains.items():
        for right_domain, right in domains.items():
            if left_domain[0] != right_domain[0] or left_domain >= right_domain:
                continue
            # A ground may be shared between domains (an SRAM with VDD!/VDDARRAY!
            # and one VSS!), a supply may not: that would short two rails.
            left_supply = {net for _, net in left["supply"]}
            right_supply = {net for _, net in right["supply"]}
            shared = left_supply & right_supply
            if shared:
                raise ValueError(
                    f"distinct supply domains {left_domain!r} and {right_domain!r} share "
                    f"supply net(s) {sorted(shared)}"
                )
            left_ground = {net for _, net in left["ground"]}
            right_ground = {net for _, net in right["ground"]}
            shared_ground = left_ground & right_ground
            if shared_ground and not _ground_may_be_shared(left_domain, right_domain, domains):
                raise ValueError(
                    f"distinct supply domains {left_domain!r} and {right_domain!r} share "
                    f"ground net(s) {sorted(shared_ground)} without declaring shared_ground"
                )

    result = {}
    for net_name, net in contracts.items():
        pins = bindings[net_name]
        policies = set(net.policies)
        for _, pin in pins:
            policies.update(pin.policies)
        unsupported = policies.intersection(_FORBIDDEN_POLICY_DETAILS)
        if unsupported:
            raise AnalogOdbError(
                f"{net_name}: requested routing policies are unsupported: {sorted(unsupported)}"
            )
        unknown = policies - _PROVEN_POLICIES - _FORBIDDEN_POLICY_DETAILS
        if unknown:
            raise AnalogOdbError(f"{net_name}: no enforcement exists for policies {sorted(unknown)}")
        route = net.routing
        if route is not None:
            _validate_route_schema(net_name, route)
            # A net that binds several macro ITerms must name its endpoint set;
            # a single-ITerm net keeps the historical implicit endpoint set (the
            # bound ITerm plus the declared port, see analog_topology.parse).
            if len(pins) > 1 and route.get("endpoints") is None:
                raise AnalogOdbError(
                    f"{net_name}: a fixed route with {len(pins)} bound macro ITerms must declare "
                    f"routing.endpoints"
                )
        if "fixed" in policies and route is None:
            raise AnalogOdbError(f"{net_name}: fixed policy requires explicit routing geometry")
        result[net_name] = {
            "contract": net,
            "pins": tuple(pins),
            "policies": frozenset(policies),
            "routing": route,
        }
    return result


def _validate_route_schema(net_name, route):
    """Validate the route schema through the endpoint/graph model."""
    if not isinstance(route, dict):
        raise ValueError(f"{net_name}: routing must be an object")
    unknown = set(route) - ROUTE_FIELDS
    if unknown:
        raise AnalogOdbError(f"{net_name}: unsupported routing fields {sorted(unknown)}")
    try:
        validate_route_schema(net_name, route)
    except AnalogTopologyError as error:
        raise ValueError(str(error)) from None


def _declared_domain(macro, instance_name, domain_name):
    for domain in getattr(macro, "power_domains", ()):
        if domain.name == domain_name:
            return domain
    return None


def _ground_may_be_shared(left_domain, right_domain, domains):
    """A shared ground needs at least one domain to declare it.

    Macros without a ``power_domains`` declaration keep the historical
    permissive behaviour; once the contract is declared, sharing a ground is an
    explicit decision rather than an accident.
    """
    declared = {}
    for (instance_name, domain_name), pins_by_role in domains.items():
        declared[(instance_name, domain_name)] = pins_by_role
    for domain_key in (left_domain, right_domain):
        pins_by_role = declared.get(domain_key) or {}
        macro = pins_by_role.get("macro")
        domain = _declared_domain(macro, domain_key[0], domain_key[1]) if macro else None
        if domain is not None and domain.shared_ground:
            return True
        if domain is None and macro is not None and not getattr(macro, "power_domains", ()):
            return True  # no declaration at all: keep the old permissive rule
    return False


def _validate_actual_instances(block, instances):
    expected_names = set()
    expected_masters = set()
    for instance in instances:
        expected_names.add(instance.name)
        expected_masters.add(instance.macro.cell)
        actual = block.findInst(instance.name)
        if actual is None:
            raise AnalogOdbError(f"expected macro instance {instance.name!r} is absent from the actual ODB")
        actual_master = actual.getMaster().getName()
        if actual_master != instance.macro.cell:
            raise AnalogOdbError(
                f"{instance.name}: actual master {actual_master!r} differs from logical master {instance.macro.cell!r}"
            )
        _validate_location(actual, instance)
        for pin in instance.macro.pins:
            physical_name = pin.lef_name()
            mterm = actual.getMaster().findMTerm(physical_name)
            iterm = actual.findITerm(physical_name)
            if mterm is None or iterm is None:
                raise AnalogOdbError(
                    f"{instance.name}.{physical_name}: actual master/instance terminal is absent"
                )
            actual_mterm = iterm.getMTerm()
            if actual_mterm is None or actual_mterm.getName() != physical_name:
                raise AnalogOdbError(f"{instance.name}.{physical_name}: actual ITerm is not the declared LEF pin")
            if not list(iterm.getGeometries()):
                raise AnalogOdbError(f"{instance.name}.{physical_name}: actual ITerm has no physical geometry")
    for actual in block.getInsts():
        if actual.getMaster().getName() in expected_masters and actual.getName() not in expected_names:
            raise AnalogOdbError(
                f"unexpected extra instance {actual.getName()!r} of protected analog master "
                f"{actual.getMaster().getName()!r}"
            )


def _validate_location(actual, expected):
    dbu = _database_units(actual.getBlock())
    x, y = _point_xy(actual.getLocation())
    expected_x = _dbu_coordinate(expected.location[0], dbu, f"{expected.name} x")
    expected_y = _dbu_coordinate(expected.location[1], dbu, f"{expected.name} y")
    if abs(x - expected_x) > 1 or abs(y - expected_y) > 1:
        raise AnalogOdbError(
            f"{expected.name}: actual origin ({x / dbu:g},{y / dbu:g}) um differs from "
            f"contract location {tuple(expected.location)!r}"
        )
    actual_orientation = _orientation_name(actual.getOrient())
    expected_orientation = _orientation_name(expected.orientation)
    if actual_orientation != expected_orientation:
        raise AnalogOdbError(
            f"{expected.name}: actual orientation {actual_orientation!r} differs from {expected_orientation!r}"
        )


def _bind(block, instances):
    plan = []
    supply_types = {}
    for instance in instances:
        actual = block.findInst(instance.name)
        for pin in instance.macro.pins:
            physical_name = pin.lef_name()
            iterm = actual.findITerm(physical_name)
            expected_net = block.findNet(instance.connections[pin.name].name)
            if expected_net is None:
                raise AnalogOdbError(
                    f"{instance.name}.{physical_name}: expected actual dbNet "
                    f"{instance.connections[pin.name].name!r} is absent"
                )
            current_net = iterm.getNet()
            if current_net is not None and current_net.getName() != expected_net.getName():
                raise AnalogOdbError(
                    f"{instance.name}.{physical_name}: refusing to replace existing non-null net "
                    f"{current_net.getName()!r} with {expected_net.getName()!r}"
                )
            expected_kind = _expected_net_kind(pin.electrical_type)
            actual_kind = _enum_name(expected_net.getSigType()).upper()
            if actual_kind != expected_kind and not (
                expected_kind in {"POWER", "GROUND"} and actual_kind == "SIGNAL"
            ):
                raise AnalogOdbError(
                    f"{instance.name}.{physical_name}: actual dbNet kind {actual_kind!r} "
                    f"conflicts with typed contract {expected_kind!r}"
                )
            if expected_kind in {"POWER", "GROUND"}:
                previous = supply_types.setdefault(expected_net.getName(), expected_kind)
                if previous != expected_kind:
                    raise AnalogOdbError(f"{expected_net.getName()}: conflicting supply/ground contracts")
                for bterm in expected_net.getBTerms():
                    bterm_kind = _enum_name(bterm.getSigType()).upper()
                    if bterm_kind not in {expected_kind, "SIGNAL"}:
                        raise AnalogOdbError(
                            f"{bterm.getName()}: actual BTerm kind {bterm_kind!r} conflicts with "
                            f"typed contract {expected_kind!r}"
                        )
            else:
                _check_net_kind(expected_net, pin.electrical_type, f"{instance.name}.{physical_name}")
            plan.append((iterm, expected_net))

    # Promote only default SIGNAL metadata. A conflicting pre-existing POWER
    # or GROUND annotation is evidence of a real type error, not a repair case.
    for net_name, expected_kind in supply_types.items():
        net = block.findNet(net_name)
        if _enum_name(net.getSigType()).upper() == "SIGNAL":
            net.setSigType(expected_kind)
        for bterm in net.getBTerms():
            if _enum_name(bterm.getSigType()).upper() == "SIGNAL":
                bterm.setSigType(expected_kind)
    for iterm, expected_net in plan:
        if iterm.getNet() is None:
            iterm.connect(expected_net)


def _validate_bindings(block, instances, contracts):
    _validate_actual_instances(block, instances)
    for instance in instances:
        actual = block.findInst(instance.name)
        for pin in instance.macro.pins:
            physical_name = pin.lef_name()
            iterm = actual.findITerm(physical_name)
            expected_name = instance.connections[pin.name].name
            net = iterm.getNet()
            if net is None:
                raise AnalogOdbError(f"{instance.name}.{physical_name}: ITerm is unbound")
            if net.getName() != expected_name:
                raise AnalogOdbError(
                    f"{instance.name}.{physical_name}: actual net {net.getName()!r} differs from {expected_name!r}"
                )
            _check_net_kind(net, pin.electrical_type, f"{instance.name}.{physical_name}")
    _check_protected_topology(block, instances, contracts)


def _expected_net_kind(electrical_type):
    return {
        "supply": "POWER",
        "ground": "GROUND",
        "analog": "SIGNAL",
        "digital": "SIGNAL",
    }[electrical_type]


def _check_net_kind(net, electrical_type, owner):
    actual = _enum_name(net.getSigType()).upper()
    if electrical_type in {"supply", "ground"}:
        allowed = {_expected_net_kind(electrical_type)}
    elif electrical_type == "analog":
        allowed = {"SIGNAL", "ANALOG"}
    else:
        allowed = {"SIGNAL"}
    if actual not in allowed:
        raise AnalogOdbError(f"{owner}: actual dbNet kind {actual!r} does not match {electrical_type!r}")


def _route_topologies(block, contracts):
    """Build, then prove, the endpoint/graph/electrical model of each route."""
    dbu = _database_units(block)
    topologies = {}
    for net_name, metadata in contracts.items():
        route = metadata["routing"]
        if route is None:
            continue
        iterms = tuple((instance.name, pin.lef_name()) for instance, pin in metadata["pins"])
        try:
            topology = parse_route_topology(net_name, route, dbu, bound_iterms=iterms)
            topology.check_graph()
        except AnalogTopologyError as error:
            raise AnalogOdbError(str(error)) from None
        topologies[net_name] = topology
    for topology in topologies.values():
        try:
            topology.check_electrical(other_topologies=topologies)
        except AnalogTopologyError as error:
            raise AnalogOdbError(str(error)) from None
    return topologies


def _route_bindings(block, contracts):
    """Topologies plus the actual ODB terminals each endpoint refers to."""
    dbu = _database_units(block)
    topologies = _route_topologies(block, contracts)
    bindings = {}
    for net_name, topology in topologies.items():
        iterms, bterms = _resolve_route_terminals(block, contracts[net_name], topology, dbu)
        bindings[net_name] = (topology, iterms, bterms)
    return dbu, bindings


def _check_protected_topology(block, instances, contracts):
    topologies = _route_topologies(block, contracts)
    expected_iterms = defaultdict(set)
    for instance in instances:
        actual = block.findInst(instance.name)
        for pin in instance.macro.pins:
            net_name = instance.connections[pin.name].name
            iterm = actual.findITerm(pin.lef_name())
            expected_iterms[net_name].add((instance.name, pin.lef_name()))
            if iterm.getNet() is None or iterm.getNet().getName() != net_name:
                raise AnalogOdbError(f"{instance.name}.{pin.lef_name()}: binding topology drifted")

    for net_name, metadata in contracts.items():
        policies = metadata["policies"]
        is_clock = metadata["contract"].role == "clock"
        route = metadata["routing"]
        net = block.findNet(net_name)
        if (route is not None or {"no_buffer", "no_tie"} & policies or is_clock) and net is None:
            raise AnalogOdbError(f"protected net {net_name!r} is absent")
        if route is not None:
            topology = topologies[net_name]
            allowed_iterms = {
                tuple(endpoint.name.split(":", 1)) for endpoint in topology.iterm_endpoints()
            }
            actual_iterms = {
                (iterm.getInst().getName(), iterm.getMTerm().getName())
                for iterm in net.getITerms()
            }
            unexpected = actual_iterms - allowed_iterms
            if unexpected:
                instance_name, pin_name = sorted(unexpected)[0]
                raise AnalogOdbError(
                    f"{net_name}: unexpected connected ITerm {instance_name}:{pin_name} on explicit fixed route"
                )
        if not ({"no_buffer", "no_tie"} & policies) and not is_clock:
            continue
        for iterm in net.getITerms():
            instance_name = iterm.getInst().getName()
            pin_name = iterm.getMTerm().getName()
            if (instance_name, pin_name) in expected_iterms[net_name]:
                continue
            if _is_pg_iterm(iterm):
                continue
            master_name = iterm.getInst().getMaster().getName().lower()
            master_tokens = set(master_name.replace("-", "_").split("_"))
            is_tie = bool(
                master_tokens & {"tiehi", "tielo", "tiehigh", "tielow", "tie_high", "tie_low", "tie_hi", "tie_lo"}
            )
            is_buffer = bool(master_tokens & {"buf", "buffer", "inv", "inverter", "clkbuf", "clockbuf"})
            allow_clock_buffer = is_clock and "cts_allowed" in policies and "no_buffer" not in policies
            forbidden = "no_buffer" in policies and is_buffer and not allow_clock_buffer
            forbidden = forbidden or ("no_tie" in policies and is_tie)
            if forbidden:
                raise AnalogOdbError(
                    f"{net_name}: forbidden inserted topology cell {instance_name}:{pin_name} "
                    f"({iterm.getInst().getMaster().getName()})"
                )
        expected_ports = set(route["ports"]) if route else set()
        actual_ports = {term.getName() for term in net.getBTerms()}
        if expected_ports and actual_ports != expected_ports:
            raise AnalogOdbError(
                f"{net_name}: actual BTerms {sorted(actual_ports)} differ from routed ports {sorted(expected_ports)}"
            )


def _is_pg_iterm(iterm):
    signal_type = _enum_name(iterm.getMTerm().getSigType()).upper()
    return signal_type in {"POWER", "GROUND"}






def _project_fixed_signals(block, contracts, mode):
    """Protect fixed dbWires from OpenROAD's guide-only antenna repair."""
    if mode not in {"enter", "leave"}:
        raise ValueError(f"invalid fixed-signal projection mode {mode!r}")
    entering = mode == "enter"
    projected = []
    for name, metadata in contracts.items():
        if metadata["routing"] is None or metadata["contract"].electrical_type in {"supply", "ground"}:
            continue
        net = block.findNet(name)
        if net.isSpecial() == entering:
            raise AnalogOdbError(f"{name}: unexpected SPECIAL flag when trying to {mode} projection")
        if entering:
            net.setSpecial()
        else:
            net.clearSpecial()
        projected.append(name)
    return projected


def _apply_protection(block, instances, contracts, macro_views):
    dbu = _database_units(block)
    for instance in instances:
        actual = block.findInst(instance.name)
        _validate_location(actual, instance)
        actual.setDoNotTouch(True)
        actual.setPlacementStatus("LOCKED")
        halo = _dbu_coordinate(instance.macro.keepout_um, dbu, f"{instance.name} keepout")
        x0, y0, x1, y1 = _rect_xy(actual.getBBox())
        die = block.getDieArea()
        bounds = _rect_xy(die)
        blockage = (x0 - halo, y0 - halo, x1 + halo, y1 + halo)
        if blockage[0] < bounds[0] or blockage[1] < bounds[1] or blockage[2] > bounds[2] or blockage[3] > bounds[3]:
            raise AnalogOdbError(f"{instance.name}: keepout extends outside the actual die boundary")
        _create_blockage(block, blockage)

    for net_name, metadata in contracts.items():
        net = block.findNet(net_name)
        if net is None:
            raise AnalogOdbError(f"cannot protect absent dbNet {net_name!r}")
        net.setDoNotTouch(True)
        if metadata["routing"] is not None and net.getWire() is not None:
            _protect_route_ports(block, metadata, dbu, create=False)
            _protect_route_geometry(block, net, block.getTech())
    # Actual master OBS remains in the macro master and is interpreted by the
    # router. Route-specific block obstructions are re-applied after every
    # optimizer that may remove temporary routing obstructions.
    return _protection_facts(block, instances, contracts)


def _create_blockage(block, rect):
    for blockage in block.getBlockages():
        try:
            if _rect_xy(blockage.getBBox()) == rect:
                return blockage
        except AttributeError:
            continue
    import odb
    return odb.dbBlockage.create(block, *rect)


def _check_protection(block, instances, contracts):
    dbu = _database_units(block)
    for instance in instances:
        actual = block.findInst(instance.name)
        if not actual.isDoNotTouch():
            raise AnalogOdbError(f"{instance.name}: macro doNotTouch protection was lost")
        if _enum_name(actual.getPlacementStatus()).upper() != "LOCKED":
            raise AnalogOdbError(f"{instance.name}: macro placement is not fixed/LOCKED")
        halo = _dbu_coordinate(instance.macro.keepout_um, dbu, f"{instance.name} keepout")
        x0, y0, x1, y1 = _rect_xy(actual.getBBox())
        expected_blockage = (x0 - halo, y0 - halo, x1 + halo, y1 + halo)
        if not any(
            _rect_xy(blockage.getBBox()) == expected_blockage
            for blockage in block.getBlockages()
        ):
            raise AnalogOdbError(f"{instance.name}: actual macro keepout placement blockage was lost")
    for net_name in contracts:
        net = block.findNet(net_name)
        if net is None or not net.isDoNotTouch():
            raise AnalogOdbError(f"{net_name}: protected actual dbNet doNotTouch flag was lost")


def _protection_facts(block, instances, contracts):
    return {
        "instances": {
            instance.name: {
                "do_not_touch": bool(block.findInst(instance.name).isDoNotTouch()),
                "placement_status": _enum_name(block.findInst(instance.name).getPlacementStatus()),
            }
            for instance in instances
        },
        "nets": {
            name: {
                "do_not_touch": bool(block.findNet(name).isDoNotTouch()),
                "wire_type": _enum_name(block.findNet(name).getWireType()),
            }
            for name in contracts
        },
        "placement_blockages": len(list(block.getBlockages())),
        "routing_obstructions": len(list(block.getObstructions())),
    }


def _route(block, contracts):
    import odb

    dbu = _database_units(block)
    tech = block.getTech()
    topologies = _route_topologies(block, contracts)
    for net_name, metadata in contracts.items():
        route = metadata["routing"]
        if route is None:
            continue
        topology = topologies[net_name]
        net = block.findNet(net_name)
        if net.getWire() is not None:
            raise AnalogOdbError(f"{net_name}: refusing to overwrite or append to pre-existing dbWire")
        _resolve_route_terminals(block, metadata, topology, dbu)
        _protect_route_ports(block, metadata, dbu, create=True)

        layers = {}
        for segment in topology.segments:
            layer = tech.findLayer(segment.layer)
            if layer is None:
                raise AnalogOdbError(f"{net_name}: actual technology has no layer {segment.layer!r}")
            actual_width = int(layer.getWidth())
            if segment.width != actual_width:
                raise AnalogOdbError(
                    f"{net_name}: requested width {segment.width} DBU differs from actual "
                    f"{layer.getName()} tech-layer default {actual_width} DBU; locked OpenDB cannot "
                    f"encode arbitrary width"
                )
            layers[segment.index] = layer

        # One PATH per chain: a tree is a legal dbWire, so branches, several
        # landings and several macro ITerms encode without a routing engine
        # change.
        wire = odb.dbWire.create(net)
        encoder = odb.dbWireEncoder()
        encoder.begin(wire)
        for chain in topology.chains():
            first_segment, first_points = chain[0]
            encoder.newPath(layers[first_segment.index], "FIXED")
            encoder.addPoint(*first_points[0])
            _attach_route_endpoint(block, encoder, metadata, topology, first_points[0],
                                   first_segment.layer)
            previous = first_segment
            for segment, points in chain:
                if segment.index != first_segment.index:
                    via, kind = _via_for_junction(block, tech, topology, points[0],
                                                  previous.layer, segment.layer)
                    _encode_via(encoder, via, kind)
                for point in points[1:]:
                    encoder.addPoint(*point)
                _attach_route_endpoint(block, encoder, metadata, topology, points[-1],
                                       segment.layer)
                previous = segment
        encoder.end()
        net.setWireType("FIXED")
        _protect_route_ports(block, metadata, dbu, create=False)
        _protect_route_geometry(block, net, tech)


def _via_for_junction(block, tech, topology, point, from_layer, to_layer):
    matches = [via for via in topology.vias if via.at == point]
    if len(matches) != 1:
        raise AnalogOdbError(
            f"{topology.net_name}: junction {point} needs exactly one declared via, "
            f"found {len(matches)}"
        )
    via, kind = _find_via(block, tech, matches[0].name)
    bottom = _via_layer(via, "getBottomLayer")
    top = _via_layer(via, "getTopLayer")
    if {bottom.getName(), top.getName()} != {from_layer, to_layer}:
        raise AnalogOdbError(
            f"{topology.net_name}: via {via.getName()!r} bridges "
            f"{sorted({bottom.getName(), top.getName()})}, not {from_layer!r} to {to_layer!r}"
        )
    return via, kind


def _attach_route_endpoint(block, encoder, metadata, topology, point, layer):
    net_name = metadata["contract"].name
    for endpoint in topology.endpoints_at(point, layer):
        if endpoint.kind == "iterm":
            instance_name, pin_name = endpoint.name.split(":", 1)
            instance = block.findInst(instance_name)
            if instance is None:
                raise AnalogOdbError(f"{net_name}: macro instance {instance_name!r} is absent")
            iterm = instance.findITerm(pin_name)
            if iterm is None:
                raise AnalogOdbError(f"{net_name}: {endpoint.name} is not an actual macro ITerm")
            encoder.addITerm(iterm)
        else:
            bterm = block.findBTerm(endpoint.name)
            if bterm is None:
                raise AnalogOdbError(f"{net_name}: route port BTerm {endpoint.name!r} is absent")
            if bterm.getNet() is None or bterm.getNet().getName() != net_name:
                raise AnalogOdbError(
                    f"{net_name}: route port {endpoint.name!r} is not connected to the same actual dbNet"
                )
            _check_bterm_kind(bterm, metadata["contract"].electrical_type, endpoint.name)
            encoder.addBTerm(bterm)


def _find_via(block, tech, name):
    tech_vias = [via for via in tech.getVias() if via.getName() == name]
    if len(tech_vias) == 1:
        return tech_vias[0], "tech"
    if len(tech_vias) > 1:
        raise AnalogOdbError(f"technology contains ambiguous via name {name!r}")
    block_vias = [via for via in block.getVias() if via.getName() == name]
    if len(block_vias) == 1:
        return block_vias[0], "block"
    raise AnalogOdbError(f"requested via {name!r} is not an actual technology or block via")


def _encode_via(encoder, via, kind):
    method = "addTechVia" if kind == "tech" else "addVia"
    try:
        getattr(encoder, method)(via)
    except (AttributeError, TypeError) as error:
        raise AnalogOdbError(f"locked OpenDB encoder cannot place actual {kind} via {via.getName()!r}") from error


def _via_layer(via, method_name):
    layer_method = getattr(via, method_name, None)
    layer = layer_method() if callable(layer_method) else None
    if layer is None:
        raise AnalogOdbError(f"actual via {via.getName()!r} has no {method_name.removeprefix('get')} metadata")
    return layer

def _resolve_route_terminals(block, metadata, topology, dbu):
    """Resolve every declared endpoint to its actual ODB terminal."""
    net_name = metadata["contract"].name
    iterms, bterms = {}, {}
    for endpoint in topology.endpoints:
        if endpoint.kind == "iterm":
            instance_name, pin_name = endpoint.name.split(":", 1)
            instance = block.findInst(instance_name)
            if instance is None:
                raise AnalogOdbError(f"{net_name}: macro instance {instance_name!r} is absent")
            iterm = instance.findITerm(pin_name)
            if iterm is None:
                raise AnalogOdbError(f"{net_name}: {endpoint.name} is not an actual macro ITerm")
            if iterm.getNet() is None or iterm.getNet().getName() != net_name:
                raise AnalogOdbError(
                    f"{net_name}: {endpoint.name} is not connected to the fixed-route net"
                )
            iterms[endpoint.name] = iterm
        else:
            bterm = block.findBTerm(endpoint.name)
            if bterm is None:
                raise AnalogOdbError(f"{net_name}: route port BTerm {endpoint.name!r} is absent")
            if bterm.getNet() is None or bterm.getNet().getName() != net_name:
                raise AnalogOdbError(
                    f"{net_name}: route port {endpoint.name!r} is not connected to the same actual dbNet"
                )
            _check_bterm_kind(bterm, metadata["contract"].electrical_type, endpoint.name)
            bterms[endpoint.name] = bterm
    return iterms, bterms


def _protect_route_ports(block, metadata, dbu, create):
    import odb

    net_name = metadata["contract"].name
    port_name, port = next(iter(metadata["routing"]["ports"].items()))
    bterm = block.findBTerm(port_name)
    if bterm is None:
        raise AnalogOdbError(f"{net_name}: expected actual BTerm {port_name!r} is absent")
    if bterm.getNet() is None or bterm.getNet().getName() != net_name:
        raise AnalogOdbError(f"{net_name}: BTerm {port_name!r} is connected to another actual net")
    layer = block.getTech().findLayer(port["layer"])
    if layer is None:
        raise AnalogOdbError(f"{net_name}: route port uses absent technology layer {port['layer']!r}")
    rect = tuple(_dbu_coordinate(value, dbu, f"{net_name}.{port_name} port coordinate") for value in port["rect"])
    matching = [bpin for actual_layer, actual_rect, bpin in _bterm_rectangles(bterm)
                if actual_layer == port["layer"] and _rect_contains(actual_rect, rect)]
    if not matching:
        existing_boxes = _bterm_rectangles(bterm)
        if existing_boxes or not create:
            raise AnalogOdbError(
                f"{net_name}: existing BTerm {port_name!r} has no physical {port['layer']} shape "
                f"containing the explicit port rectangle {rect}"
            )
        bpins = list(bterm.getBPins())
        bpin = next((candidate for candidate in bpins if not list(candidate.getBoxes())), None)
        if bpin is None:
            bpin = odb.dbBPin.create(bterm)
        odb.dbBox.create(bpin, layer, *rect)
        matching = [bpin]
    for bpin in matching:
        bpin.setPlacementStatus("FIRM")
    return bterm


def _rect_contains(outer, inner):
    return outer[0] <= inner[0] and outer[1] <= inner[1] and outer[2] >= inner[2] and outer[3] >= inner[3]


def _validate_route_endpoints(net_name, topology, iterms, bterms):
    for endpoint in topology.endpoints:
        if endpoint.kind == "iterm":
            if not _point_in_iterm(iterms[endpoint.name], endpoint.layer, endpoint.at):
                raise AnalogOdbError(
                    f"{net_name}: endpoint {endpoint.name} at {endpoint.at} misses the actual "
                    f"transformed macro landing"
                )
            continue
        port = topology.ports[endpoint.name]
        bterm = bterms[endpoint.name]
        declared = tuple(port["rect"])
        if not _rect_in_bterm(bterm, endpoint.layer, declared):
            raise AnalogOdbError(
                f"{net_name}: declared route port rectangle for {endpoint.name} is absent from "
                f"actual BTerm geometry"
            )
        if not _point_in_bterm(bterm, endpoint.layer, endpoint.at):
            raise AnalogOdbError(
                f"{net_name}: endpoint {endpoint.name} misses actual transformed BTerm geometry"
            )


def _bterm_rectangles(bterm):
    rectangles = []
    for bpin in bterm.getBPins():
        for box in bpin.getBoxes():
            layer = box.getTechLayer()
            if layer is not None:
                rectangles.append((layer.getName(), _rect_xy(box), bpin))
    return rectangles


def _rect_in_bterm(bterm, layer_name, rect):
    return any(
        layer == layer_name
        and outer[0] <= rect[0] and outer[1] <= rect[1]
        and outer[2] >= rect[2] and outer[3] >= rect[3]
        for layer, outer, _ in _bterm_rectangles(bterm)
    )


def _point_in_iterm(iterm, layer_name, point):
    for layer, rect in iterm.getGeometries():
        if layer.getName() == layer_name and _point_in_rect(point, _rect_xy(rect)):
            return True
    return False


def _point_in_bterm(bterm, layer_name, point):
    for bpin in bterm.getBPins():
        for box in bpin.getBoxes():
            layer = box.getTechLayer()
            if layer is not None and layer.getName() == layer_name and _point_in_rect(point, _rect_xy(box)):
                return True
    return False


def _check_bterm_kind(bterm, electrical_type, name):
    actual = _enum_name(bterm.getSigType()).upper()
    allowed = {"POWER"} if electrical_type == "supply" else {"GROUND"} if electrical_type == "ground" else {"SIGNAL", "ANALOG"}
    if actual not in allowed:
        raise AnalogOdbError(f"{name}: actual BTerm kind {actual!r} does not match {electrical_type!r}")


def _protect_route_geometry(block, net, tech):
    import odb
    decoded = _decode_net_wires(net, exact=True)
    protected = set(_wire_boxes(decoded))
    for layer_name, rect in sorted(protected):
        layer = tech.findLayer(layer_name)
        if layer is None:
            raise AnalogOdbError(f"{net.getName()}: route geometry references absent layer {layer_name!r}")
        if not _has_obstruction(block, layer_name, rect):
            obstruction = odb.dbObstruction.create(block, layer, *rect)
            obstruction.setIsSystemReserved(True)


def _has_obstruction(block, layer_name, rect):
    # OpenDB exposes the obstruction layer through its dbBox, not directly
    # through dbObstruction. Equal rectangles on different layers are distinct.
    for obstruction in block.getObstructions():
        box = obstruction.getBBox()
        if (obstruction.isSystemReserved() and box.getTechLayer().getName() == layer_name
                and _rect_xy(box) == rect):
            return True
    return False


def _check_routes(block, instances, contracts, macro_views):
    import pya

    dbu = _database_units(block)
    tech = block.getTech()
    _check_distinct_net_short_circuits(block, contracts, tech)
    _, bindings = _route_bindings(block, contracts)
    evidence = {}
    for net_name, metadata in contracts.items():
        route = metadata["routing"]
        if route is None:
            continue
        net = block.findNet(net_name)
        if net is None:
            raise AnalogOdbError(f"routed net {net_name!r} is absent")
        topology, iterms, bterms = bindings[net_name]
        _validate_route_endpoints(net_name, topology, iterms, bterms)
        decoded = _decode_net_wires(net, exact=True)
        if not decoded["paths"]:
            raise AnalogOdbError(f"{net_name}: no actual dbWire conductor exists")
        if _enum_name(net.getWireType()).upper() != "FIXED":
            raise AnalogOdbError(f"{net_name}: actual dbWire is not FIXED")
        _match_decoded_route(net_name, topology, decoded, iterms, bterms)
        _check_route_obstructions(block, net, decoded)
        _check_route_port_status(block, metadata)
        _check_macro_obs(block, instances, decoded, macro_views, dbu)
        _prove_metal_components(block, net, topology, _endpoint_metal_shapes(
            topology, iterms, bterms), decoded, pya)
        evidence[net_name] = {
            "wire_type": _enum_name(net.getWireType()),
            "segments": [
                {
                    "layer": path["layer"],
                    "width_dbu": path["width"],
                    "points_dbu": [list(point) for point in path["points"]],
                    "wire_type": path["wire_type"],
                }
                for path in decoded["paths"]
            ],
            "vias": [
                {
                    "name": via["name"],
                    "at_dbu": list(via["at"]),
                    "cut_boxes": via["cut_boxes"],
                }
                for via in decoded["vias"]
            ],
            "endpoints": _endpoint_evidence(topology, iterms, bterms),
            "electrical": _electrical_evidence(topology),
            "layer_metadata": _route_layer_metadata(tech, metadata, decoded),
            "component_proof": "actual OpenDB wire/via and transformed terminal geometry",
        }
    return evidence

def _check_distinct_net_short_circuits(block, contracts, tech):
    """Compare decodable OpenDB conductors only; this is not full-chip DRC or LVS."""
    import pya

    protected_names = {
        net_name
        for net_name, metadata in contracts.items()
        if metadata["routing"] is not None
        or metadata["contract"].electrical_type in {"supply", "ground"}
    }
    if not protected_names:
        return

    physical = {}
    for net in block.getNets():
        net_name = net.getName()
        protected = net_name in protected_names
        shapes = _decoded_conductor_shapes(tech, _decode_net_wires(net))
        for iterm in net.getITerms():
            shapes.extend(_iterm_metal_shapes(
                iterm, f"{net_name}:{_physical_iterm_name(iterm)}", required=protected
            ))
        for bterm in net.getBTerms():
            shapes.extend(_bterm_metal_shapes(
                bterm, f"{net_name}:{bterm.getName()}", required=protected
            ))
        if shapes:
            physical[net_name] = _geometry_regions(shapes, pya)

    names = sorted(physical)
    for net_name in sorted(protected_names.intersection(physical)):
        left = physical[net_name]
        for other_name in names:
            if other_name == net_name or (other_name in protected_names and other_name < net_name):
                continue
            right = physical[other_name]
            for layer in left.keys() & right.keys():
                if not (left[layer] & right[layer]).is_empty():
                    raise AnalogOdbError(
                        f"physical short: protected net {net_name} overlaps distinct net {other_name} "
                        f"on {layer}; this check covers inspectable OpenDB geometry only"
                    )


def _wire_boxes(decoded):
    yield from decoded["segment_boxes"]
    yield from decoded["rects"]
    yield from decoded.get("special_boxes", ())
    for via in decoded["vias"]:
        yield from via["boxes"]


def _decoded_conductor_shapes(tech, decoded):
    return [(layer, rect) for layer, rect in _wire_boxes(decoded) if not _layer_is_cut_name(tech, layer)]




def _iterm_metal_shapes(iterm, owner, required):
    shapes = []
    for layer, rect in iterm.getGeometries():
        if _enum_name(layer.getType()).upper() != "CUT":
            shapes.append((layer.getName(), _rect_xy(rect)))
    if required and not shapes:
        raise AnalogOdbError(f"{owner}: actual ITerm has no inspectable conductor geometry")
    return shapes


def _bterm_metal_shapes(bterm, owner, required):
    shapes = []
    for bpin in bterm.getBPins():
        for box in bpin.getBoxes():
            layer = box.getTechLayer()
            if layer is not None and _enum_name(layer.getType()).upper() != "CUT":
                shapes.append((layer.getName(), _rect_xy(box)))
    if required and not shapes:
        raise AnalogOdbError(f"{owner}: actual BTerm has no inspectable conductor geometry")
    return shapes


def _geometry_regions(shapes, pya):
    regions = defaultdict(pya.Region)
    for layer, rect in shapes:
        x0, y0, x1, y1 = rect
        if x0 < x1 and y0 < y1:
            regions[layer].insert(pya.Box(int(x0), int(y0), int(x1), int(y1)))
    for region in regions.values():
        region.merge()
    return regions


def _route_layer_metadata(tech, metadata, decoded):
    pdk = metadata["pins"][0][0].macro.pdk
    layers = physical_layers(pdk)
    known_layers = dict(layers["metals"])
    known_layers.update(layers["vias"])
    names = {path["layer"] for path in decoded["paths"]}
    names.update(layer for via in decoded["vias"] for layer, _ in via["boxes"])
    result = {}
    for name in sorted(names):
        layer = tech.findLayer(name)
        if layer is None:
            raise AnalogOdbError(f"{metadata['contract'].name}: actual geometry references absent layer {name!r}")
        result[name] = _actual_layer_metadata(layer, known_layers, pdk)
    return result

def _check_route_less_supply_proof(block, contracts):
    import pya

    for net_name, metadata in contracts.items():
        electrical_type = metadata["contract"].electrical_type
        if electrical_type not in {"supply", "ground"} or metadata["routing"] is not None:
            continue
        net = block.findNet(net_name)
        if net is None:
            raise AnalogOdbError(f"{net_name}: route-less supply net is absent")
        decoded = _decode_net_wires(net)
        graph = _metal_component_graph(block, net, decoded, pya)
        if not graph["components"]:
            raise AnalogOdbError(f"{net_name}: no inspectable physical PDN conductor geometry")
        if not metadata["pins"]:
            raise AnalogOdbError(f"{net_name}: route-less supply has no bound macro ITerms to prove")

        macro_term_roots = []
        for instance, pin in metadata["pins"]:
            actual = block.findInst(instance.name)
            iterm = actual.findITerm(pin.lef_name()) if actual is not None else None
            if iterm is None or iterm.getNet() is None or iterm.getNet().getName() != net_name:
                raise AnalogOdbError(f"{net_name}: bound macro ITerm {instance.name}:{pin.lef_name()} is not connected")
            shapes = _iterm_metal_shapes(
                iterm, f"{net_name}:{instance.name}:{pin.lef_name()}", required=True
            )
            nodes = _component_nodes(graph, shapes)
            roots = {graph["find"](node) for node in nodes}
            if not roots:
                raise AnalogOdbError(
                    f"{net_name}: actual PDN conductor does not overlap macro ITerm {instance.name}:{pin.lef_name()}"
                )
            macro_term_roots.append((f"{instance.name}:{pin.lef_name()}", roots))

        expected_bterm_kind = "POWER" if electrical_type == "supply" else "GROUND"
        bterm_roots = []
        matching_bterms = False
        for bterm in net.getBTerms():
            actual_kind = _enum_name(bterm.getSigType()).upper()
            if actual_kind in {"POWER", "GROUND"} and actual_kind != expected_bterm_kind:
                raise AnalogOdbError(
                    f"{net_name}: actual PG BTerm {bterm.getName()!r} has kind {actual_kind}, "
                    f"expected {expected_bterm_kind}"
                )
            if actual_kind != expected_bterm_kind:
                continue
            matching_bterms = True
            shapes = _bterm_metal_shapes(bterm, f"{net_name}:{bterm.getName()}", required=True)
            nodes = _component_nodes(graph, shapes)
            roots = {graph["find"](node) for node in nodes}
            if roots:
                bterm_roots.append((bterm.getName(), roots))
        if not matching_bterms:
            raise AnalogOdbError(f"{net_name}: no actual {expected_bterm_kind} BTerm is connected to the net")
        if not bterm_roots:
            raise AnalogOdbError(f"{net_name}: actual {expected_bterm_kind} BTerm geometry misses PDN conductor")

        connected = [
            bterm_name
            for bterm_name, roots in bterm_roots
            if all(macro_roots & roots for _, macro_roots in macro_term_roots)
        ]
        if not connected:
            missing = [
                name for name, roots in macro_term_roots
                if not any(roots & bterm_roots_for_term for _, bterm_roots_for_term in bterm_roots)
            ]
            if missing:
                raise AnalogOdbError(
                    f"{net_name}: actual PG BTerm conductor is disconnected from macro ITerm(s) {missing}"
                )
            raise AnalogOdbError(
                f"{net_name}: no single actual {expected_bterm_kind} BTerm component connects every bound macro ITerm"
            )


def _check_route_obstructions(block, net, decoded):
    for layer_name, rect in sorted(set(_wire_boxes(decoded))):
        if not _has_obstruction(block, layer_name, rect):
            raise AnalogOdbError(
                f"{net.getName()}: sensitive {layer_name} geometry {rect} has no persistent block obstruction"
            )



def _check_fixed_route_structure(block, instances, contracts, macro_views):
    """Check the fixed-route graph and its persistence without claiming DRC proof."""
    import pya

    dbu = _database_units(block)
    tech = block.getTech()
    _, bindings = _route_bindings(block, contracts)
    evidence = {}
    for net_name, metadata in contracts.items():
        if metadata["routing"] is None:
            continue
        topology, iterms, bterms = bindings[net_name]
        net = block.findNet(net_name)
        if net is None:
            raise AnalogOdbError(f"{net_name}: routed net is absent")
        _validate_route_endpoints(net_name, topology, iterms, bterms)
        decoded = _decode_net_wires(net, exact=True)
        if not decoded["paths"] or _enum_name(net.getWireType()).upper() != "FIXED":
            raise AnalogOdbError(f"{net_name}: actual fixed route was lost")
        _match_decoded_route(net_name, topology, decoded, iterms, bterms)
        _check_route_obstructions(block, net, decoded)
        _check_route_port_status(block, metadata)
        _check_macro_obs(block, instances, decoded, macro_views, dbu)
        _prove_metal_components(block, net, topology, _endpoint_metal_shapes(
            topology, iterms, bterms), decoded, pya)
        evidence[net_name] = {
            "wire_type": _enum_name(net.getWireType()),
            "segments": [
                {
                    "layer": path["layer"],
                    "width_dbu": path["width"],
                    "points_dbu": [list(point) for point in path["points"]],
                    "wire_type": path["wire_type"],
                }
                for path in decoded["paths"]
            ],
            "vias": [
                {"name": via["name"], "at_dbu": list(via["at"]), "cut_boxes": via["cut_boxes"]}
                for via in decoded["vias"]
            ],
            "endpoints": _endpoint_evidence(topology, iterms, bterms),
            "electrical": _electrical_evidence(topology),
            "layer_metadata": _route_layer_metadata(tech, metadata, decoded),
            "component_proof": None,
        }
    return evidence


def _endpoint_evidence(topology, iterms, bterms):
    rows = []
    for endpoint in topology.endpoints:
        if endpoint.kind == "iterm":
            actual = _physical_iterm_name(iterms[endpoint.name])
        else:
            actual = bterms[endpoint.name].getName()
        rows.append({
            "kind": endpoint.kind,
            "declared": endpoint.name,
            "actual": actual,
            "layer": endpoint.layer,
            "at_dbu": list(endpoint.at),
        })
    return rows


def _electrical_evidence(topology):
    return {
        "length_dbu": topology.length(),
        "width_profile": [[layer, width] for layer, width in topology.width_profile()],
        "resistance_ohm": topology.resistance(),
        "constraints": {
            key: (value if not isinstance(value, dict) else dict(value))
            for key, value in topology.constraints.items()
        },
    }


def _endpoint_metal_shapes(topology, iterms, bterms):
    entries = []
    for endpoint in topology.endpoints:
        if endpoint.kind == "iterm":
            iterm = iterms[endpoint.name]
            shapes = _iterm_metal_shapes(iterm, _physical_iterm_name(iterm), required=True)
        else:
            shapes = _bterm_metal_shapes(bterms[endpoint.name], endpoint.name, required=True)
        entries.append((endpoint.name, shapes, endpoint.layer))
    return entries


def _check_route_port_status(block, metadata):
    dbu = _database_units(block)
    for name, port in metadata["routing"]["ports"].items():
        declared = tuple(_dbu_coordinate(value, dbu, f"{name} port coordinate") for value in port["rect"])
        bterm = block.findBTerm(name)
        if bterm is None or not _rect_in_bterm(bterm, port["layer"], declared):
            raise AnalogOdbError(f"{metadata['contract'].name}: actual fixed BTerm port geometry was lost")
        found = False
        for layer, rect, bpin in _bterm_rectangles(bterm):
            if layer == port["layer"] and _rect_contains(rect, declared):
                status = _enum_name(bpin.getPlacementStatus()).upper()
                if status not in {"FIRM", "LOCKED"}:
                    raise AnalogOdbError(f"{name}: actual BPin placement status {status!r} is not fixed")
                found = True
                break
        if not found:
            raise AnalogOdbError(f"{name}: actual fixed BPin does not contain the declared port geometry")


def _match_decoded_route(net_name, topology, decoded, iterms, bterms):
    expected = []
    for chain in topology.chains():
        for segment, points in chain:
            expected.append((segment.layer, segment.width, tuple(points)))
    actual = [(path["layer"], path["width"], tuple(path["points"])) for path in decoded["paths"]]
    if sorted(actual) != sorted(expected):
        raise AnalogOdbError(
            f"{net_name}: actual dbWire paths differ from the explicit fixed-route graph "
            f"({len(actual)} path(s) in the database, {len(expected)} declared)"
        )
    for path in decoded["paths"]:
        if path["wire_type"].upper() != "FIXED":
            raise AnalogOdbError(f"{net_name}: sensitive route segment lost FIXED wire type")
    if Counter((via.name, via.at) for via in topology.vias) != Counter(
        (via["name"], via["at"]) for via in decoded["vias"]
    ):
        raise AnalogOdbError(f"{net_name}: actual via/cut sequence differs from the explicit route contract")
    if decoded.get("rects") or decoded.get("special_boxes"):
        raise AnalogOdbError(f"{net_name}: actual wire contains uncontracted RECT/SWire geometry")
    expected_terminals = set()
    for endpoint in topology.iterm_endpoints():
        expected_terminals.add(("iterm", _physical_iterm_name(iterms[endpoint.name])))
    for endpoint in topology.bterm_endpoints():
        expected_terminals.add(("bterm", bterms[endpoint.name].getName()))
    if set(decoded["terminals"]) != expected_terminals:
        raise AnalogOdbError(
            f"{net_name}: actual dbWire terminals {sorted(decoded['terminals'])} differ from "
            f"the declared endpoint set {sorted(expected_terminals)}"
        )


def _decode_net_wires(net, *, exact=False):
    decoded = {"paths": [], "vias": [], "terminals": [], "rects": [], "segment_boxes": []}
    wire = net.getWire()
    if wire is not None:
        import odb
        decoder = odb.dbWireDecoder()
        decoder.begin(wire)
        current = None
        current_layer = None
        rule_width = last_point = last_extension = None

        def finish_path():
            nonlocal current
            if current is not None:
                decoded["paths"].append(current)
                current = None

        def start_path(layer, wire_type):
            if layer is None:
                raise AnalogOdbError(f"{net.getName()}: dbWireDecoder path has no actual layer")
            return {
                "layer": layer.getName(),
                "width": int(layer.getWidth()),
                "wire_type": wire_type,
                "points": [],
            }

        while True:
            opcode = decoder.next()
            if opcode == decoder.END_DECODE:
                break
            if opcode in {decoder.PATH, decoder.JUNCTION, decoder.SHORT, decoder.VWIRE}:
                if exact and opcode != decoder.PATH:
                    raise AnalogOdbError(f"{net.getName()}: branched or virtual path on explicit fixed route")
                finish_path()
                current_layer = decoder.getLayer()
                current = start_path(current_layer, _enum_name(decoder.getWireType()))
                rule_width = last_point = last_extension = None
            elif opcode in {decoder.POINT, decoder.POINT_EXT}:
                if current is None:
                    raise AnalogOdbError(f"{net.getName()}: dbWireDecoder point has no path")
                extension = None
                if opcode == decoder.POINT_EXT:
                    if exact:
                        raise AnalogOdbError(f"{net.getName()}: extended dbWire point on explicit fixed route")
                    x, y, extension = decoder.getPoint_ext()
                    point = (x, y)
                else:
                    point = _point_xy(decoder.getPoint())
                if last_point is not None and (
                    point != last_point or (extension is None and last_extension is None)
                ):
                    width = current["width"]
                    if rule_width is None and point != last_point:
                        direction = _enum_name(current_layer.getDirection())
                        wrong_way = (point[0] == last_point[0] and direction == "HORIZONTAL"
                                     or point[1] == last_point[1] and direction == "VERTICAL")
                        if wrong_way:
                            width = int(current_layer.getWrongWayWidth())
                    endcap = current["width"] // 2
                    bounds = _segment_rect(
                        last_point, point, width // 2,
                        endcap if last_extension is None else last_extension,
                        endcap if extension is None else extension,
                    )
                    decoded["segment_boxes"].append((current["layer"], bounds))
                if point != last_point:
                    current["points"].append(point)
                elif exact:
                    raise AnalogOdbError(f"{net.getName()}: repeated dbWire point on explicit fixed route")
                last_point, last_extension = point, extension
            elif opcode == decoder.RECT:
                if current is None or last_point is None:
                    raise AnalogOdbError(f"{net.getName()}: dbWireDecoder RECT has no actual path/location")
                # The pinned SWIG getRect requires unbound C++ int& outputs.
                # OpenDB stores the four relative offsets at this opcode index.
                index = decoder.getJunctionId()
                dx0, dy0, dx1, dy1 = (wire.getData(index + offset) for offset in range(4))
                x, y = last_point
                decoded["rects"].append((current["layer"], (x + dx0, y + dy0, x + dx1, y + dy1)))
            elif opcode == decoder.RULE:
                rule = decoder.getRule()
                if current is None or rule is None or int(rule.getWidth()) <= 0:
                    raise AnalogOdbError(f"{net.getName()}: cannot inspect actual non-default wire width")
                rule_width = current["width"] = int(rule.getWidth())
            elif opcode in {decoder.TECH_VIA, decoder.VIA}:
                via = decoder.getTechVia() if opcode == decoder.TECH_VIA else decoder.getVia()
                if via is None or last_point is None or current is None:
                    raise AnalogOdbError(f"{net.getName()}: dbWireDecoder via has no actual path/location")
                decoded["vias"].append(_decode_via(via, last_point))
                previous_layer = current["layer"]
                bottom = _via_layer(via, "getBottomLayer").getName()
                top = _via_layer(via, "getTopLayer").getName()
                current_layer = decoder.getLayer()
                if current_layer is None or (previous_layer, current_layer.getName()) not in {
                    (bottom, top), (top, bottom),
                }:
                    raise AnalogOdbError(f"{net.getName()}: actual via is disconnected from decoded path layer")
                wire_type = current["wire_type"]
                finish_path()
                current = start_path(current_layer, wire_type)
                if rule_width is not None:
                    current["width"] = rule_width
                current["points"].append(last_point)
                last_extension = None
            elif opcode == decoder.ITERM:
                decoded["terminals"].append(("iterm", _physical_iterm_name(decoder.getITerm())))
            elif opcode == decoder.BTERM:
                decoded["terminals"].append(("bterm", decoder.getBTerm().getName()))
            else:
                raise AnalogOdbError(f"{net.getName()}: unsupported dbWireDecoder opcode {opcode!r}")
        finish_path()

    # Special-wire boxes are actual OpenDB geometry too; inspect every sbox,
    # including cuts and special vias, instead of treating an SWire as proof.
    for swire in net.getSWires():
        for sbox in _special_boxes(swire):
            via = _optional_call(sbox, "getTechVia")
            if via is None:
                via = _optional_call(sbox, "getBlockVia")
            if via is not None:
                decoded["vias"].append(_decode_via(via, _special_via_location(sbox)))
            else:
                layer = _optional_call(sbox, "getTechLayer")
                if layer is None:
                    raise AnalogOdbError(f"{net.getName()}: cannot inspect actual SWire box layer")
                decoded.setdefault("special_boxes", []).append((layer.getName(), _rect_xy(sbox)))
    return decoded


def _special_boxes(swire):
    for method in ("getWires", "getBoxes", "getSWires"):
        value = _optional_call(swire, method)
        if value is not None:
            try:
                return list(value)
            except TypeError:
                pass
    raise AnalogOdbError("locked OpenDB does not expose actual dbSWire boxes")


def _special_via_location(sbox):
    point = _optional_call(sbox, "getViaXY")
    if point is None:
        raise AnalogOdbError("cannot locate actual special via from its dbSBox")
    return _point_xy(point)

def _decode_via(via, at):
    boxes = _via_boxes(via, at)
    bottom = _via_layer(via, "getBottomLayer").getName()
    top = _via_layer(via, "getTopLayer").getName()
    cuts = [(layer, rect) for layer, rect in boxes if _layer_is_cut(via, layer)]
    if not cuts:
        raise AnalogOdbError(f"actual via {via.getName()!r} has no inspectable cut geometry")
    metal = [(layer, rect) for layer, rect in boxes if layer in {bottom, top}]
    bottom_boxes = [rect for layer, rect in metal if layer == bottom]
    top_boxes = [rect for layer, rect in metal if layer == top]
    if not bottom_boxes or not top_boxes:
        raise AnalogOdbError(f"actual via {via.getName()!r} lacks bottom/top conductor landing geometry")
    for _, cut in cuts:
        if not any(_rectangles_overlap(cut, rect) for rect in bottom_boxes):
            raise AnalogOdbError(f"actual via {via.getName()!r} cut misses bottom conductor landing")
        if not any(_rectangles_overlap(cut, rect) for rect in top_boxes):
            raise AnalogOdbError(f"actual via {via.getName()!r} cut misses top conductor landing")
    return {
        "name": via.getName(), "at": tuple(at), "bottom": bottom, "top": top,
        "boxes": boxes, "cut_boxes": [(layer, list(rect)) for layer, rect in cuts],
    }


def _via_boxes(via, at):
    boxes = _optional_call(via, "getBoxes")
    if boxes is None:
        raise AnalogOdbError(f"actual via {via.getName()!r} has no inspectable boxes")
    result = []
    for box in boxes:
        layer = _optional_call(box, "getTechLayer")
        if layer is None:
            continue
        x0, y0, x1, y1 = _rect_xy(box)
        result.append((layer.getName(), (x0 + at[0], y0 + at[1], x1 + at[0], y1 + at[1])))
    if not result:
        raise AnalogOdbError(f"actual via {via.getName()!r} has no physical boxes")
    return result


def _layer_is_cut(via, layer_name):
    for box in _optional_call(via, "getBoxes") or ():
        layer = _optional_call(box, "getTechLayer")
        if layer is not None and layer.getName() == layer_name:
            return _enum_name(layer.getType()).upper() == "CUT"
    return False


def _metal_component_graph(block, net, decoded, pya):
    tech = block.getTech()
    shapes = _decoded_conductor_shapes(tech, decoded)
    by_layer = defaultdict(list)
    for layer, rect in shapes:
        by_layer[layer].append(rect)

    components = {}
    for layer, rectangles in by_layer.items():
        region = pya.Region()
        for x0, y0, x1, y1 in rectangles:
            if x0 < x1 and y0 < y1:
                region.insert(pya.Box(int(x0), int(y0), int(x1), int(y1)))
        region.merge()
        components[layer] = list(region.each_merged())

    keys = [(layer, index) for layer, polygons in components.items() for index in range(len(polygons))]
    parent = {key: key for key in keys}

    def find(key):
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    def union(left, right):
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    def overlaps(layer, rect):
        x0, y0, x1, y1 = rect
        if x0 >= x1 or y0 >= y1:
            return []
        region = pya.Region(pya.Box(int(x0), int(y0), int(x1), int(y1)))
        return [
            (layer, index)
            for index, polygon in enumerate(components.get(layer, ()))
            if not (pya.Region(polygon) & region).is_empty()
        ]

    for via in decoded["vias"]:
        for _, cut_rect in via["cut_boxes"]:
            bottom_hits = overlaps(via["bottom"], cut_rect)
            top_hits = overlaps(via["top"], cut_rect)
            if not bottom_hits or not top_hits:
                raise AnalogOdbError(
                    f"{net.getName()}: actual via {via['name']!r} cut has a missing bottom/top conductor landing"
                )
            for lower in bottom_hits:
                for upper in top_hits:
                    union(lower, upper)

    return {"components": components, "find": find, "overlaps": overlaps}


def _component_nodes(graph, shapes, layer_name=None):
    nodes = set()
    for layer, rect in shapes:
        if layer_name is not None and layer != layer_name:
            continue
        nodes.update(graph["overlaps"](layer, rect))
    return nodes


def _prove_metal_components(block, net, topology, entries, decoded, pya):
    """Require actual route conductor to join every declared endpoint."""
    graph = _metal_component_graph(block, net, decoded, pya)
    anchored = []
    for name, shapes, layer in entries:
        nodes = _component_nodes(graph, shapes, layer)
        if not nodes:
            raise AnalogOdbError(
                f"{net.getName()}: actual route conductor does not overlap the geometry of {name!r}"
            )
        anchored.append((name, {graph["find"](node) for node in nodes}))
    if not anchored:
        return
    first_name, first_roots = anchored[0]
    for name, roots in anchored[1:]:
        if not (first_roots & roots):
            raise AnalogOdbError(
                f"{net.getName()}: actual wire/via component does not join {first_name!r} and {name!r}"
            )


def _instance_obstructions(inst, lef_path, dbu):
    """Return actual transformed macro OBS verified against its loaded LEF."""
    import odb

    master = inst.getMaster()
    if list(master.getPolygonObstructions()):
        raise AnalogOdbError(f"{inst.getName()}: polygonal macro OBS cannot be inspected as rectangles")
    lef_obstructions = lef_obs_rects(Path(lef_path).read_text(encoding="utf-8"))
    expected = []
    for layer_name, rectangles in lef_obstructions.items():
        for values in rectangles:
            rect = tuple(_dbu_coordinate(value, dbu, f"{inst.getName()} {layer_name} OBS") for value in values)
            expected.append((layer_name, rect))
    actual_rectangles = [
        (obstruction.getTechLayer().getName(), _rect_xy(obstruction))
        for obstruction in master.getObstructions()
    ]
    if Counter(expected) != Counter(actual_rectangles):
        raise AnalogOdbError(
            f"{inst.getName()}: actual OpenDB macro OBS rectangles differ from the loaded normalized LEF"
        )

    transform = inst.getTransform()
    transformed = []
    for layer_name, (x0, y0, x1, y1) in expected:
        points = []
        for x, y in ((x0, y0), (x0, y1), (x1, y0), (x1, y1)):
            point = odb.Point(x, y)
            transform.apply(point)
            points.append(_point_xy(point))
        xs = [point[0] for point in points]
        ys = [point[1] for point in points]
        transformed.append((layer_name, (min(xs), min(ys), max(xs), max(ys))))
    return transformed


def _check_macro_obs(block, instances, decoded, macro_views, dbu):
    route_shapes = _decoded_conductor_shapes(block.getTech(), decoded)
    for expected in instances:
        actual = block.findInst(expected.name)
        lef_path = macro_views[expected.macro.cell]["lef"][0]
        for obs_layer, obs_rect in _instance_obstructions(actual, lef_path, dbu):
            for route_layer, route_rect in route_shapes:
                if route_layer == obs_layer and _rectangles_overlap(route_rect, obs_rect):
                    raise AnalogOdbError(
                        f"{expected.name}: actual fixed route overlaps transformed macro OBS "
                        f"on {obs_layer}: {route_rect} vs {obs_rect}"
                    )



def _rectangles_overlap(left, right):
    return max(left[0], right[0]) < min(left[2], right[2]) and max(left[1], right[1]) < min(left[3], right[3])


def _layer_is_cut_name(tech, name):
    layer = tech.findLayer(name)
    return layer is not None and _enum_name(layer.getType()).upper() == "CUT"


def _export_facts(block, instances, contracts, macro_views):
    dbu = _database_units(block)
    actual_instances = []
    placements = []
    for instance in instances:
        actual = block.findInst(instance.name)
        origin = _point_xy(actual.getLocation())
        logical_bindings = {}
        pin_rectangles = {}
        layer_metadata = {}
        layer_table = physical_layers(instance.macro.pdk)["metals"]
        for pin in instance.macro.pins:
            physical_name = pin.lef_name()
            iterm = actual.findITerm(physical_name)
            net = iterm.getNet()
            if net is None:
                net_name = None
            else:
                net_name = net.getName()
            logical_bindings[pin.name] = {
                "lef_pin": physical_name,
                "net": net_name,
                "electrical_type": pin.electrical_type,
                "role": pin.role,
                "policies": sorted(pin.policies),
            }
            geometries = {}
            for layer, rect in iterm.getGeometries():
                layer_name = layer.getName()
                metadata = _actual_layer_metadata(layer, layer_table, instance.macro.pdk)
                layer_metadata[layer_name] = metadata
                x0, y0, x1, y1 = _rect_xy(rect)
                geometries.setdefault(layer_name, []).append([
                    x0 / dbu, y0 / dbu, x1 / dbu, y1 / dbu,
                ])
            pin_rectangles[pin.name] = geometries
        origin_um = [origin[0] / dbu, origin[1] / dbu]
        actual_instances.append({
            "name": actual.getName(),
            "master": actual.getMaster().getName(),
            "origin_um": origin_um,
            "orientation": _orientation_name(actual.getOrient()),
            "bindings": logical_bindings,
        })
        placements.append({
            "name": actual.getName(),
            "master": actual.getMaster().getName(),
            "origin_um": origin_um,
            "orientation": _orientation_name(actual.getOrient()),
            "gds": str(macro_views[instance.macro.cell]["gds"][0]),
            "pins": pin_rectangles,
            "layers": layer_metadata,
        })

    nets = []
    boundary_nets = {}
    for net_name, metadata in sorted(contracts.items()):
        net = block.findNet(net_name)
        if net is None:
            raise AnalogOdbError(f"expected actual dbNet {net_name!r} is absent while exporting evidence")
        iterms = []
        for iterm in net.getITerms():
            inst_name = iterm.getInst().getName()
            pin_name = iterm.getMTerm().getName()
            iterms.append(f"{inst_name}:{pin_name}")
        bterms = [term.getName() for term in net.getBTerms()]
        terminals = sorted(set(iterms + bterms))
        nets.append({
            "name": net.getName(),
            "kind": _enum_name(net.getSigType()),
            "electrical_type": metadata["contract"].electrical_type,
            "role": metadata["contract"].role,
            "policies": sorted(metadata["policies"]),
            "iterms": sorted(iterms),
            "bterms": sorted(bterms),
        })
        if metadata["contract"].electrical_type not in {"supply", "ground"}:
            boundary_nets[net.getName()] = terminals
    return actual_instances, nets, boundary_nets, placements


def _actual_layer_metadata(layer, known_layers, pdk):
    name = layer.getName()
    if name in known_layers:
        gds_layer, purpose = known_layers[name]
        return {"gds": int(gds_layer), "purpose": int(purpose)}
    gds_layer = _optional_int(layer, ("getGdsLayerNum", "getGdsLayer"))
    purpose = _optional_int(layer, ("getGdsDatatype", "getGdsDatatypeNum"))
    if gds_layer is None or purpose is None:
        raise AnalogOdbError(f"{pdk}: actual layer {name!r} has no verified GDS layer metadata")
    return {"gds": gds_layer, "purpose": purpose}


def _physical_iterm_name(iterm):
    instance = iterm.getInst().getName()
    mterm = iterm.getMTerm()
    return f"{instance}:{mterm.getName()}"


def _database_units(block):
    value = int(block.getDefUnits())
    if value <= 0:
        raise AnalogOdbError("actual block has invalid DEF database units")
    return value


def _dbu_coordinate(value, dbu, label):
    number = _finite(value, label)
    scaled = number * dbu
    rounded = round(scaled)
    if abs(scaled - rounded) > 1e-6:
        raise AnalogOdbError(f"{label}={number:g} um is not representable on actual DBU grid {dbu}")
    return int(rounded)


def _dbu_points(points, dbu, owner):
    return [
        (_dbu_coordinate(point[0], dbu, f"{owner} x"), _dbu_coordinate(point[1], dbu, f"{owner} y"))
        for point in points
    ]


def _segment_rect(first, second, half_width, first_extension, second_extension):
    x0, y0 = first
    x1, y1 = second
    if first == second:
        return (x0 - half_width, y0 - half_width, x0 + half_width, y0 + half_width)
    if x0 == x1:
        low, high = (y0 - first_extension, y1 + second_extension) if y0 < y1 else (
            y1 - second_extension, y0 + first_extension
        )
        return (x0 - half_width, low, x0 + half_width, high)
    if y0 == y1:
        low, high = (x0 - first_extension, x1 + second_extension) if x0 < x1 else (
            x1 - second_extension, x0 + first_extension
        )
        return (low, y0 - half_width, high, y0 + half_width)
    raise AnalogOdbError("cannot construct metal polygon for a non-orthogonal segment")


def _point_in_rect(point, rect):
    return rect[0] <= point[0] <= rect[2] and rect[1] <= point[1] <= rect[3]


def _rect_xy(rect):
    return tuple(int(_call_value(rect, name)) for name in ("xMin", "yMin", "xMax", "yMax"))


def _point_xy(point):
    if isinstance(point, (tuple, list)) and len(point) >= 2:
        return int(point[0]), int(point[1])
    return int(_call_value(point, "x")), int(_call_value(point, "y"))


def _transformed_master_bbox(inst, x, y, width, height):
    orient = _orientation_name(inst.getOrient())
    if orient in {"R90", "R270", "MXR90", "MYR90"}:
        return (x, y, x + height, y + width)
    return (x, y, x + width, y + height)


def _orientation_name(value):
    name = _enum_name(value).upper()
    try:
        return _ORIENTATIONS[name]
    except KeyError:
        raise AnalogOdbError(f"unsupported actual OpenDB orientation {name!r}") from None


def _enum_name(value):
    text = str(value)
    return text.rsplit(".", 1)[-1].strip().rstrip(">'")


def _required_path(request, field):
    value = request.get(field)
    if not isinstance(value, (str, Path)) or not str(value):
        raise ValueError(f"request field {field!r} must be a non-empty path")
    return Path(value).expanduser().resolve()


def _coordinate_pair(value, label):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError(f"{label} must contain x and y")
    return tuple(_finite(number, label) for number in value)


def _positive_number(value, label):
    number = _finite(value, label)
    if number <= 0:
        raise ValueError(f"{label} must be positive")
    return number


def _finite(value, label):
    if isinstance(value, bool):
        raise ValueError(f"{label} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{label} must be numeric") from error
    if not math.isfinite(number):
        raise ValueError(f"{label} must be finite")
    return number


def _optional_int(obj, method_names):
    for name in method_names:
        method = getattr(obj, name, None)
        if callable(method):
            try:
                return int(method())
            except (TypeError, ValueError, RuntimeError):
                continue
    return None


def _optional_call(obj, method_name):
    method = getattr(obj, method_name, None)
    if not callable(method):
        return None
    try:
        return method()
    except (TypeError, RuntimeError):
        return None


def _call_value(obj, method_name):
    value = getattr(obj, method_name, None)
    if callable(value):
        return value()
    if value is not None:
        return value
    raise AnalogOdbError(f"actual OpenDB object has no {method_name} coordinate")


def _write_report(path, report):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except Exception:
        # A report-write error must not mask the original invariant failure.
        if not report.get("errors"):
            raise


def main(argv=None):
    parser = argparse.ArgumentParser(description="Apply and verify analog macro constraints in an actual OpenDB.")
    parser.add_argument("request", type=Path, help="phase-2 analog ODB request JSON")
    args = parser.parse_args(argv)
    try:
        run(args.request)
    except Exception as error:
        print(f"analog ODB {args.request}: {type(error).__name__}: {error}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
