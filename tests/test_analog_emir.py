"""EMIR: the network is solved, so series/parallel vias and IR drop are real."""

import pytest

from litex_tapeout.flow import analog_emir, analog_erc
from litex_tapeout.sim.ngspice import NgSpice, available

TECH = {
    "layers": {
        "Metal1": {"routing": True, "width": 0.16, "resistance": None,
                   "dc_current_density": 1.0},
        "Metal2": {"routing": True, "width": 0.20, "resistance": None,
                   "dc_current_density": 2.0},
        "Via1": {"routing": False, "width": None, "resistance": 20.0,
                 "dc_current_density": 0.4},
    },
    "vias": {},
    "cuts": {"Via1": {"cut_area": 0.0361, "resistance": 20.0, "dc_current_density": 0.4}},
    "layer_order": ["Metal1", "Metal2"],
}

SHEET = {"Metal1": 0.1, "Metal2": 0.1}


def route(vias, segments=None):
    return {
        "segments": segments or [
            {"layer": "Metal1", "width": 0.16, "points": [[30.5, 30.5], [32.0, 30.5]]},
            {"layer": "Metal2", "width": 0.20, "points": [[32.0, 30.5], [40.0, 30.5]]},
        ],
        # a single top-level port drives the net, the macro terminal consumes it
        "vias": vias,
        "ports": {"AVDD": {"layer": "Metal2", "rect": [39.8, 30.3, 40.2, 30.7]}},
    }


def topology(vias, segments=None):
    from litex_tapeout.flow.analog_topology import parse
    return parse("AVDD", route(vias, segments), 1000, bound_iterms=[("u_bandgap", "vdd")])


def network(vias, *, current=0.004, segments=None):
    return analog_emir.build_network(topology(vias, segments),
                                     {"current_a": current, "sheet_resistance_ohm": SHEET},
                                     TECH)


ONE_VIA = [{"name": "Via1_s", "at": [32.0, 30.5]}]


def test_series_via_stack_carries_the_full_current_in_every_via():
    # two vias at *different* points of the path
    stacked = [{"name": "Via1_s", "at": [32.0, 30.5]},
               {"name": "Via1_s", "at": [36.0, 30.5]}]
    segments = [
        {"layer": "Metal1", "width": 0.16, "points": [[30.5, 30.5], [32.0, 30.5]]},
        {"layer": "Metal2", "width": 0.20, "points": [[32.0, 30.5], [36.0, 30.5]]},
        {"layer": "Metal1", "width": 0.16, "points": [[36.0, 30.5], [40.0, 30.5]]},
    ]
    solution = analog_emir.solve(network(stacked, segments=segments))
    vias = solution.via_currents()
    assert len(vias) == 2
    # each location carries the whole 4 mA; a stack is not a divider
    assert [entry["per_via_amps"] for entry in vias] == pytest.approx([0.004, 0.004])


def test_parallel_vias_at_one_point_share_the_current():
    parallel = [{"name": "Via1_s", "at": [32.0, 30.5]},
                {"name": "Via1_s", "at": [32.0, 30.5]}]
    solution = analog_emir.solve(network(parallel))
    vias = solution.via_currents()
    assert len(vias) == 1
    assert vias[0]["vias"] == 2
    assert vias[0]["per_via_amps"] == pytest.approx(0.002)


def test_ir_drop_includes_the_via_and_the_current_division():
    solution = analog_emir.solve(network(ONE_VIA))
    # 9.375 + 40 squares of metal at 0.1 ohm/square plus a 20 ohm via
    assert solution.worst_sink_drop_v == pytest.approx(0.004 * 24.9375)


def test_a_network_that_cannot_be_solved_says_why():
    empty = analog_emir.build_network(topology(ONE_VIA), {}, TECH)
    assert not empty.is_solvable()
    with pytest.raises(analog_emir.EmirError, match="cannot solve"):
        analog_emir.solve(empty)
    no_sheet = analog_emir.build_network(topology(ONE_VIA), {"current_a": 0.004}, TECH)
    assert not no_sheet.is_solvable()
    assert any("sheet resistance" in problem for problem in no_sheet.problems)


@pytest.mark.skipif(not available(), reason="libngspice is not installed")
def test_the_spice_fragment_agrees_with_the_python_solution():
    net = network(ONE_VIA)
    solution = analog_emir.solve(net)
    deck = analog_emir.spice_netlist(net, solution) + [
        # inject the same current and tie the sink down, so v(src) is the drop
        "Isrc 0 src DC 4m",
    ]
    labels = {node: ("src" if node == net.source else f"n{position}")
              for position, node in enumerate(net.nodes)}
    for sink in net.sinks:
        deck.append(f"Rsink {labels[sink]} 0 1u")
    # a short transient: it settles to the DC solution and always makes a plot
    deck += [".tran 1n 100n", ".end"]
    result = NgSpice().run(deck, ["v(src)"])
    assert result.final("v(src)") == pytest.approx(solution.worst_sink_drop_v, rel=1e-6)


def test_erc_uses_the_same_network_for_vias_and_drop():
    contracts = {"AVDD": {"routing": route(ONE_VIA), "electrical_type": "supply",
                          "role": "analog-supply", "iterms": [("u_bandgap", "vdd")]}}
    facts = {**TECH,
             "nets": {"AVDD": {"current_a": 0.004, "sheet_resistance_ohm": SHEET,
                               "max_ir_drop_v": 0.2, "max_resistance_ohm": 30,
                               "voltage_v": 3.3}}}
    erc = analog_erc.check(contracts, facts)
    drop = erc["AVDD:ANA-PWR-004"]
    assert drop["status"] == analog_erc.PASS
    assert drop["values"]["analysis"] == "nodal"
    assert drop["values"]["ir_drop_v"] == pytest.approx(0.004 * 24.9375)
