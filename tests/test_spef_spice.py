"""SPEF to SPICE: the extracted topology, including cross-net coupling, must survive."""

import pytest

from litex_tapeout.sim.ngspice import available
from litex_tapeout.sim.ngspice import NgSpice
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
*5 aggressor
*6 victim_node
*7 other_net

*D_NET *2 0.42
*CONN
*P vref O *C 1 2
*I *1:vref I *C 1 2
*CAP
1 *3 0.020
2 *3 *5:*4 1.000
3 *3 *5:*4 1.000
*RES
1 vref *3 0.1
2 *3 *1:vref 0.1
*END

*D_NET *5 0.15
*CONN
*P ain O *C 1 2
*CAP
1 *4 0.100
2 *4 *7:*6 0.050
*RES
1 ain *4 1.0
*END

*D_NET *7 0.05
*CONN
*P spare O *C 1 2
*CAP
1 *6 0.050
*RES
1 spare *6 2.0
*END
"""


def spef(tmp_path, text=HEADER, name="boundary.spef"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_one_subcircuit_with_global_nodes_and_scaled_values(tmp_path):
    source = spef(tmp_path)
    report = lower(source, tmp_path / "interconnect.spice", nets=["vref_node", "aggressor"])

    assert report["subckt"] == "analog_interconnect"
    assert report["ports"] == ["vref_node__vref", "vref_node__u_bandgap_vref",
                               "aggressor__ain"]
    assert report["nets"]["vref_node"]["resistors"] == 2
    # 0.1 + 0.1 KOHM: the *R_UNIT scale is applied, not the raw numbers
    assert report["nets"]["vref_node"]["total_resistance_ohm"] == pytest.approx(200.0)
    assert report["units"] == {"R": 1000.0, "C": 1e-12}

    spice = (tmp_path / "interconnect.spice").read_text(encoding="utf-8")
    assert ".subckt analog_interconnect vref_node__vref vref_node__u_bandgap_vref aggressor__ain" in spice
    assert spice.count(".subckt") == 1
    assert ".ends" in spice
    # every node is namespaced by its net, so two nets cannot share a local node
    assert "vref_node__n1" in spice and "aggressor__n2" in spice


def test_cross_net_coupling_is_one_two_node_capacitor(tmp_path):
    source = spef(tmp_path)
    report = lower(source, tmp_path / "interconnect.spice", nets=["vref_node", "aggressor"])

    assert len(report["coupling_exact"]) == 1
    coupling = report["coupling_exact"][0]
    assert coupling["net"] == "vref_node"
    assert coupling["far_net"] == "aggressor"
    spice = (tmp_path / "interconnect.spice").read_text(encoding="utf-8")
    # both ends in the same scope: this is the capacitor that actually couples
    assert f"{coupling['node']} {coupling['far_node']} 1.000000e-12" in spice
    # the aggressor also couples into a net that was not selected: that one is
    # folded onto the ground node and reported, never dropped
    assert [entry["far_net"] for entry in report["coupling_folded_to_ground"]] == ["other_net"]
    # the duplicated record of the same coupling is dropped and reported
    assert len(report["coupling_duplicates_dropped"]) == 1


def test_coupling_to_a_net_that_is_not_selected_folds_onto_foreign_ground(tmp_path):
    source = spef(tmp_path)
    report = lower(source, tmp_path / "interconnect.spice", nets=["aggressor"],
                   foreign_ground="avss")
    assert report["foreign_ground"] == "avss"
    folded = report["coupling_folded_to_ground"]
    assert len(folded) == 1 and folded[0]["far_net"] == "other_net"
    spice = (tmp_path / "interconnect.spice").read_text(encoding="utf-8")
    # foreign_ground is generated into the netlist, not only reported
    assert " avss 5.000000e-14" in spice


def test_parallel_capacitors_are_kept_and_reported(tmp_path):
    text = HEADER.replace("""*CAP
1 *3 0.020
2 *3 *5:*4 1.000
3 *3 *5:*4 1.000""", """*CAP
1 *3 0.020
2 *3 0.010
3 *3 *5:*4 1.000""")
    report = lower(spef(tmp_path, text), tmp_path / "interconnect.spice",
                   nets=["vref_node", "aggressor"])
    pairs = report["parallel_capacitors"]
    assert any(entry["nodes"] == ["aggressor__n2", "vref_node__n1"] or
               "vref_node__n1" in entry["nodes"] for entry in pairs)


def test_same_coupling_written_twice_is_a_duplicate_not_parallel_capacitance(tmp_path):
    report = lower(spef(tmp_path), tmp_path / "interconnect.spice",
                   nets=["vref_node", "aggressor"])
    assert report["coupling_duplicates_dropped"]
    spice = (tmp_path / "interconnect.spice").read_text(encoding="utf-8")
    assert spice.count("1.000000e-12") == 1


def test_negative_or_zero_values_are_refused(tmp_path):
    for entry, match in (("1 *3 -0.020", "non-positive"), ("1 vref *3 0", "non-positive"),
                         ("1 *3 abc", "invalid extracted value")):
        text = HEADER
        if entry.startswith("1 vref"):
            text = text.replace("1 vref *3 0.1", entry)
        else:
            text = text.replace("1 *3 0.020", entry)
        with pytest.raises(SpefSpiceError, match=match):
            lower(spef(tmp_path, text), tmp_path / "i.spice", nets=["vref_node"])


def test_excluded_macro_internal_nodes_are_refused(tmp_path):
    with pytest.raises(SpefSpiceError, match="macro-internal PEX"):
        lower(spef(tmp_path), tmp_path / "i.spice", nets=["vref_node"],
              exclude_instances=["u_bandgap"])


def test_net_without_terminals_is_an_error(tmp_path):
    text = HEADER.replace("*CONN\n*P vref O *C 1 2\n*I *1:vref I *C 1 2\n", "*CONN\n")
    with pytest.raises(SpefSpiceError, match="no \\*CONN terminal"):
        lower(spef(tmp_path, text), tmp_path / "i.spice", nets=["vref_node"])


def test_selection_that_matches_nothing_is_an_error(tmp_path):
    with pytest.raises(SpefSpiceError, match="no SPEF net was selected"):
        lower(spef(tmp_path), tmp_path / "i.spice", nets=["does_not_exist"])


def test_report_records_provenance(tmp_path):
    report = lower(spef(tmp_path), tmp_path / "out" / "i.spice", nets=["vref_node"])
    assert len(report["sha256"]) == 64
    assert report["ground"] == "0"
    assert report["excluded_instances"] == []
    assert (tmp_path / "out" / "i.spice").exists()


@pytest.mark.skipif(not available(), reason="libngspice is not installed")
def test_aggressor_switching_really_moves_the_victim_in_spice(tmp_path):
    """The point of keeping the coupling: drive one net, measure the other."""
    source = spef(tmp_path)
    output = tmp_path / "interconnect.spice"
    report = lower(source, output, nets=["vref_node", "aggressor"])

    vref_port, bandgap_port, aggressor_port = report["ports"]
    deck = output.read_text(encoding="utf-8").splitlines() + [
        f"X1 {' '.join(report['ports'])} analog_interconnect",
        # a 1 V step on the aggressor port, through the extracted 1 kohm
        f"Vain {aggressor_port} 0 PWL(0 0 1n 0 2n 1)",
        # the victim terminals are only tied down: everything on its internal
        # node has to arrive through the 1 pF coupling capacitor
        f"Rv1 {vref_port} 0 10k",
        f"Rv2 {bandgap_port} 0 10k",
        ".tran 10p 20n",
        ".end",
    ]
    # the interconnect is one subcircuit, so its internal nodes are reached
    # hierarchically and both ends of the coupling live in the same scope
    result = NgSpice().run(deck, ["v(x1.vref_node__n1)", "v(x1.aggressor__n2)"])
    peak = result.peak("v(x1.vref_node__n1)")
    assert result.final("v(x1.aggressor__n2)") == pytest.approx(1.0, abs=0.05)
    # a 1 pF coupling into a 20 fF + 10 kohm victim divider gives a large kick
    assert peak > 0.2, f"victim never moved: peak {peak}"
    settled = result.at("v(x1.vref_node__n1)", 19e-9)
    assert abs(settled) < peak / 5, f"victim did not decay: {settled} vs peak {peak}"
