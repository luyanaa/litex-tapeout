"""One flow family, two variants: structural DFT off and on."""

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path

import pytest
import yaml

from litex_tapeout.flow import dft, variants

LIBRARY = "sg13cmos5l_stdcell"
ROOT = Path(__file__).resolve().parents[1]

CELLS = {
    "sg13cmos5l_dfrbp_1", "sg13cmos5l_sdfrbp_1",
    "sg13cmos5l_dfrbp_2", "sg13cmos5l_sdfrbp_2",
    "sg13cmos5l_inv_1",
}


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
    Pin("CLK", "clock"), Pin("A_ADDR", "digital"), Pin("A_DOUT", "digital"),
    Pin("VDD!", "supply"), Pin("VSS!", "ground"),
    Pin("A_BIST_CLK", "digital"), Pin("A_BIST_EN", "digital"),
    Pin("A_BIST_MEN", "digital"), Pin("A_BIST_ADDR", "digital"),
]))

SECOND = Instance("u_ram", SRAM.definition)
# an analog macro is only accepted by the contract when it declares its test
# access port; without one it must be excluded from ATPG with a stated reason
BGP = Instance("u_bandgap", Definition("bandgap_top", [
    Pin("AVDD", "supply"), Pin("AVSS", "ground"), Pin("VREF", "analog"),
    Pin("VREF_BUF", "analog_output"), Pin("EN", "digital"),
    Pin("TEST_EN", "digital"),
]))


def contract(instances=(SRAM,)):
    return dft.dft_contract(instances, CELLS, LIBRARY,
                            reset_pins=["sys_rst"], clock_pins=["sys_clk"])


def test_real_vexriscv_flow_is_the_dft_free_base():
    base = yaml.safe_load((ROOT / "flow/ihp130/vexriscv/config.yaml").read_text())
    assert variants.dft_keys(base) == []
    off, on = variants.variants(base, contract((SRAM, SECOND)),
                                mapping_path=Path("scan_mapping.json"))
    assert off.enabled is False and on.enabled is True
    # the disabled variant is the file that is already in the repository
    assert off.config == base
    assert off.filename == variants.BASE_NAME
    assert on.filename == variants.DFT_NAME


def test_disabled_variant_has_no_dft_keys():
    base = {"DESIGN_NAME": "vexriscv", "CLOCK_PERIOD": 20}
    off, _ = variants.variants(base, contract(), mapping_path=Path("m.json"))
    assert variants.dft_keys(off.config) == []
    assert "DFT_" not in off.as_yaml()


def test_enabled_variant_carries_the_contract_not_a_handwritten_list():
    base = {"DESIGN_NAME": "vexriscv"}
    c = contract()
    _, on = variants.variants(base, c, mapping_path=Path("m.json"))
    expected = dft.difetto_config(c)
    for key, value in expected.items():
        assert on.config[key] == value
    assert on.config["DFT_BSCAN_EXCLUDE_IO"] == [
        ("!test_mode" if name == "test_mode" else name)
        for name in c.excluded_io]
    assert on.config["DFT_MACRO_CUT_LIST"] == ["u_sram"]
    assert set(on.config["DFT_MACRO_TEST_PORTS"]) == {"u_sram"}


def test_analog_pins_can_never_reach_boundary_scan():
    """The enabled variant inherits the contract's exclusions, supplies included."""

    c = contract((SRAM, BGP))
    _, on = variants.variants({"DESIGN_NAME": "vexriscv"}, c,
                              mapping_path=Path("m.json"))
    excluded = on.config["DFT_BSCAN_EXCLUDE_IO"]
    for pin in ("u_bandgap/AVDD", "u_bandgap/AVSS", "u_bandgap/VREF",
                "u_sram/VDD!", "u_sram/VSS!"):
        assert pin in excluded, f"{pin} would get a boundary scan register"
    # an analog macro still has to be cuttable or its ATPG story is undeclared
    assert set(on.config["DFT_MACRO_CUT_LIST"]) == {"u_sram", "u_bandgap"}


def test_mbist_sidecar_matches_the_implemented_march_sequence(tmp_path):
    paths = variants.write_variants({"DESIGN_NAME": "vexriscv"}, tmp_path,
                                    contract((SRAM, SECOND)))
    assert paths["mbist"].name == "mbist_plan.json"
    mbist = json.loads(paths["mbist"].read_text())
    on = yaml.safe_load(paths["dft"].read_text())
    assert on["meta"] == {"flow": "DifettoPNR"}
    assert "mbist" not in on
    assert mbist["algorithm"] == "march-c-minus"
    assert mbist["words"] == 1024
    assert mbist["operations_per_macro"] == 10_240
    assert mbist["operations_total"] == 20_480
    assert mbist["macros"] == ["u_ram", "u_sram"]


def test_enabled_variant_requires_a_contract():
    with pytest.raises(dft.DftError, match="needs a DftContract"):
        variants.variants({"DESIGN_NAME": "vexriscv"}, None)


def test_base_with_dft_keys_is_refused():
    with pytest.raises(dft.DftError, match="already carries DFT keys"):
        variants.variants({"DESIGN_NAME": "vexriscv", "DFT_BSCAN_EXCLUDE_IO": ["a"]},
                          contract(), mapping_path=Path("m.json"))


def test_variants_differ_only_in_dft(tmp_path):
    base = {"DESIGN_NAME": "vexriscv", "CLOCK_PERIOD": 20, "VDD_NETS": ["VDD"],
            "SYNTH_WRITE_NOATTR": True,
            "meta": {"version": 3, "flow": "Classic", "substituting_steps": {"A": "B"}}}
    original = copy.deepcopy(base)
    paths = variants.write_variants(base, tmp_path, contract((SRAM, SECOND)))
    off = yaml.safe_load(paths["base"].read_text())
    on = yaml.safe_load(paths["dft"].read_text())
    assert paths["base"].name == "config.yaml"
    assert paths["dft"].name == "config.dft.yaml"
    assert off == base
    added = set(on) - set(off)
    assert added <= variants.DFT_KEYS
    assert base == original
    assert {key: on[key] for key in off if key not in ("meta", "SYNTH_WRITE_NOATTR")} == {
        key: value for key, value in off.items() if key not in ("meta", "SYNTH_WRITE_NOATTR")}
    assert on["SYNTH_WRITE_NOATTR"] is False
    assert on["meta"] == {**off["meta"], "flow": "DifettoPNR"}
    assert on["DESIGN_NAME"] == off["DESIGN_NAME"]


@pytest.mark.parametrize("noattr", [None, True, False])
def test_dft_always_preserves_attributes_without_changing_off(noattr):
    base = {"DESIGN_NAME": "vexriscv"}
    if noattr is not None:
        base["SYNTH_WRITE_NOATTR"] = noattr
    off, on = variants.variants(base, contract(), mapping_path=Path("m.json"))
    assert off.config == base
    assert on.config["SYNTH_WRITE_NOATTR"] is False
    assert on.config["DFT_SCAN_IN_PATTERN"] == "scan_in"
    assert on.config["DFT_SCAN_OUT_PATTERN"] == "scan_out"


def test_unrelated_difetto_config_additions_are_rejected(monkeypatch):
    monkeypatch.setattr(variants, "difetto_config", lambda *args: {"CLOCK_PERIOD": 100})
    with pytest.raises(dft.DftError, match="does not own"):
        variants.variants({"CLOCK_PERIOD": 20}, contract(), mapping_path=Path("m.json"))


def test_mbist_sidecar_honours_word_count(tmp_path):
    paths = variants.write_variants({}, tmp_path, contract(), sram_words=16)
    assert json.loads(paths["mbist"].read_text())["operations_total"] == 160


def test_the_enabled_variant_needs_a_mapping_path():
    with pytest.raises(dft.DftError, match="scan cell mapping is written to"):
        variants.variants({"DESIGN_NAME": "vexriscv"}, contract())


def test_written_variants_point_at_a_real_mapping_file(tmp_path):
    base = {"DESIGN_NAME": "vexriscv"}
    paths = variants.write_variants(base, tmp_path, contract((SRAM, SECOND)))
    on = yaml.safe_load(paths["dft"].read_text())
    mapping = Path(on["DFT_JSON_MAPPING"])
    assert mapping.is_file()
    data = yaml.safe_load(mapping.read_text())
    assert data["mapping"]["sg13cmos5l_dfrbp_1"] == "sg13cmos5l_sdfrbp_1"
    # the disabled variant never mentions it
    assert "DFT_JSON_MAPPING" not in paths["base"].read_text()
