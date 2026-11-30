"""The unified contract must also describe digital hard macros.

An SRAM is not an exception: it has several supplies (``VDD!``,
``VDDARRAY!``), one shared ground (``VSS!``), optionally body-bias pins, and it
ships a transistor-level netlist that LVS/SPICE consume.  These tests pin those
three properties down at the contract level, at the LibreLane emission level and
at the ODB consumption level, so the digital provider uses the same
MacroDefinition / MacroInstance / NetContract objects as the analog one.
"""

from pathlib import Path

import pytest

from litex_tapeout.ip.macro import (
    MacroDefinition,
    MacroInstance,
    NetContract,
    Pin,
    is_body_bias_pin,
)
from litex_tapeout.ip.steps import emit_librelane
from litex_tapeout.flow.odb_analog import _collect_contracts

# The domain checks are about rails, not routing: no "fixed" policy here (that
# would demand explicit routing geometry for the supply nets).
SUPPLY = frozenset({"no_buffer", "no_tie"})


def sram_pins(*, ground=True, body=False, second_supply=True):
    pins = [
        Pin("VDD!", "inout", "supply", "core-supply", SUPPLY, supply_domain="core"),
    ]
    if second_supply:
        pins.append(
            Pin("VDDARRAY!", "inout", "supply", "array-supply", SUPPLY, supply_domain="core")
        )
    if ground:
        pins.append(Pin("VSS!", "inout", "ground", "core-ground", SUPPLY, supply_domain="core"))
    if body:
        pins.append(Pin("VBB", "inout", "supply", "body-bias", SUPPLY, supply_domain="core"))
    return tuple(pins)


def sram_macro(pins, views=None):
    return MacroDefinition(
        name="sram",
        cell="RM_IHPSG13_1P_1024x32_c2_bm_bist",
        gds_cell="RM_IHPSG13_1P_1024x32_c2_bm_bist",
        pdk="ihp-sg13cmos5l",
        pins=pins,
        views=views or {},
        keepout_um=0,
    )


def sram_instance(macro, **overrides):
    nets = {
        "VDD!": NetContract("VDD", "supply", "core-supply"),
        "VDDARRAY!": NetContract("VDDARRAY", "supply", "array-supply"),
        "VSS!": NetContract("VSS", "ground", "core-ground"),
        "VBB": NetContract("VBB", "supply", "body-bias"),
    }
    connections = {pin.name: nets[pin.name] for pin in macro.pins}
    connections.update(overrides)
    return MacroInstance(macro, "u_sram", connections, (10.0, 20.0), "R0")


# -- supply domains -----------------------------------------------------------

def test_sram_with_two_supplies_and_one_shared_ground_is_valid():
    macro = sram_macro(sram_pins())
    assert [pin.name for pin in macro.pins] == ["VDD!", "VDDARRAY!", "VSS!"]


def test_domain_without_a_ground_is_rejected():
    with pytest.raises(ValueError, match="requires at least one ground pin"):
        sram_macro(sram_pins(ground=False))


def test_domain_without_a_supply_is_rejected():
    pins = (
        Pin("VSS!", "inout", "ground", "core-ground", SUPPLY, supply_domain="core"),
        Pin("VBB", "inout", "supply", "body-bias", SUPPLY, supply_domain="core"),
    )
    with pytest.raises(ValueError, match="requires at least one supply pin"):
        sram_macro(pins)


def test_body_bias_pin_is_recognized_and_does_not_satisfy_the_supply_rail():
    assert is_body_bias_pin(Pin("VBB", "inout", "supply", "body-bias", SUPPLY,
                                supply_domain="core")) is True
    assert is_body_bias_pin(Pin("VDD!", "inout", "supply", "core-supply", SUPPLY,
                                supply_domain="core")) is False
    macro = sram_macro(sram_pins(body=True))
    assert "VBB" in [pin.name for pin in macro.pins]


# -- LibreLane emission -------------------------------------------------------

def test_pdn_emits_one_hook_per_supply_pin_against_the_shared_ground():
    macro = sram_macro(sram_pins())
    result = emit_librelane([sram_instance(macro)])
    hooks = result["pdn_connections"]
    assert len(hooks) == 2
    assert all("VSS!" in hook for hook in hooks)
    assert any("VDD!" in hook for hook in hooks)
    assert any("VDDARRAY!" in hook for hook in hooks)


def test_pdn_emits_body_bias_hook():
    macro = sram_macro(sram_pins(body=True))
    hooks = emit_librelane([sram_instance(macro)])["pdn_connections"]
    assert len(hooks) == 3
    assert any("VBB" in hook for hook in hooks)


def test_two_domains_may_share_a_ground_but_not_a_supply():
    pins = [
        Pin("VDD!", "inout", "supply", "core-supply", SUPPLY, supply_domain="core"),
        Pin("VDDIO!", "inout", "supply", "io-supply", SUPPLY, supply_domain="io"),
        Pin("VSS!", "inout", "ground", "core-ground", SUPPLY, supply_domain="core"),
        Pin("VSSIO!", "inout", "ground", "io-ground", SUPPLY, supply_domain="io"),
    ]
    macro = sram_macro(pins)
    shared_ground = NetContract("VSS", "ground", "shared-ground")
    instance = MacroInstance(macro, "u_sram", {
        "VDD!": NetContract("VDD", "supply", "core-supply"),
        "VDDIO!": NetContract("VDDIO", "supply", "io-supply"),
        "VSS!": shared_ground,
        "VSSIO!": shared_ground,
    }, (0.0, 0.0))
    _collect_contracts([instance])  # a shared ground is legal

    shared_vdd = NetContract("VDD", "supply", "core-supply")
    shorted = MacroInstance(macro, "u_sram2", {
        "VDD!": shared_vdd,
        "VDDIO!": shared_vdd,
        "VSS!": NetContract("VSS", "ground", "core-ground"),
        "VSSIO!": NetContract("VSSIO", "ground", "io-ground"),
    }, (0.0, 0.0))
    with pytest.raises(ValueError, match="share supply net"):
        _collect_contracts([shorted])


def test_supply_and_ground_may_not_be_the_same_net():
    macro = sram_macro(sram_pins())
    same = NetContract("VDD", "supply", "core-supply")
    ground = NetContract("VDD", "ground", "core-ground")
    instance = MacroInstance(macro, "u_sram", {
        "VDD!": same, "VDDARRAY!": same, "VSS!": ground,
    }, (0.0, 0.0))
    with pytest.raises(ValueError):
        _collect_contracts([instance])


# -- CDL / SPICE view mapping -------------------------------------------------

def test_cdl_view_is_mapped_to_the_librelane_spice_slot(tmp_path):
    cdl = tmp_path / "sram.cdl"
    cdl.write_text(".SUBCKT RM_IHPSG13_1P VDD! VSS!\n.ENDS\n", encoding="utf-8")
    macro = sram_macro(sram_pins(), views={"cdl": str(cdl)})
    result = emit_librelane([sram_instance(macro)])
    entry = result["mapping"]["MACROS"]["RM_IHPSG13_1P_1024x32_c2_bm_bist"]
    assert entry["spice"] == [str(cdl)]


def test_schematic_spice_view_is_mapped_too(tmp_path):
    netlist = tmp_path / "sram.spice"
    netlist.write_text("** sram\n.SUBCKT x VDD! VSS!\n.ENDS\n", encoding="utf-8")
    macro = sram_macro(sram_pins(), views={"schematic_spice": str(netlist)})
    entry = emit_librelane([sram_instance(macro)])["mapping"]["MACROS"][macro.cell]
    assert entry["spice"] == [str(netlist)]


def test_two_netlist_views_are_ambiguous(tmp_path):
    cdl = tmp_path / "sram.cdl"
    cdl.write_text(".SUBCKT a VDD! VSS!\n.ENDS\n", encoding="utf-8")
    netlist = tmp_path / "sram.spice"
    netlist.write_text(".SUBCKT b VDD! VSS!\n.ENDS\n", encoding="utf-8")
    macro = sram_macro(sram_pins(), views={"cdl": str(cdl), "schematic_spice": str(netlist)})
    with pytest.raises(ValueError, match="LibreLane consumes one"):
        emit_librelane([sram_instance(macro)])


def test_pex_netlist_is_not_emitted_as_the_lvs_netlist(tmp_path):
    pex = tmp_path / "sram.pex.spice"
    pex.write_text(".SUBCKT a VDD! VSS!\n.ENDS\n", encoding="utf-8")
    macro = sram_macro(sram_pins(), views={"pex_spice": str(pex)})
    entry = emit_librelane([sram_instance(macro)])["mapping"]["MACROS"][macro.cell]
    assert "spice" not in entry


# -- PowerDomain as a first-class object -------------------------------------

from litex_tapeout.ip.macro import PowerDomain  # noqa: E402


def sram_macro_with_domains(domains, **pin_kwargs):
    return MacroDefinition(
        name="sram",
        cell="RM_IHPSG13_1P_1024x32_c2_bm_bist",
        gds_cell="RM_IHPSG13_1P_1024x32_c2_bm_bist",
        pdk="ihp-sg13cmos5l",
        pins=sram_pins(**pin_kwargs),
        views={},
        keepout_um=0,
        power_domains=domains,
    )


def test_declared_power_domain_carries_the_electrical_intent():
    macro = sram_macro_with_domains(
        (PowerDomain("core", voltage_v=1.2, purpose="memory", shared_ground=True),))
    domain = macro.power_domains[0]
    assert (domain.name, domain.voltage_v, domain.purpose, domain.shared_ground) == (
        "core", 1.2, "memory", True)
    emitted = emit_librelane([sram_instance(macro)])["power_domains"]
    assert emitted == [{
        "cell": "RM_IHPSG13_1P_1024x32_c2_bm_bist",
        "name": "core",
        "voltage_v": 1.2,
        "purpose": "memory",
        "shared_ground": True,
        "body_bias": "none",
    }]


def test_pins_may_not_use_an_undeclared_power_domain():
    with pytest.raises(ValueError, match="undeclared power domain"):
        sram_macro_with_domains((PowerDomain("io", voltage_v=3.3),))


def test_declared_power_domain_must_have_pins():
    with pytest.raises(ValueError, match="declares no pins"):
        sram_macro_with_domains((PowerDomain("core"), PowerDomain("io")))
    with pytest.raises(ValueError, match="declares no pins"):
        sram_macro_with_domains((PowerDomain("core"), PowerDomain("ghost")))


def test_separate_body_bias_requires_a_body_pin():
    with pytest.raises(ValueError, match="has no body/bulk pin"):
        sram_macro_with_domains((PowerDomain("core", body_bias="separate"),))
    macro = sram_macro_with_domains((PowerDomain("core", body_bias="separate"),), body=True)
    assert macro.power_domains[0].body_bias == "separate"


def test_body_pin_with_body_bias_none_is_rejected():
    with pytest.raises(ValueError, match="declares body_bias='none'"):
        sram_macro_with_domains((PowerDomain("core"),), body=True)


def test_shared_ground_must_be_declared_when_domains_are_declared():
    pins = (
        Pin("VDD!", "inout", "supply", "core-supply", SUPPLY, supply_domain="core"),
        Pin("VDDIO!", "inout", "supply", "io-supply", SUPPLY, supply_domain="io"),
        Pin("VSS!", "inout", "ground", "core-ground", SUPPLY, supply_domain="core"),
        Pin("VSSIO!", "inout", "ground", "io-ground", SUPPLY, supply_domain="io"),
    )
    shared = NetContract("VSS", "ground", "shared-ground")
    connections = {
        "VDD!": NetContract("VDD", "supply", "core-supply"),
        "VDDIO!": NetContract("VDDIO", "supply", "io-supply"),
        "VSS!": shared,
        "VSSIO!": shared,
    }

    def build(domains):
        return MacroDefinition(
            name="sram", cell="RM", gds_cell="RM", pdk="ihp-sg13cmos5l",
            pins=pins, views={}, keepout_um=0, power_domains=domains,
        )

    undeclared_share = build((PowerDomain("core", voltage_v=1.2),
                              PowerDomain("io", voltage_v=3.3, purpose="io")))
    with pytest.raises(ValueError, match="without declaring shared_ground"):
        _collect_contracts([MacroInstance(undeclared_share, "u_sram", connections, (0.0, 0.0))])

    allowed = build((PowerDomain("core", voltage_v=1.2, shared_ground=True),
                     PowerDomain("io", voltage_v=3.3, purpose="io")))
    _collect_contracts([MacroInstance(allowed, "u_sram", connections, (0.0, 0.0))])
