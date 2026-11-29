from dataclasses import replace

from litex_tapeout.ip.macro import EvidenceRecord, MacroDefinition, Pin
from litex_tapeout.ip.views.liberty import emit_liberty
from litex_tapeout.verify.connectivity import connectivity_errors
from litex_tapeout.verify.liberty import liberty_errors


def _macro():
    return MacroDefinition(
        name="fixture", cell="physical_ip", gds_cell="raw", pdk="ihp-sg13cmos5l",
        pins=(Pin("vdd", "inout", "supply", "power", supply_domain="analog"),
              Pin("vss", "inout", "ground", "ground", supply_domain="analog"),
              Pin("reference", "output", "analog", "reference")), views={},
    )


def test_supplied_liberty_requires_matching_master_signal_and_supply_interface():
    macro = _macro()
    liberty = emit_liberty(macro.cell, macro.pins, {"width": 10, "height": 10})
    assert liberty_errors(macro, liberty) == []
    for invalid in (
        liberty.replace("cell(physical_ip)", "cell(wrong)"),
        liberty.replace("pin(reference)", "pin(other)"),
        liberty.replace("pg_pin(vdd)", "pin(vdd)"),
        liberty.replace("primary_ground", "primary_power"),
        liberty.replace("direction : output", "direction : input"),
    ):
        assert any(error.startswith("TIM-002") for error in liberty_errors(macro, invalid))


def test_case_insensitive_device_inventory_sums_instead_of_overwriting():
    macro = _macro()
    schematic = "X1 a b c pnpMPA\nX2 a b c PNPMPA\n"
    missing = "X1 a b c pnpMPA\n"
    assert any("PEX-001" in error and "2" in error for error in connectivity_errors(macro, schematic, missing))
    evidence = EvidenceRecord("device-count", "passed", "device_pex", "matching inventory")
    macro = replace(macro, evidence=(evidence,))
    matching = "X1 a b c PNPMPA\nX2 a b c PNPMPA\n"
    assert connectivity_errors(macro, schematic, matching) == []
