"""The fixed-route contract is an endpoint set + graph + electrical constraints.

These are pure-Python checks: they run before any database exists, which is the
point of the model (a route is validated as a topology, not as one ITerm and one
BTerm).
"""

import pytest

from litex_tapeout.flow.analog_topology import (
    AnalogTopologyError,
    parse,
    validate_schema,
)

DBU = 1000  # DBU per micron for the pinned PDK


def legacy_route(**overrides):
    route = {
        "segments": [
            {"layer": "Metal1", "width": 0.16, "points": [[30.5, 30.5], [32.0, 30.5]]},
            {"layer": "Metal2", "width": 0.20, "points": [[32.0, 30.5], [40.0, 30.5]]},
        ],
        "vias": [{"name": "Via1_s", "at": [32.0, 30.5]}],
        "ports": {"vref": {"layer": "Metal2", "rect": [39.8, 30.3, 40.2, 30.7]}},
    }
    route.update(overrides)
    return route


def legacy_topology(**overrides):
    return parse("N_REF", legacy_route(**overrides), DBU,
                 bound_iterms=(("u_bandgap", "vref"),))


# -- backward compatibility ---------------------------------------------------

def test_single_endpoint_contract_derives_its_endpoint_set():
    topology = legacy_topology()
    assert topology.check_graph() is True
    assert topology.endpoint_set() == {("iterm", "u_bandgap:vref"), ("bterm", "vref")}
    assert topology.declared_endpoints is False
    assert topology.length() == 9500  # DBU: 1.5 um + 8 um
    assert len(topology.chains()) == 1


def test_single_endpoint_contract_still_needs_one_port():
    with pytest.raises(AnalogTopologyError, match="exactly one"):
        parse("N_REF", legacy_route(ports={}), DBU, bound_iterms=(("u_bandgap", "vref"),))


def test_several_iterms_require_an_explicit_endpoint_set():
    with pytest.raises(AnalogTopologyError, match="must declare routing.endpoints"):
        parse("N_REF", legacy_route(), DBU,
              bound_iterms=(("u_bandgap", "vref"), ("u_adc", "vref_in")))


# -- the new shape: a reference driving several consumers ---------------------

def fanout_route(**overrides):
    """One source, two consumers, one off-chip landing, plus a shield net."""
    route = {
        "segments": [
            # source -> branch
            {"layer": "Metal2", "width": 0.20, "points": [[10.0, 10.0], [20.0, 10.0]]},
            # branch -> first consumer (same layer, T-junction at 20,10)
            {"layer": "Metal3", "width": 0.20, "points": [[20.0, 10.0], [20.0, 20.0]]},
            # branch -> second consumer plus off-chip landing
            {"layer": "Metal2", "width": 0.20, "points": [[20.0, 10.0], [35.0, 10.0]]},
            {"layer": "Metal3", "width": 0.20, "points": [[35.0, 10.0], [45.0, 10.0]]},
        ],
        "vias": [
            {"name": "Via2_s", "at": [20.0, 10.0]},
            {"name": "Via2_s", "at": [35.0, 10.0]},
        ],
        "ports": {
            "vref_pad": {"layer": "Metal3", "rect": [44.8, 9.8, 45.2, 10.2]},
            "vref_mon": {"layer": "Metal3", "rect": [19.8, 19.8, 20.2, 20.2]},
        },
        "endpoints": [
            {"kind": "iterm", "name": "u_bandgap:vref", "layer": "Metal2", "at": [10.0, 10.0]},
            {"kind": "iterm", "name": "u_adc:vref_in", "layer": "Metal3", "at": [45.0, 10.0]},
            {"kind": "iterm", "name": "u_ldo:vref_in", "layer": "Metal3", "at": [20.0, 20.0]},
            {"kind": "bterm", "name": "vref_pad", "layer": "Metal3", "at": [45.0, 10.0]},
        ],
        "constraints": {
            "min_width": {"Metal2": 0.20, "Metal3": 0.20},
            "max_length_um": 100.0,
            "max_resistance_ohm": 50.0,
            "sheet_resistance_ohm": {"Metal2": 0.10, "Metal3": 0.09},
        },
    }
    route.update(overrides)
    return route


FANOUT_BINDINGS = (("u_bandgap", "vref"), ("u_adc", "vref_in"), ("u_ldo", "vref_in"))


def build(route, bindings=FANOUT_BINDINGS, others=None, net="N_REF"):
    """Parse and prove a contract the way the ODB engine does."""
    topology = parse(net, route, DBU, bound_iterms=bindings)
    topology.check_graph()
    topology.check_electrical(other_topologies=others or {})
    return topology


def test_fanout_contract_models_source_branches_and_landings():
    topology = build(fanout_route())
    assert topology.check_graph() is True
    assert topology.check_electrical(other_topologies={"N_REF": topology}) is True
    assert topology.endpoint_set() == {
        ("iterm", "u_bandgap:vref"),
        ("iterm", "u_adc:vref_in"),
        ("iterm", "u_ldo:vref_in"),
        ("bterm", "vref_pad"),
    }
    # 10 + 10 + 15 + 10 microns of centreline, and a real resistance number
    assert topology.length() == 45000
    assert topology.resistance() == pytest.approx(0.10 * 10000 / 200 + 0.09 * 10000 / 200
                                                 + 0.10 * 15000 / 200 + 0.09 * 10000 / 200)
    # two branches: the through path and the consumer on the other layer
    assert len(topology.chains()) == 2


def test_each_endpoint_must_land_on_its_own_layer():
    route = fanout_route()
    route["endpoints"][1] = {"kind": "iterm", "name": "u_adc:vref_in",
                             "layer": "Metal2", "at": [45.0, 10.0]}
    with pytest.raises(AnalogTopologyError, match="is not on a Metal2 segment"):
        build(route)


def test_dangling_segment_end_is_rejected():
    route = fanout_route()
    route["segments"][1] = {"layer": "Metal3", "width": 0.20,
                            "points": [[20.0, 10.0], [20.0, 30.0]]}
    with pytest.raises(AnalogTopologyError, match="dangling end"):
        build(route)


def test_disconnected_graph_is_rejected():
    route = fanout_route()
    route["segments"][3] = {"layer": "Metal3", "width": 0.20,
                            "points": [[60.0, 10.0], [70.0, 10.0]]}
    route["ports"]["vref_pad"] = {"layer": "Metal3", "rect": [69.8, 9.8, 70.2, 10.2]}
    route["endpoints"][1] = {"kind": "iterm", "name": "u_adc:vref_in",
                             "layer": "Metal3", "at": [70.0, 10.0]}
    route["vias"] = [route["vias"][0]]
    with pytest.raises(AnalogTopologyError, match="disconnected components|dangling end"):
        build(route)


def test_cross_layer_contact_without_a_via_is_rejected():
    route = fanout_route()
    route["vias"] = [route["vias"][1]]
    with pytest.raises(AnalogTopologyError, match="without a via|unused or ineffective"):
        build(route)


def test_unused_via_is_rejected():
    route = fanout_route()
    route["vias"].append({"name": "Via3_s", "at": [35.0, 10.0]})
    with pytest.raises(AnalogTopologyError, match="unused or ineffective|multiple vias"):
        build(route)


def test_non_orthogonal_segment_is_rejected():
    route = fanout_route()
    route["segments"][0] = {"layer": "Metal2", "width": 0.20,
                            "points": [[10.0, 10.0], [20.0, 15.0]]}
    with pytest.raises(AnalogTopologyError, match="not orthogonal"):
        build(route)


def test_declared_endpoint_must_match_the_bound_iterms():
    with pytest.raises(AnalogTopologyError, match="miss the bound macro ITerm"):
        parse("N_REF", fanout_route(), DBU,
              bound_iterms=FANOUT_BINDINGS + (("u_amp", "vref_in"),))


def test_unbound_endpoint_is_rejected():
    route = fanout_route()
    route["endpoints"].append({"kind": "iterm", "name": "u_ghost:vref",
                               "layer": "Metal2", "at": [10.0, 10.0]})
    with pytest.raises(AnalogTopologyError, match="unbound macro ITerm"):
        build(route)


def test_duplicate_endpoint_is_rejected():
    route = fanout_route()
    route["endpoints"].append(dict(route["endpoints"][0]))
    with pytest.raises(AnalogTopologyError, match="declared twice"):
        validate_schema("N_REF", route)


def test_endpoint_outside_its_port_rectangle_is_rejected():
    route = fanout_route()
    route["ports"]["vref_pad"] = {"layer": "Metal3", "rect": [44.8, 9.8, 44.9, 10.2]}
    with pytest.raises(AnalogTopologyError, match="outside its declared port rectangle"):
        build(route)


# -- electrical constraints ---------------------------------------------------

def test_min_width_floor_is_enforced():
    route = fanout_route()
    route["constraints"]["min_width"] = {"Metal3": 0.30}
    with pytest.raises(AnalogTopologyError, match="below the Metal3 minimum"):
        build(route)


def test_length_budget_is_enforced():
    route = fanout_route()
    route["constraints"]["max_length_um"] = 30.0
    with pytest.raises(AnalogTopologyError, match="exceeds the declared budget"):
        build(route)


def test_resistance_budget_is_enforced():
    route = fanout_route()
    route["constraints"]["max_resistance_ohm"] = 1.0
    with pytest.raises(AnalogTopologyError, match="estimated resistance"):
        build(route)


def test_resistance_budget_needs_a_sheet_resistance():
    route = fanout_route()
    del route["constraints"]["sheet_resistance_ohm"]
    with pytest.raises(AnalogTopologyError, match="requires"):
        build(route)


def test_sheet_resistance_must_cover_every_layer():
    route = fanout_route()
    route["constraints"]["sheet_resistance_ohm"] = {"Metal2": 0.10}
    with pytest.raises(AnalogTopologyError, match="no entry for segment layer"):
        build(route)


def test_symmetry_requires_a_matching_partner():
    route = fanout_route()
    route["constraints"].update({"symmetrical_with": "N_REF_N", "symmetry_tolerance_um": 1.0})
    topology = parse("N_REF", route, DBU, bound_iterms=FANOUT_BINDINGS)
    with pytest.raises(AnalogTopologyError, match="no fixed-route contract"):
        topology.check_electrical(other_topologies={})
    twin = build(fanout_route(), net="N_REF_N", others={"N_REF": topology})
    topology.check_electrical(other_topologies={"N_REF": topology, "N_REF_N": twin})
    shorter = fanout_route()
    shorter["segments"][3] = {"layer": "Metal3", "width": 0.20,
                              "points": [[35.0, 10.0], [40.0, 10.0]]}
    shorter["ports"]["vref_pad"] = {"layer": "Metal3", "rect": [39.8, 9.8, 40.2, 10.2]}
    shorter["endpoints"][1] = {"kind": "iterm", "name": "u_adc:vref_in",
                               "layer": "Metal3", "at": [40.0, 10.0]}
    shorter["endpoints"][3] = {"kind": "bterm", "name": "vref_pad",
                               "layer": "Metal3", "at": [40.0, 10.0]}
    shorter["constraints"]["symmetrical_with"] = "N_REF"
    shorter["constraints"]["symmetry_tolerance_um"] = 1.0
    with pytest.raises(AnalogTopologyError, match="length differs from symmetrical partner"):
        build(shorter, net="N_REF_N", others={"N_REF": topology})


def test_shield_must_be_a_contract_and_not_itself():
    route = fanout_route()
    route["constraints"]["shield"] = "AVSS"
    topology = parse("N_REF", route, DBU, bound_iterms=FANOUT_BINDINGS)
    with pytest.raises(AnalogTopologyError, match="has no fixed-route contract"):
        topology.check_electrical(other_topologies={})
    topology.check_electrical(other_topologies={"N_REF": topology, "AVSS": topology})
    route["constraints"]["shield"] = "N_REF"
    with pytest.raises(AnalogTopologyError, match="cannot shield itself"):
        build(route)


# -- schema strictness --------------------------------------------------------

@pytest.mark.parametrize("field", ["shield_layers", "max_current_ma", "autoroute"])
def test_unknown_constraint_field_is_rejected(field):
    route = fanout_route()
    route["constraints"][field] = 1
    with pytest.raises(AnalogTopologyError, match="unsupported routing constraints"):
        validate_schema("N_REF", route)


def test_unknown_route_field_is_rejected():
    route = fanout_route()
    route["keepout"] = {}
    with pytest.raises(AnalogTopologyError, match="unsupported routing fields"):
        validate_schema("N_REF", route)


def test_endpoint_kind_is_checked():
    route = fanout_route()
    route["endpoints"][0]["kind"] = "pad"
    with pytest.raises(AnalogTopologyError, match="kind 'pad' is not one of"):
        validate_schema("N_REF", route)
