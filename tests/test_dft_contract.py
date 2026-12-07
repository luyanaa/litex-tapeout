"""DFT contract: scan mapping, analog exclusions and the macro cut list."""

import json
from pathlib import Path
from dataclasses import dataclass, field

import pytest

from litex_tapeout.flow import dft

LIBRARY = "sg13cmos5l_stdcell"

CELLS = {
    "sg13cmos5l_inv_1", "sg13cmos5l_nand2_1",
    "sg13cmos5l_dfrbp_1", "sg13cmos5l_dfrbp_2", "sg13cmos5l_dfrbpq_1",
    "sg13cmos5l_sdfrbp_1", "sg13cmos5l_sdfrbp_2", "sg13cmos5l_sdfrbpq_1",
    "sg13cmos5l_dlhq_1",
}


def test_mapping_pairs_only_cells_the_library_has():
    mapping = dft.scan_mapping(CELLS, LIBRARY)
    assert mapping.mapping == {
        "sg13cmos5l_dfrbp_1": "sg13cmos5l_sdfrbp_1",
        "sg13cmos5l_dfrbp_2": "sg13cmos5l_sdfrbp_2",
        "sg13cmos5l_dfrbpq_1": "sg13cmos5l_sdfrbpq_1",
    }
    # dfbbp_1 / dfrbpq_2 have no both-sided pair here, and that is recorded rather
    # than emitted as a mapping to a cell that will not exist at stitching time
    missing = {entry["plain"] for entry in mapping.missing_scan_cells}
    assert {"dfbbp_1", "dfrbpq_2"} <= missing
    assert mapping.as_json()["vars"] == {"cell_sci": "SCD", "cell_sce": "SCE"}


def test_a_library_without_scan_cells_is_refused():
    with pytest.raises(dft.DftError, match="no scan flip-flop pair"):
        dft.scan_mapping({"sg13cmos5l_dfrbp_1", "sg13cmos5l_inv_1"}, LIBRARY)


def test_mapping_file_round_trip(tmp_path):
    path = dft.write_scan_mapping(CELLS, LIBRARY, tmp_path / "map.json")
    data = json.loads(path.read_text())
    assert data["meta"] == {"version": 1}
    assert data["mapping"]["sg13cmos5l_dfrbp_1"] == "sg13cmos5l_sdfrbp_1"


# -- macro instances ---------------------------------------------------------

@dataclass
class Pin:
    name: str
    electrical: str


@dataclass
class Definition:
    name: str
    pins: list = field(default_factory=list)


@dataclass
class Instance:
    instance: str
    definition: Definition


SRAM = Instance("u_sram", Definition("RM_IHPSG13_1P_1024x32_c2_bm_bist", [
    Pin("CLK", "clock"), Pin("A_ADDR", "input"), Pin("A_DOUT", "output"),
    Pin("VDD!", "power"), Pin("VSS!", "ground"),
    Pin("A_BIST_CLK", "input"), Pin("A_BIST_EN", "input"), Pin("A_BIST_MEN", "input"),
    Pin("A_BIST_ADDR", "input"), Pin("A_DOUT_BIST", "output"),
]))
BANDGAP = Instance("u_bandgap", Definition("sg13cmos5l_bandgap", [
    Pin("VDD", "power"), Pin("VSS", "ground"), Pin("VREF", "reference"),
    Pin("TRIM", "input"), Pin("TEST_EN", "input"),
]))


def test_contract_excludes_analog_and_test_ports_and_cuts_the_macros():
    contract = dft.dft_contract([SRAM, BANDGAP], CELLS, LIBRARY,
                                reset_pins=["sys_rst"], clock_pins=["sys_clk"])
    excluded = contract.excluded_io
    for name in ("u_sram/A_BIST_CLK", "u_sram/VDD!", "u_bandgap/VREF",
                 "sys_rst", "sys_clk", "test_mode", "scan_in"):
        assert name in excluded
    # functional SRAM ports are the macro's own ATPG problem, not boundary scan's
    assert "u_sram/A_ADDR" not in excluded
    cut = {entry["instance"]: entry for entry in contract.macro_cut_list}
    assert set(cut) == {"u_sram", "u_bandgap"}
    assert "A_BIST_EN" in cut["u_sram"]["test_pins"]
    assert cut["u_bandgap"]["test_pins"] == ["TEST_EN"]
    # the pinned plugin is patched in this checkout, so nothing is blocked; the
    # unpatched message is tested explicitly in tests/test_dft_macro_cut.py
    assert contract.blockers == []
    assert contract.macro_cut_supported is True


def test_rules_start_unproven_and_say_what_they_need():
    contract = dft.dft_contract([SRAM, BANDGAP], CELLS, LIBRARY)
    rules = contract.rules
    assert set(rules) == set(dft.DEFAULT_RULES)
    assert all(rule.status == "unproven" for rule in rules.values())
    assert "exclusion" in rules["DFT-002"].detail


def test_a_macro_without_a_test_port_is_refused():
    plain = Instance("u_ldo", Definition("sg13cmos5l_ldo", [
        Pin("VDD", "power"), Pin("VOUT", "output")]))
    with pytest.raises(dft.DftError, match="no BIST/test pin"):
        dft.dft_contract([plain], CELLS, LIBRARY)


def test_a_pin_without_an_electrical_class_is_refused():
    vague = Instance("u_x", Definition("x", [Pin("P", "")]))
    with pytest.raises(dft.DftError, match="no electrical class"):
        dft.dft_contract([vague], CELLS, LIBRARY)


def test_difetto_config_carries_the_contract():
    contract = dft.dft_contract([SRAM, BANDGAP], CELLS, LIBRARY, reset_pins=["sys_rst"])
    config = contract.to_config()
    # sdff_cut coerces an excluded input to 0 unless it is prefixed with `!`;
    # the SRAM collar needs the raw test-mode select tied high in the cutaway.
    expected_exclusions = [("!test_mode" if name == "test_mode" else name)
                           for name in contract.excluded_io]
    assert config["DFT_BSCAN_EXCLUDE_IO"] == expected_exclusions
    assert "!test_mode" in config["DFT_BSCAN_EXCLUDE_IO"]
    assert config["DFT_SCAN_ENABLE_PATTERN"] == "scan_enable"
    # the plugin reads the mapping as a *file* (DFT_JSON_MAPPING); inline JSON
    # under a key it does not declare would be rejected by LibreLane
    assert "DFT_CELL_MAPPING" not in config
    assert "DFT_JSON_MAPPING" not in config  # no path given, so no file claim
    with_path = dft.difetto_config(contract, Path("scan_mapping.json"))
    assert with_path["DFT_JSON_MAPPING"] == "scan_mapping.json"
    written = contract.scan_mapping.write(Path("/tmp/_m.json"))
    assert json.loads(Path(written).read_text())["mapping"]["sg13cmos5l_dfrbp_1"] == \
        "sg13cmos5l_sdfrbp_1"
    # instance names only: that is what sdff_cut -macro consumes and what a
    # LibreLane Variable(List[str]) can validate
    assert config["DFT_MACRO_CUT_LIST"] == ["u_sram", "u_bandgap"]
    assert config["DFT_MACRO_TEST_PORTS"] == contract.macro_test_ports


def test_a_scannable_test_mode_pin_is_a_hard_error():
    contract = dft.dft_contract([SRAM], CELLS, LIBRARY)
    contract.excluded_io = [name for name in contract.excluded_io
                            if name != "test_mode"]
    with pytest.raises(dft.DftError, match="cannot select test mode"):
        dft.difetto_config(contract)


def test_the_real_ihp_library_has_the_scan_cells_the_mapping_needs():
    from litex_tapeout.pdk import pdk_root
    candidates = list(pdk_root().glob(
        "ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/lef/*stdcell.lef"))
    if not candidates:
        pytest.skip("the IHP standard cell LEF is not available")
    cells = dft.read_library_cells(candidates[0])
    mapping = dft.scan_mapping(cells, LIBRARY)
    assert mapping.mapping["sg13cmos5l_dfrbp_1"] == "sg13cmos5l_sdfrbp_1"
    assert "sg13cmos5l_sdfrbpq_1" in cells


def test_the_packaged_mapping_matches_what_the_ihp_library_yields():
    from litex_tapeout.pdk import pdk_root
    packaged = dft.packaged_mapping()
    candidates = list(pdk_root().glob(
        "ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/lef/*stdcell.lef"))
    if not candidates:
        pytest.skip("the IHP standard cell LEF is not available")
    generated = dft.scan_mapping(dft.read_library_cells(candidates[0]),
                                 "sg13cmos5l_stdcell").mapping
    # the checked-in file must not drift from the library it claims to describe
    assert packaged == generated
    assert packaged["sg13cmos5l_dfrbpq_2"] == "sg13cmos5l_sdfrbpq_2"


def test_install_mapping_copies_into_a_difetto_checkout(tmp_path):
    target = dft.install_mapping(tmp_path)
    assert target == tmp_path / "tech" / "sg13cmos5l_stdcell_mapping.json"
    assert json.loads(target.read_text())["mapping"]["sg13cmos5l_dfrbp_1"] == \
        "sg13cmos5l_sdfrbp_1"


def test_the_owner_qualified_scan_enable_reaches_the_config():
    contract = dft.dft_contract([SRAM], CELLS, LIBRARY,
                                scan_enable_wire="test_mode_scan_enable")
    config = contract.to_config()
    assert config["DFT_SCAN_ENABLE_PATTERN"] == "test_mode_scan_enable"
    assert contract.scan_pins["enable"] == "scan_enable"
    assert "is not used as the shift enable" in contract.rules["DFT-015"].detail


def test_a_dft_top_module_is_emitted_only_when_asked_for():
    """At chip level, scan insertion on ``chip_top`` would try to scan the pad
    cells, which have no logic.  The key is therefore opt-in."""

    without = dft.dft_contract([SRAM], CELLS, LIBRARY)
    assert "DFT_TOP_MODULE" not in without.to_config()
    assert "whole design" in without.rules["DFT-016"].detail

    with_top = dft.dft_contract([SRAM], CELLS, LIBRARY, top_module="vexriscv")
    assert with_top.to_config()["DFT_TOP_MODULE"] == "vexriscv"
    assert "confined to 'vexriscv'" in with_top.rules["DFT-016"].detail


def test_the_test_mode_and_clock_wires_come_from_the_contract():
    contract = dft.dft_contract([SRAM], CELLS, LIBRARY)
    config = contract.to_config()
    assert config["DFT_TEST_MODE_WIRE"] == "test_mode"
    assert config["DFT_TEST_CLOCK_WIRE"] == "scan_clk"
