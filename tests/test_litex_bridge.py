"""D: the LiteX simulation module for the analog/digital boundary.

The module is compiled and then driven through its real ``ext_module_s``
callbacks, so these tests fail if the C code stops recording, stops applying the
a2d response, or stops refusing a missing pad or contract.
"""

import json
import shutil
import subprocess

import pytest

from litex_tapeout.sim.litex_bridge import (
    MODULE_NAME,
    BridgeModuleError,
    add_analog_bridge,
    bridge_args,
    build_harness,
    build_module,
    build_options,
    litex_sim_core,
    read_trace,
    write_response,
)

pytestmark = pytest.mark.skipif(
    shutil.which("gcc") is None, reason="a C compiler is needed to build the module")

PINS = [
    {"name": "en", "pad": "en", "direction": "d2a", "v_low": 0.0, "v_high": 1.2},
    {"name": "cmp", "pad": "cmp", "direction": "a2d", "threshold": 0.6, "hysteresis": 0.05},
]


@pytest.fixture(scope="module")
def workspace(tmp_path_factory):
    directory = tmp_path_factory.mktemp("bridge")
    harness = build_harness(directory / "harness")
    write_response(directory / "response.txt", [(0.0, 0.0), (100e-9, 5.0)])
    (directory / "contract.json").write_text('{"pins": []}', encoding="utf-8")
    (directory / "analog.spice").write_text("* analog island\n", encoding="utf-8")
    return {"directory": directory, "harness": harness}


def run_harness(workspace, *, contract=None, extra=(), name="trace.jsonl"):
    directory = workspace["directory"]
    args = bridge_args(
        contract=contract or directory / "contract.json",
        netlist=directory / "analog.spice",
        trace=directory / name,
        response=directory / "response.txt",
        pins=PINS,
    )
    path = directory / f"{name}.args.json"
    path.write_text(json.dumps(args), encoding="utf-8")
    return subprocess.run([str(workspace["harness"]), str(path), *extra],
                          capture_output=True, text=True), directory / name


def test_module_builds_against_the_litex_simulation_core(tmp_path):
    assert (litex_sim_core() / "modules.h").exists()
    shared_object = build_module(tmp_path / f"{MODULE_NAME}.so")
    assert shared_object.exists()
    symbols = subprocess.run(["nm", "-D", "--defined-only", str(shared_object)],
                             capture_output=True, text=True)
    # the runner dlopen()s the object and looks for exactly this entry point
    assert "litex_sim_ext_module_init" in symbols.stdout


def test_harness_records_d2a_events_and_applies_the_a2d_response(workspace):
    completed, trace_path = run_harness(workspace)
    assert completed.returncode == 0, completed.stderr
    assert "en=1 cmp=1" in completed.stdout
    trace = read_trace(trace_path)
    assert trace["summary"]["ticks"] == 20
    assert trace["summary"]["events"] == 2
    events = {(event["pin"], event["level"]): event for event in trace["events"]}
    # 0.6 V of a 0->5 V ramp over 100 ns is crossed at 12 ns, seen on the 20 ns tick
    assert events[("cmp", 1)]["direction"] == "a2d"
    assert events[("cmp", 1)]["t_ps"] == 20000
    # the d2a pad was raised at tick 5, 10 ns apart
    assert events[("en", 1)]["direction"] == "d2a"
    assert events[("en", 1)]["t_ps"] == 50000


def test_missing_pad_is_refused(workspace):
    completed, _ = run_harness(workspace, extra=("missing_pad",), name="pad.jsonl")
    assert completed.returncode == 0, completed.stderr
    assert "add_pads_rejected=-1" in completed.stdout


def test_missing_contract_is_refused(workspace):
    completed, _ = run_harness(workspace, contract="/nonexistent/contract.json",
                               extra=("expect_reject",), name="contract.jsonl")
    assert completed.returncode == 0, completed.stderr
    assert "new_sess_rejected=" in completed.stdout
    assert "does not exist" in completed.stderr


def test_trace_without_a_summary_is_refused(tmp_path):
    path = tmp_path / "partial.jsonl"
    path.write_text('{"t_ps": 0, "pin": "en", "level": 1}\n', encoding="utf-8")
    with pytest.raises(BridgeModuleError, match="no summary record"):
        read_trace(path)


def test_registration_and_build_options():
    from litex.build.sim.config import SimConfig

    sim_config = SimConfig()
    args = add_analog_bridge(sim_config, contract="contract.json", netlist="analog.spice",
                             trace="bridge.jsonl", pins=PINS)
    assert args["pins"] == PINS
    module = [entry for entry in sim_config.modules if entry["module"] == MODULE_NAME]
    assert len(module) == 1
    # SimConfig keeps plain names when no (name, index) tuple was given
    assert module[0]["interface"] == [MODULE_NAME, "sys_clk"]
    assert module[0]["args"]["trace"] == "bridge.jsonl"
    options = build_options()
    assert options["extra_mods"] == [MODULE_NAME]
    assert (options["extra_mods_path"].endswith("sim/modules"))


def test_bridge_args_validate_the_declaration():
    with pytest.raises(BridgeModuleError, match="at least one pin"):
        bridge_args(contract="c", netlist="n", trace="t", pins=[])
    with pytest.raises(BridgeModuleError, match="direction must be"):
        bridge_args(contract="c", netlist="n", trace="t",
                    pins=[{"name": "x", "pad": "x", "direction": "sideways"}])
    with pytest.raises(BridgeModuleError, match="needs a threshold"):
        bridge_args(contract="c", netlist="n", trace="t",
                    pins=[{"name": "x", "pad": "x", "direction": "a2d"}])


def test_response_writer_refuses_what_the_module_cannot_apply(tmp_path):
    with pytest.raises(BridgeModuleError, match="empty"):
        write_response(tmp_path / "r.txt", [])
    with pytest.raises(BridgeModuleError, match="strictly increasing"):
        write_response(tmp_path / "r.txt", [(1e-9, 1.0), (1e-9, 2.0)])
    written = write_response(tmp_path / "r.txt", [(0.0, 0.0), (1e-9, 1.2)])
    assert "1.000000000e-09" in written.read_text(encoding="utf-8")
