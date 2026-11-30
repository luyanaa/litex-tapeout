"""Analog ERC / EMIR rules: computed checks pass or fail, unknown data is unproven."""

import pytest

from litex_tapeout.flow import analog_erc as erc

ROUTE = {
    "segments": [
        {"layer": "Metal1", "width": 0.16, "points": [[30.5, 30.5], [32.0, 30.5]]},
        {"layer": "Metal2", "width": 0.20, "points": [[32.0, 30.5], [40.0, 30.5]]},
    ],
    "vias": [{"name": "Via1_s", "at": [32.0, 30.5]}],
    "ports": {"AVDD": {"layer": "Metal2", "rect": [39.8, 30.3, 40.2, 30.7]}},
}
SHIELD_ROUTE = {
    "segments": [
        {"layer": "Metal1", "width": 0.16, "points": [[30.5, 31.5], [40.0, 31.5]]},
    ],
    "vias": [],
    "ports": {"AVSS": {"layer": "Metal1", "rect": [30.0, 31.3, 41.0, 31.7]}},
}
# Metal1 width, Via1 cut area/resistance/current density as the pinned PDK LEF
# states them (sg13cmos5l_tech.lef).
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


def contracts(extra=None, shield=False):
    data = {
        "AVDD": {
            "routing": ROUTE,
            "electrical_type": "supply",
            "role": "analog-supply",
            "iterms": [("u_bandgap", "vdd")],
        },
    }
    if shield:
        data["AVSS"] = {
            "routing": SHIELD_ROUTE,
            "electrical_type": "ground",
            "role": "analog-ground",
            "iterms": [("u_bandgap", "vss")],
        }
    if extra:
        data.update(extra)
    return data


def facts(net=None, **over):
    base = {
        **TECH,
        "nets": {"AVDD": net or {}},
    }
    base.update(over)
    return base


def one(result, rule="ANA-PWR-001", net="AVDD"):
    return result[f"{net}:{rule}"]


# -- ANA-PWR-001: minimum width ----------------------------------------------

def test_metal1_below_the_declared_analog_floor_fails():
    result = erc.check(contracts(), facts({"min_width_um": {"Metal1": 0.18}}))
    rule = one(result)
    assert rule["status"] == erc.FAIL
    assert rule["values"]["width_um"] == pytest.approx(0.16)
    assert rule["values"]["floor_um"] == pytest.approx(0.18)


def test_tech_default_width_passes_without_a_stricter_floor():
    # 0.16 um is the LEF default (and minimum) Metal1 width; the 0.18 figure in
    # the same LEF is the SPACINGTABLE width threshold, not a width floor.
    result = erc.check(contracts(), facts())
    assert one(result)["status"] == erc.PASS


def test_missing_width_information_is_unproven():
    result = erc.check(contracts(), {"nets": {"AVDD": {}}})
    assert one(result)["status"] == erc.UNPROVEN


# -- ANA-PWR-002: via redundancy and current ---------------------------------

def test_via_redundancy_is_enforced():
    result = erc.check(contracts(), facts({"min_via_count": 2}))
    rule = one(result, "ANA-PWR-002")
    assert rule["status"] == erc.FAIL
    assert rule["values"] == {"vias": 1, "required": 2}


def test_via_current_limit_records_which_basis_it_used():
    # IHP writes DCCURRENTDENSITY AVERAGE 0.4 on the cut layer and 0.4 mA/cut in
    # its documentation, so the LEF number is already per cut, not per um2.
    limit = erc.via_current_limit(TECH, "Via1_s")
    assert limit.basis == "lef-per-cut"
    assert limit.per_cut_ma == pytest.approx(0.4)
    assert not limit.conflicts
    assert erc.via_current_limit_ma(TECH, "Via1_s") == pytest.approx(0.4)
    assert erc.via_current_limit_ma(TECH, "Via1_s", 3) == pytest.approx(1.2)

    # read as an area density instead, the same LEF number gives 0.01444 mA/cut,
    # which is why the two readings must not be mixed silently
    density = erc.via_current_limit(TECH, "Via1_s", declared={})
    assert density.basis == "density-area"
    assert density.per_cut_ma == pytest.approx(0.4 * 0.0361, rel=1e-6)

    # a PDK whose declaration disagrees with an area-density reading is flagged
    conflict = erc.via_current_limit(TECH, "Via1_s", declared={"Via1": 5.0})
    assert conflict.conflicts
    assert conflict.conflict_factor > 20


def test_via_current_limit_per_location_series_and_parallel():
    # 0.3 mA through one location: within 0.4 mA/cut
    ok = erc.check(contracts(), facts({"current_a": 0.0003}))
    assert one(ok, "ANA-PWR-002")["status"] == erc.PASS
    # 0.8 mA: over the limit at a single-cut location
    over = erc.check(contracts(), facts({"current_a": 0.0008}))
    assert one(over, "ANA-PWR-002")["status"] == erc.FAIL


def test_series_vias_carry_the_whole_current_and_parallel_vias_share_it():
    # the route has exactly one via location, so this is the single-cut case
    values = one(erc.check(contracts(), facts({"current_a": 0.0003})),
                 "ANA-PWR-002")["values"]
    assert values["vias_in_series"] == 1
    assert values["cuts_in_parallel"] == 1
    assert values["per_via_ma"] == pytest.approx(0.3)
    assert values["limit_basis"] == ["lef-per-cut"]
    # two vias at the same point share the current: 0.6 mA is fine when split,
    # and is a failure when they are stacked in series at two points
    parallel = {"segments": ROUTE["segments"],
                "vias": [{"name": "Via1_s", "at": [32.0, 30.5]},
                         {"name": "Via1_s", "at": [32.0, 30.5]}],
                "ports": ROUTE["ports"]}
    split = erc.check(contracts(extra={"AVDD": {
        "routing": parallel, "electrical_type": "supply", "role": "analog-supply",
        "iterms": [("u_bandgap", "vdd")]}}), facts({"current_a": 0.0006}))
    rule = one(split, "ANA-PWR-002")
    assert rule["status"] == erc.PASS
    assert rule["values"]["cuts_in_parallel"] == 2
    assert rule["values"]["per_via_ma"] == pytest.approx(0.3)
    stacked = {"segments": ROUTE["segments"],
               "vias": [{"name": "Via1_s", "at": [32.0, 30.5]},
                        {"name": "Via1_s", "at": [39.0, 30.5]}],
               "ports": ROUTE["ports"]}
    series = erc.check(contracts(extra={"AVDD": {
        "routing": stacked, "electrical_type": "supply", "role": "analog-supply",
        "iterms": [("u_bandgap", "vdd")]}}), facts({"current_a": 0.0006}))
    rule = one(series, "ANA-PWR-002")
    assert rule["status"] == erc.FAIL
    assert rule["values"]["vias_in_series"] == 2
    assert rule["values"]["cuts_in_parallel"] == 1
    assert rule["values"]["per_via_ma"] == pytest.approx(0.6)


def test_via_current_without_a_technology_fact_is_unproven():
    result = erc.check(contracts(), {"nets": {"AVDD": {"current_a": 0.004}}})
    assert one(result, "ANA-PWR-002")["status"] == erc.UNPROVEN


# -- ANA-PWR-003/004/005: resistance, IR drop, bounce ------------------------

def resistance_facts(**over):
    net = {"sheet_resistance_ohm": {"Metal1": 0.1, "Metal2": 0.1}}
    net.update(over)
    return facts(net)


def test_path_resistance_budget():
    # 9.375 + 40 squares at 0.1 ohm/square is 4.9375 ohm of metal, plus the
    # 20 ohm via: the solved path is 24.9375 ohm, which the segment sum missed.
    result = erc.check(contracts(), resistance_facts(
        max_resistance_ohm=30, current_a=0.004))
    rule = one(result, "ANA-PWR-003")
    assert rule["status"] == erc.PASS
    assert rule["values"]["resistance_ohm"] == pytest.approx(24.9375)
    assert rule["values"]["analysis"] == "nodal"
    tight = erc.check(contracts(), resistance_facts(
        max_resistance_ohm=10, current_a=0.004))
    assert one(tight, "ANA-PWR-003")["status"] == erc.FAIL
    # without a declared current the network cannot be solved, so the rule keeps
    # the segment sum and says so instead of pretending to a nodal result
    unsolved = one(erc.check(contracts(), resistance_facts(max_resistance_ohm=10)),
                   "ANA-PWR-003")
    assert unsolved["values"]["resistance_ohm"] == pytest.approx(4.9375)


def test_ir_drop_budget():
    result = erc.check(contracts(), resistance_facts(
        max_resistance_ohm=10, max_ir_drop_v=0.1, current_a=0.004, voltage_v=3.3))
    rule = one(result, "ANA-PWR-004")
    assert rule["status"] == erc.PASS
    # nodal: 4 mA through the solved 24.9375 ohm path, not the 4.9375 ohm sum
    assert rule["values"]["ir_drop_v"] == pytest.approx(0.09975)
    assert rule["values"]["analysis"] == "nodal"
    over = erc.check(contracts(), resistance_facts(
        max_resistance_ohm=10, max_ir_drop_v=0.001, current_a=0.004, voltage_v=3.3))
    assert one(over, "ANA-PWR-004")["status"] == erc.FAIL


def test_ground_bounce_budget():
    ground = contracts(extra={"AVSS": {
        "routing": SHIELD_ROUTE, "electrical_type": "ground",
        "role": "analog-ground", "iterms": [("u_bandgap", "vss")]}})
    data = facts({"sheet_resistance_ohm": {"Metal1": 0.1, "Metal2": 0.1}})
    data["nets"]["AVSS"] = {"max_bounce_v": 0.05, "current_a": 0.004,
                            "sheet_resistance_ohm": {"Metal1": 0.1, "Metal2": 0.1}}
    ok = erc.check(ground, data)
    assert one(ok, "ANA-PWR-005", "AVSS")["status"] == erc.PASS
    data["nets"]["AVSS"]["max_bounce_v"] = 0.0001
    over = erc.check(ground, data)
    assert one(over, "ANA-PWR-005", "AVSS")["status"] == erc.FAIL


# -- ANA-NET-001/002/003: reference parasitics, coupling, shield ------------

REFERENCE = {
    "vref": {
        "routing": {
            "segments": [{"layer": "Metal2", "width": 0.2,
                          "points": [[10.0, 10.0], [14.0, 10.0]]}],
            "vias": [],
            "ports": {"vref": {"layer": "Metal2", "rect": [13.8, 9.8, 14.2, 10.2]}},
        },
        "electrical_type": "analog",
        "role": "reference",
        "iterms": [("u_bg", "vref")],
        "endpoints": [
            {"kind": "iterm", "name": "u_bg:vref", "layer": "Metal2", "at": [10.0, 10.0]},
        ],
    }
}


def reference_facts(net=None, **over):
    data = facts({**(net or {})}, **over)
    data["nets"]["vref"] = net or {}
    return data


def test_reference_capacitance_budget():
    cap = {"capacitance_ff_per_um2": {"Metal2": 0.2}, "max_capacitance_pf": 1.0}
    ok = erc.check(REFERENCE, reference_facts(cap))
    rule = one(ok, "ANA-NET-001", "vref")
    assert rule["status"] == erc.PASS
    assert rule["values"]["capacitance_pf"] == pytest.approx(4.0 * 0.2 * 0.2 / 1000.0)
    tight = erc.check(REFERENCE, reference_facts({**cap, "max_capacitance_pf": 1e-6}))
    assert one(tight, "ANA-NET-001", "vref")["status"] == erc.FAIL


def test_reference_capacitance_without_extraction_is_unproven():
    rule = one(erc.check(REFERENCE, reference_facts()), "ANA-NET-001", "vref")
    assert rule["status"] == erc.UNPROVEN
    assert "extraction" in rule["detail"]


def test_aggressor_coupling_is_never_assumed_clean():
    rule = one(erc.check(REFERENCE, reference_facts({"aggressors": ["digital"]})),
               "ANA-NET-002", "vref")
    assert rule["status"] == erc.UNPROVEN


def test_shield_must_be_a_grounded_contract_running_beside_the_reference():
    route = {
        "segments": [{"layer": "Metal2", "width": 0.2,
                      "points": [[10.0, 10.0], [14.0, 10.0]]}],
        "vias": [],
        "ports": {"vref": {"layer": "Metal2", "rect": [13.8, 9.8, 14.2, 10.2]}},
        "endpoints": [
            {"kind": "iterm", "name": "u_bg:vref", "layer": "Metal2", "at": [10.0, 10.0]},
            {"kind": "bterm", "name": "vref", "layer": "Metal2", "at": [14.0, 10.0]},
        ],
    }
    shield = {
        "segments": [{"layer": "Metal3", "width": 0.2,
                      "points": [[10.0, 10.6], [14.0, 10.6]]}],
        "vias": [],
        "ports": {"AVSS": {"layer": "Metal3", "rect": [9.8, 29.8, 10.2, 30.2]}},
    }
    data = contracts(extra={
        "vref": {"routing": route, "electrical_type": "analog", "role": "reference",
                 "iterms": [("u_bg", "vref")]},
        "AVSS": {"routing": shield, "electrical_type": "ground",
                 "role": "analog-ground", "iterms": [("u_bg", "vss")]},
    })
    cfg = facts(shield_spacing_um=1.0)
    cfg["nets"]["vref"] = {"shield": "AVSS"}
    cfg["layer_order"] = ["Metal1", "Metal2", "Metal3"]
    rule = one(erc.check(data, cfg), "ANA-NET-003", "vref")
    assert rule["status"] == erc.PASS
    assert rule["values"]["coverage"] == pytest.approx(1.0)

    # no shield declared at all
    unproven = one(erc.check(data, facts({}, shield_spacing_um=1.0)), "ANA-NET-003", "vref")
    assert unproven["status"] == erc.UNPROVEN

    # a shield that is not a supply/ground net cannot return the charge
    data["AVSS"]["electrical_type"] = "analog"
    bad_kind = one(erc.check(data, cfg), "ANA-NET-003", "vref")
    assert bad_kind["status"] == erc.FAIL

    # a grounded shield far away from the reference is not a shield
    data["AVSS"]["electrical_type"] = "ground"
    data["AVSS"]["routing"] = {
        "segments": [{"layer": "Metal3", "width": 0.2,
                      "points": [[10.0, 30.0], [14.0, 30.0]]}],
        "vias": [],
        "ports": {"AVSS": {"layer": "Metal3", "rect": [9.8, 29.8, 10.2, 30.2]}},
    }
    far = one(erc.check(data, cfg), "ANA-NET-003", "vref")
    assert far["status"] == erc.FAIL


# -- ANA-SUB-001/002: substrate and latch-up --------------------------------

def test_substrate_strategy_is_required_and_ties_are_checked():
    rule = one(erc.check(contracts(), facts()), "ANA-SUB-001")
    assert rule["status"] == erc.UNPROVEN
    assert "do not prove electrical isolation" in rule["detail"]

    ok = erc.check(contracts(), facts(substrate={
        "type": "p-substrate", "ties": ["AVSS"], "wells": {"nwell": "AVDD"}}))
    assert one(ok, "ANA-SUB-001")["status"] == erc.PASS

    bad = erc.check(contracts(), facts(substrate={
        "type": "p-substrate", "ties": ["AVSS"], "wells": {"deepnwell": "AVDD_ISO"}}))
    assert one(bad, "ANA-SUB-001")["status"] == erc.FAIL


def test_guard_ring_must_cover_every_macro_with_analog_pins():
    assert one(erc.check(contracts(), facts()), "ANA-SUB-002")["status"] == erc.UNPROVEN
    missing = erc.check(contracts(), facts(guard_ring={"macros": ["u_other"], "width_um": 1.0}))
    assert one(missing, "ANA-SUB-002")["status"] == erc.FAIL
    no_width = erc.check(contracts(), facts(guard_ring={"macros": ["u_bandgap"]}))
    assert one(no_width, "ANA-SUB-002")["status"] == erc.UNPROVEN
    ok = erc.check(contracts(), facts(guard_ring={"macros": ["u_bandgap"], "width_um": 1.0}))
    assert one(ok, "ANA-SUB-002")["status"] == erc.PASS


# -- summary -----------------------------------------------------------------

def test_unproven_never_becomes_a_pass():
    summary = erc.summarize({"a:ANA-SUB-001": {"status": erc.PASS},
                             "a:ANA-SUB-002": {"status": erc.UNPROVEN}})
    assert summary["status"] == erc.UNPROVEN
    summary = erc.summarize({"a:ANA-PWR-001": {"status": erc.FAIL},
                             "a:ANA-SUB-002": {"status": erc.UNPROVEN}})
    assert summary["status"] == erc.FAIL
    assert summary["fail"] == ["a:ANA-PWR-001"]
    assert erc.summarize({})["status"] == erc.UNPROVEN


def test_technology_facts_are_read_from_the_pinned_tech_lef():
    pytest.importorskip("litex_tapeout.pdk")
    from litex_tapeout.pdk import resolve
    pdk = resolve()
    lef = pdk.pdk_dir / "libs.ref/sg13cmos5l_stdcell/lef/sg13cmos5l_tech.lef"
    if not lef.is_file():
        pytest.skip("IHP technology LEF is not available")
    tech = erc.read_technology_facts(lef)
    assert tech["layers"]["Metal1"]["width"] == pytest.approx(0.16)
    assert tech["layers"]["Metal2"]["width"] == pytest.approx(0.20)
    assert tech["cuts"]["Via1"]["dc_current_density"] == pytest.approx(0.4)
    assert tech["cuts"]["Via1"]["resistance"] == pytest.approx(20.0)
    limit = erc.via_current_limit(tech, "Via1_s")
    assert limit.basis == "lef-per-cut"
    assert limit.per_cut_ma == pytest.approx(0.4)
    assert tech["layer_order"][:2] == ["Metal1", "Metal2"]
