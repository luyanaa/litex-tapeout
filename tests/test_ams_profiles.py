"""Fidelity (F0-F4) and coupling (C0-C4) are independent, and a level is not a result."""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sim"))

import ams  # noqa: E402
from litex_tapeout.ip.simulation import (  # noqa: E402
    BridgeContract,
    SimulationContractError,
    SimulationProfile,
    SimulationView,
)


def view(fidelity="F1", kind=None, **over):
    kinds = {"F0": "systemverilog", "F1": "characterized", "F2": "verilog_a",
             "F3": "spice", "F4": "spice"}
    simulators = {"F0": "verilator", "F1": "python", "F2": "ngspice",
                  "F3": "ngspice", "F4": "ngspice"}
    data = {"kind": kind or kinds[fidelity], "simulator": simulators[fidelity]}
    if fidelity != "F0":
        data.setdefault("path", "model.file")
    if fidelity == "F4":
        data.update(post_layout=True, corner="tt")
    data.update(over)
    return SimulationView(fidelity, **data)


def profile(fidelity="F1", coupling="C0", **over):
    data = {"sync_tolerance_ns": 1.0} if coupling in {"C2", "C3", "C4"} else {}
    data.update(over)
    return SimulationProfile("u_bandgap", view(fidelity), coupling, **data)


# -- the two ladders ----------------------------------------------------------

def test_levels_are_two_independent_ladders():
    levels = ams.levels()
    assert list(levels) == ["fidelity", "coupling"]
    assert list(levels["fidelity"]) == ["F0", "F1", "F2", "F3", "F4"]
    assert list(levels["coupling"]) == ["C0", "C1", "C2", "C3", "C4"]
    # F4 + C0 (post-layout standalone) and F1 + C3 (fast SoC regression) are
    # both meaningful: neither ladder constrains the other.
    assert profile("F4", "C0").level == "F4+C0"
    assert profile("F1", "C3").level == "F1+C3"


def test_fidelity_view_kind_and_simulator_must_match():
    with pytest.raises(SimulationContractError, match="cannot be built from a 'spice' view"):
        SimulationView("F0", "spice", path="x.spice", simulator="verilator")
    with pytest.raises(SimulationContractError, match="not one of"):
        SimulationView("F3", "spice", path="x.spice", simulator="verilator")
    with pytest.raises(SimulationContractError, match="must be marked post_layout=True"):
        SimulationView("F4", "spice", path="x.spice", simulator="ngspice")
    with pytest.raises(SimulationContractError, match="needs an explicit corner"):
        SimulationView("F4", "spice", path="x.spice", simulator="ngspice", post_layout=True)
    with pytest.raises(SimulationContractError, match="non-RTL view needs a model file"):
        SimulationView("F3", "spice", simulator="ngspice")


def test_coupling_requires_a_dynamic_model_and_a_tolerance():
    with pytest.raises(SimulationContractError, match="needs a continuously varying model"):
        SimulationProfile("u_bg", view("F0"), "C3", sync_tolerance_ns=1.0)
    with pytest.raises(SimulationContractError, match="declares the synchronization tolerance"):
        SimulationProfile("u_bg", view("F1"), "C2")
    with pytest.raises(SimulationContractError, match="must name its analog island"):
        SimulationProfile("u_bg", view("F2"), "C4", sync_tolerance_ns=1.0)
    assert SimulationProfile("u_bg", view("F2"), "C4", sync_tolerance_ns=1.0,
                             analog_island="bandgap_island").level == "F2+C4"


# -- bridges ------------------------------------------------------------------

def test_electrical_nodes_get_no_boolean_bridge():
    node = BridgeContract("vref", "electrical", discipline="electrical")
    assert node.discipline == "electrical"
    with pytest.raises(SimulationContractError, match="cannot carry digital bridge fields"):
        BridgeContract("vref", "electrical", discipline="electrical", threshold_high_v=0.8)
    with pytest.raises(SimulationContractError, match="declares its discipline"):
        BridgeContract("vref", "electrical")


def test_digital_driver_needs_a_real_driver_model():
    with pytest.raises(SimulationContractError, match="needs rise_time_ns and fall_time_ns"):
        BridgeContract("start", "digital_to_analog", domain="digital_1v2")
    with pytest.raises(SimulationContractError, match="needs the supply domain"):
        BridgeContract("start", "digital_to_analog", rise_time_ns=0.5, fall_time_ns=0.5)
    ok = BridgeContract("start", "digital_to_analog", domain="digital_1v2",
                        rise_time_ns=0.5, fall_time_ns=0.5, output_impedance_ohm=50)
    assert ok.high_z is False


def test_analog_to_digital_needs_ordered_thresholds():
    with pytest.raises(SimulationContractError, match="needs threshold_high_v and threshold_low_v"):
        BridgeContract("done", "analog_to_digital", threshold_high_v=0.8)
    with pytest.raises(SimulationContractError, match="must exceed"):
        BridgeContract("done", "analog_to_digital", threshold_high_v=0.4, threshold_low_v=0.8)
    with pytest.raises(SimulationContractError, match="hysteresis_v cannot be negative"):
        BridgeContract("done", "analog_to_digital", threshold_high_v=0.8,
                       threshold_low_v=0.4, hysteresis_v=-0.1)
    ok = BridgeContract("done", "analog_to_digital", threshold_high_v=0.8,
                        threshold_low_v=0.4, hysteresis_v=0.05, delay_ns=2.0)
    assert ok.threshold_high_v == 0.8


# -- the verdict --------------------------------------------------------------

def test_declaring_pex_is_not_a_result(tmp_path):
    pex = tmp_path / "bandgap_pex.spice"
    pex.write_text(".SUBCKT bandgap_top AVDD AVSS vref\n.ENDS\n", encoding="utf-8")
    report = ams.check([profile("F4", "C0")], {"u_bandgap": {"view": str(pex)}})
    assert report["u_bandgap"]["status"] == ams.UNPROVEN
    # the device-PEX level also needs the boundary RC it claims to include
    assert "boundary_spef" in report["u_bandgap"]["values"]["missing"]


def test_a_solved_run_with_evidence_passes(tmp_path):
    pex = tmp_path / "bandgap_pex.spice"
    pex.write_text(".SUBCKT bandgap_top AVDD AVSS vref\n.ENDS\n", encoding="utf-8")
    spef = tmp_path / "boundary.spef"
    spef.write_text("*SPEF\n", encoding="utf-8")
    log = tmp_path / "ngspice.log"
    log.write_text("No. of Data Rows : 120\n", encoding="utf-8")
    evidence = tmp_path / "evidence.json"
    evidence.write_text("{}", encoding="utf-8")
    artifacts = {"u_bandgap": {
        "view": str(pex), "boundary_spef": str(spef), "run_log": str(log),
        "evidence": str(evidence),
    }}
    report = ams.check([profile("F4", "C0")], artifacts)
    assert report["u_bandgap"]["status"] == ams.PASS


def test_non_convergence_fails(tmp_path):
    log = tmp_path / "ngspice.log"
    log.write_text("doAnalyses: TRAN:  Timestep too small\n", encoding="utf-8")
    artifacts = {"u_bandgap": {"view": str(log), "run_log": str(log), "converged": False}}
    report = ams.check([profile("F1", "C0")], artifacts)
    assert report["u_bandgap"]["status"] == ams.FAIL


def test_coupling_artifacts_are_required(tmp_path):
    log = tmp_path / "run.log"
    log.write_text("ok\n", encoding="utf-8")
    bridge = tmp_path / "bridge.json"
    bridge.write_text("{}\n", encoding="utf-8")
    artifacts = {"u_bandgap": {"run_log": str(log), "bridge_contract": str(bridge)}}
    partial = ams.check([profile("F1", "C3")], artifacts)
    assert partial["u_bandgap"]["status"] == ams.UNPROVEN
    assert "event_log" in partial["u_bandgap"]["values"]["missing"]
    with_evidence = {"u_bandgap": {
        "run_log": str(log), "bridge_contract": str(bridge),
        "event_log": str(log), "evidence": str(bridge),
    }}
    assert ams.check([profile("F1", "C3")], with_evidence)["u_bandgap"]["status"] == ams.PASS


def test_a_run_without_evidence_is_unproven():
    artifacts = {"u_bandgap": {"run_log": str(Path(__file__))}}
    report = ams.check([profile("F3", "C2")], {
        "u_bandgap": {**artifacts["u_bandgap"],
                      "view": str(Path(__file__)),
                      "bridge_contract": str(Path(__file__))}})
    assert report["u_bandgap"]["status"] == ams.UNPROVEN
    assert "no evidence record" in report["u_bandgap"]["detail"]


def test_summary_is_fail_closed():
    assert ams.summarize({})["status"] == ams.UNPROVEN
    assert ams.summarize({"a": {"status": ams.PASS}})["status"] == ams.PASS
    assert ams.summarize({"a": {"status": ams.PASS},
                          "b": {"status": ams.UNPROVEN}})["status"] == ams.UNPROVEN
    summary = ams.summarize({"a": {"status": ams.FAIL}, "b": {"status": ams.UNPROVEN}})
    assert summary["status"] == ams.FAIL and summary["fail"] == ["a"]
