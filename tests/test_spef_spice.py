"""SPEF to SPICE lowering: the extracted topology must survive the conversion."""

import pytest

from litex_tapeout.verify.spef_spice import SpefSpiceError, lower


HEADER = """*SPEF "IEEE 1481-1998"
*DESIGN "mixed_top"
*DATE "today"
*VENDOR "test"
*PROGRAM "test"
*VERSION "1.0"
*DESIGN_FLOW "PIN_CAP NONE"
*DIVIDER /
*DELIMITER :
*BUS_DELIMITER [ ]
*T_UNIT 1 NS
*C_UNIT 1 PF
*R_UNIT 1 KOHM
*L_UNIT 1 HENRY

*NAME_MAP
*1 u_bandgap
*2 vref_node
*3 n1
*4 n2
*5 other_net
*6 other_node

*D_NET *2 0.42
*CONN
*P vref O *C 1 2
*I *1:vref I *C 1 2
*CAP
1 *3 0.10
2 *3 *4 0.04
3 *3 *5:*6 0.06
4 *3 *5:*6 0.06
*RES
1 vref *3 0.5
2 *3 *4 1.5
3 *4 *1:vref 2.0
*END

*D_NET *5 0.10
*CONN
*P spare O *C 1 2
*CAP
1 *6 0.10
*RES
1 spare *6 3.0
*END
"""


def spef(tmp_path, text=HEADER, name="boundary.spef"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_lowering_keeps_topology_ports_and_scaled_values(tmp_path):
    source = spef(tmp_path)
    report = lower(source, tmp_path / "vref.spice", nets=["vref_node"])

    net = report["nets"]["vref_node"]
    assert net["subckt"] == "vref_node"
    assert net["ports"] == ["vref", "u_bandgap_vref"]
    assert net["resistors"] == 3
    # 0.5 + 1.5 + 2.0 KOHM, the *R_UNIT scale is applied, not the raw numbers.
    assert net["total_resistance_ohm"] == pytest.approx(4000.0)
    # ground cap + internal coupling + one folded foreign coupling, duplicate dropped.
    assert net["capacitors"] == 3
    assert net["total_capacitance_f"] == pytest.approx(0.20e-12)

    spice = (tmp_path / "vref.spice").read_text(encoding="utf-8")
    assert spice.splitlines()[1] == ".subckt vref_node vref u_bandgap_vref"
    assert ".ends" in spice
    # internal coupling stays a two-node capacitor, it must not be folded to ground
    assert "n1 n2 4.000000e-14" in spice
    assert "n1 0 1.000000e-13" in spice
    assert report["units"] == {"R": 1000.0, "C": 1e-12}


def test_foreign_coupling_is_folded_and_reported(tmp_path):
    source = spef(tmp_path)
    report = lower(source, tmp_path / "vref.spice", nets=["vref_node"])

    assert report["coupling_folded_to_ground"] == [
        {"net": "vref_node", "node": "n1", "far_node": "other_net:other_node"}
    ]
    assert report["coupling_exact_nets"] == []
    assert report["coupling_duplicates_dropped"] == ["vref_node"]
    spice = (tmp_path / "vref.spice").read_text(encoding="utf-8")
    assert "other_net" not in spice


def test_coupling_between_two_lowered_nets_stays_exact(tmp_path):
    source = spef(tmp_path)
    report = lower(source, tmp_path / "both.spice")

    assert sorted(report["nets"]) == ["other_net", "vref_node"]
    assert report["coupling_folded_to_ground"] == []
    spice = (tmp_path / "both.spice").read_text(encoding="utf-8")
    # one node per net: the coupling is not silently turned into a ground cap
    assert "n1 other_net_other_node 6.000000e-14" in spice
    # other_node is an internal node of that net, so it is not a port
    assert ".subckt other_net spare" in spice


def test_units_are_required_and_scaled(tmp_path):
    text = HEADER.replace("*R_UNIT 1 KOHM", "*R_UNIT 1 OHM")
    report = lower(spef(tmp_path, text), tmp_path / "vref.spice", nets=["vref_node"])
    assert report["nets"]["vref_node"]["total_resistance_ohm"] == pytest.approx(4.0)


def test_missing_unit_is_an_error(tmp_path):
    text = HEADER.replace("*R_UNIT 1 KOHM\n", "")
    with pytest.raises(SpefSpiceError, match=r"\*R_UNIT"):
        lower(spef(tmp_path, text), tmp_path / "vref.spice")


def test_unsupported_unit_is_an_error(tmp_path):
    text = HEADER.replace("*C_UNIT 1 PF", "*C_UNIT 1 DF")
    with pytest.raises(SpefSpiceError, match="unsupported"):
        lower(spef(tmp_path, text), tmp_path / "vref.spice")


def test_net_without_terminals_is_an_error(tmp_path):
    text = HEADER.replace("*CONN\n*P vref O *C 1 2\n*I *1:vref I *C 1 2\n", "*CONN\n")
    with pytest.raises(SpefSpiceError, match="no \\*CONN terminal"):
        lower(spef(tmp_path, text), tmp_path / "vref.spice", nets=["vref_node"])


def test_excluded_macro_internal_nodes_are_refused(tmp_path):
    source = spef(tmp_path)
    with pytest.raises(SpefSpiceError, match="macro-internal PEX"):
        lower(source, tmp_path / "vref.spice", nets=["vref_node"],
              exclude_instances=["u_bandgap"])


def test_selection_that_matches_nothing_is_an_error(tmp_path):
    source = spef(tmp_path)
    with pytest.raises(SpefSpiceError, match="no SPEF net was selected"):
        lower(source, tmp_path / "vref.spice", nets=["does_not_exist"])


def test_report_records_provenance(tmp_path):
    source = spef(tmp_path)
    report = lower(source, tmp_path / "out" / "vref.spice", nets=["vref_node"])
    assert report["spef"] == str(source)
    assert len(report["sha256"]) == 64
    assert report["ground"] == "0"
    assert report["excluded_instances"] == []
    assert (tmp_path / "out" / "vref.spice").exists()
