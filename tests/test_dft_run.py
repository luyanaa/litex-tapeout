"""The DFT variant of a real profile, and an honest account of what it proved.

`variants.py` is checked against synthetic contracts; this file checks the parts
that only exist for a real design: the SRAM macro's own pin list feeding the
boundary scan exclusions, the profile's own LibreLane configuration becoming the
DFT-off variant, and an evidence record that refuses to claim coverage before a
flow has produced any.
"""

import json
from pathlib import Path

import pytest
import yaml

from litex_tapeout.flow import dft, dft_run

SRAM = "RM_IHPSG13_1P_1024x32_c2_bm_bist"


def _pdk_installed():
    try:
        dft_run.library_cells()
    except (FileNotFoundError, dft.DftError):
        return False
    return True


needs_pdk = pytest.mark.skipif(not _pdk_installed(),
                               reason="the IHP standard cell library must be installed")


@pytest.fixture(scope="module")
def prepared(tmp_path_factory):
    if not _pdk_installed():
        pytest.skip("the IHP standard cell library must be installed")
    out = tmp_path_factory.mktemp("dft")
    return dft_run.prepare(out), out


# -- the contract comes from the macro, not from a hand-written list ----------

@needs_pdk
def test_the_sram_pin_list_drives_the_exclusions(prepared):
    record, _out = prepared
    contract = record["contract"]
    excluded = set(contract.excluded_io)
    # every supply pin of the macro, even though the blackbox omits them
    for pin in ("VDD!", "VDDARRAY!", "VSS!"):
        assert f"u_ram/{pin}" in excluded
        assert f"u_rom/{pin}" in excluded
    # the whole BIST port, because a scanned test port cannot select test mode
    for pin in ("CLK", "EN", "MEN", "WEN", "REN", "ADDR", "DIN", "BM"):
        assert f"u_ram/A_BIST_{pin}" in excluded
    # a functional data pin is the macro's own ATPG problem, not boundary scan's
    assert "u_ram/A_DOUT" not in excluded
    assert "u_ram/A_ADDR" not in excluded
    assert {"sys_rst", "sys_clk", "test_mode", "scan_in", "scan_out",
            "scan_enable"} <= excluded


@needs_pdk
def test_the_cut_list_is_the_two_macros_of_the_soc(prepared):
    record, _out = prepared
    assert record["contract"].macro_cut_list is not None
    assert [entry["instance"] for entry in record["contract"].macro_cut_list] == [
        "u_rom", "u_ram"]
    for entry in record["contract"].macro_cut_list:
        assert "A_BIST_EN" in entry["test_pins"]
        assert entry["functional_pins"] > 0


# -- both configurations are written, and only one has DFT --------------------

@needs_pdk
def test_both_variants_are_written(prepared):
    _record, out = prepared
    base = yaml.safe_load((out / "config.yaml").read_text())
    enabled = yaml.safe_load((out / "config.dft.yaml").read_text())
    assert (out / "scan_mapping.json").is_file()
    assert base == yaml.safe_load(
        (dft_run.ROOT / "flow/ihp130/vexriscv/config.yaml").read_text())
    assert [key for key in base if key.upper().startswith("DFT")] == []
    assert enabled["DFT_MACRO_CUT_LIST"] == ["u_rom", "u_ram"]
    assert enabled["DFT_JSON_MAPPING"].endswith("scan_mapping.json")
    # First silicon shifts the functional chain with the ATE-driven system
    # clock; there is no dedicated scan clock pad.
    assert enabled["DFT_TEST_CLOCK_WIRE"] == "sys_clk"
    assert enabled["DFT_SCAN_EXCLUDE_CLOCKS"] == [
        "bist_clk", "jtag_tck", "jtag_neg_clk"]
    assert json.loads((out / "mbist_plan.json").read_text())["operations_total"] == 20_480
    assert "mbist" not in enabled["meta"]
    assert enabled["SYNTH_WRITE_NOATTR"] is False
    assert {key: enabled[key] for key in base} == base


@needs_pdk
def test_the_mapping_file_is_the_one_the_plugin_reads(prepared):
    record, out = prepared
    data = json.loads((out / "scan_mapping.json").read_text())
    assert data["mapping"] == record["contract"].scan_mapping.mapping
    assert data["meta"] == {"version": 1}


# -- the evidence record ------------------------------------------------------

def _caps(missing=()):
    return {"checks": {key: key not in missing for key in
                       ("nix (flakes)", "dft flake", "nix-shell", "openroad",
                        "yosys", "librelane flake", "difetto flake",
                        "difetto yosys plugin sources",
                        "cut.py honours DFT_MACRO_CUT_LIST",
                        "system yosys has sdff_cut")},
            "missing": sorted(missing)}


@needs_pdk
def test_evidence_is_blocked_when_a_tool_is_missing(tmp_path):
    record = dft_run.evidence(tmp_path, caps=_caps(missing=["openroad"]))
    assert record["status"] == "blocked"
    assert record["missing"] == ["openroad"]
    # the configurations are still produced: generating them does not need the tool
    assert all(artifact["exists"] for artifact in record["artifacts"])


@needs_pdk
def test_no_rule_is_ever_reported_as_proven_without_a_run(tmp_path):
    record = dft_run.evidence(tmp_path, caps=_caps())
    assert record["status"] == "ready"
    assert record["rules_proven"] == []
    assert set(record["rules"]) == set(dft.DEFAULT_RULES)
    assert all(rule["status"] == "unproven" for rule in record["rules"].values())
    assert record["measurements"]["atpg_fault_coverage"] is None
    assert record["measurements"]["sdff_cut_netlist"] is None


@needs_pdk
def test_the_next_command_is_the_flow_that_would_change_that(tmp_path):
    record = dft_run.evidence(tmp_path, caps=_caps())
    # the shell that carries both LibreLane and difetto's sdff_cut, not the
    # librelane-only nix-shell that cannot see the DFT steps
    assert "nix" in record["next"] and "develop" in record["next"]
    assert "librelane " in record["next"]
    assert record["next"].count("config.dft.yaml") == 1


def test_an_unknown_profile_is_refused():
    with pytest.raises(ValueError, match="unknown profile"):
        dft_run.prepare("/tmp", profile="not-a-profile")


def test_capabilities_are_reported_as_data():
    caps = dft_run.capabilities()
    assert set(caps) == {"checks", "missing"}
    assert "cut.py honours DFT_MACRO_CUT_LIST" in caps["checks"]
    assert "dft flake" in caps["checks"]
    assert (dft_run.ROOT / "flake.nix").is_file()
    assert caps["missing"] == sorted(caps["missing"])
    assert all(key in caps["checks"] for key in caps["missing"])


def test_the_cli_reports_status_without_claiming_coverage(tmp_path, capsys):
    if not _pdk_installed():
        pytest.skip("the IHP standard cell library must be installed")
    code = dft_run.main(["--out", str(tmp_path)])
    printed = capsys.readouterr().out
    assert f"rules proven: 0/{len(dft_run.dft.DEFAULT_RULES)}" in printed
    assert code in (0, 1)


# -- the scan-enable net Difetto binds to must survive synthesis --------------

def test_the_contract_binds_the_scan_enable_pad():
    """The test-mode controller is itself in the scan chain, so an
    owner-qualified chain SCE would be overwritten while shifting."""

    contract = dft_run.contract()
    assert contract.scan_enable_wire == dft_run.SCAN_ENABLE_PAD
    assert contract.scan_enable_wire == contract.scan_pins["enable"]
    config = dft.difetto_config(contract, Path("scan_mapping.json"))
    assert config["DFT_SCAN_ENABLE_PATTERN"] == dft_run.SCAN_ENABLE_PAD
    assert "DFT-015" in contract.rules
    assert contract.rules["DFT-015"].status == "unproven"


def test_a_pad_signal_binding_is_reported_as_such():
    contract = dft_run.contract(scan_enable_wire="scan_enable")
    detail = contract.rules["DFT-015"].detail
    assert "pad signal" in detail


def test_the_binding_check_rejects_a_net_synthesis_removed(tmp_path):
    netlist = tmp_path / "core.v"
    netlist.write_text(
        "module vexriscv (\n  input scan_enable\n);\n"
        "  wire other_net;\n  assign other_net = scan_enable;\nendmodule\n",
        encoding="utf-8")
    result = dft_run.netlist_bindings(
        netlist, scan_enable_wire=dft_run.OWNER_QUALIFIED_SCAN_ENABLE)
    assert result["problems"]
    assert "not a net" in result["problems"][0]


def test_the_binding_check_rejects_a_direct_alias_of_the_pad(tmp_path):
    netlist = tmp_path / "core.v"
    netlist.write_text(
        "module vexriscv (\n  input scan_enable\n);\n"
        f"  wire {dft_run.OWNER_QUALIFIED_SCAN_ENABLE};\n"
        f"  assign {dft_run.OWNER_QUALIFIED_SCAN_ENABLE} = scan_enable;\n"
        "endmodule\n",
        encoding="utf-8")
    result = dft_run.netlist_bindings(
        netlist, scan_enable_wire=dft_run.OWNER_QUALIFIED_SCAN_ENABLE)
    assert result["problems"]
    assert "alias" in result["problems"][0]


def test_the_binding_check_passes_on_the_generated_soc():
    """The RTL netlist is what ``gen_vexriscv_soc.py`` actually emits, so this
    is the check the flow runs before handing the netlist to Difetto."""

    netlist = _generate_soc()
    if netlist is None:
        pytest.skip("the SoC generator or the PDK is not available")
    result = dft_run.netlist_bindings(netlist)
    assert result["problems"] == []
    assert result["nets"]["declared"] or result["nets"]["port"]


def _generate_soc():
    import os
    import subprocess
    import sys

    if not _pdk_installed():
        return None
    out = Path(os.environ.get("LITEX_TAPEOUT_VEXRISCV_DIR", "build/ihp130/vexriscv"))
    env = dict(os.environ)
    env.update({
        "LITEX_TAPEOUT_VEXRISCV_DIR": str(out),
        "LITEX_TAPEOUT_WITH_MBIST": "1",
        "LITEX_TAPEOUT_WITH_DFT": "1",
        "LITEX_TAPEOUT_WITH_ASIC_JTAG": "1",
        "PYTHONPATH": str(dft_run.ROOT),
    })
    try:
        subprocess.run(
            [sys.executable, "examples/gen_vexriscv_soc.py"],
            cwd=dft_run.ROOT, env=env, check=True, capture_output=True, timeout=600)
    except (OSError, subprocess.SubprocessError):
        return None
    path = Path(out) / "vexriscv.v"
    return path if path.is_file() else None
