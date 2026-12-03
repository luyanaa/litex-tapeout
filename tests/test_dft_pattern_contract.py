"""The pattern/artifact contract, and the coverage Quaigh actually reported.

Two things in ``deps/difetto`` decide whether a green DFT result means anything,
and both fail *silently* if they are wrong, so both are tested directly here
without the plugin's nix environment (the two modules are standard-library
only; nothing below imports ``bitarray`` or Yosys):

* ``scripts/common/contract.py`` -- the JSON sidecar that binds a chain-order
  pattern file to the netlist, chain YAML and cut-port-order patterns it was
  derived from. ``assemble.py`` rewrites patterns positionally and
  ``run_tvs.py`` compares them with ``zip()``, which stops at the shorter
  stream: without this, a truncated or stale file is a *pass* over fewer
  patterns than ATPG generated.
* ``scripts/common/atpg_report.py`` -- what ``quaigh atpg`` printed. The step
  used to take the first ``"<n>% coverage"`` in the log, which is the random
  stage; on this design that reported 88.18% where the patterns the flow goes
  on to simulate achieve 99.25%.

The log excerpt in ``ATPG_LOG`` is copied verbatim (progress bars aside) from
``build/ihp130/vexriscv/dft/atpg.log`` of the VexRiscv run.
"""

import importlib.util
import re
from pathlib import Path

import pytest

SCRIPTS = (
    Path(__file__).resolve().parent.parent
    / "deps"
    / "difetto"
    / "librelane_plugin_difetto"
    / "scripts"
)


def _load(name):
    spec = importlib.util.spec_from_file_location(
        f"difetto_{name}", SCRIPTS / "common" / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


contract = _load("contract")
atpg_report = _load("atpg_report")

#: What the VexRiscv ATPG run printed, in the order it printed it.
ATPG_LOG = (
    "\rAnalyzing network with 2671 inputs, 2920 outputs, 30137 gates, "
    "160972 possible faults, 48000 unique faults\n"
    "\rGenerated 448 random patterns, detecting 42328/48000 faults "
    "(88.18% coverage)\n"
    "\rKept 1949 patterns, detecting 47640/48000 faults (99.25% coverage)\n"
)


# -- the coverage number that reaches the metrics ------------------------------


def test_the_reported_coverage_is_the_final_stage_not_the_random_one():
    report = atpg_report.parse(ATPG_LOG)
    assert report["coverage"] == pytest.approx(99.25)
    # the first match in this log is the pre-compaction random stage: that is
    # what the old `break`-after-first-match parser published
    first = re.search(r"([\d.]+)% coverage", ATPG_LOG)
    assert first.group(1) == "88.18"
    assert report["coverage"] != pytest.approx(float(first.group(1)))


def test_the_fault_counts_make_the_percentage_checkable():
    report = atpg_report.parse(ATPG_LOG)
    assert report["unique_faults"] == 48000
    assert report["detected_faults"] == 47640
    assert report["possible_faults"] == 160972
    assert report["patterns"] == 1949
    assert report["gates"] == 30137
    # 47640/48000 is 99.25%, so the reported percentage and the counts agree
    assert report["detected_faults"] / report["unique_faults"] * 100 == pytest.approx(
        report["coverage"], abs=0.01
    )


def test_the_random_stage_is_kept_beside_the_final_one():
    report = atpg_report.parse(ATPG_LOG)
    assert report["random_patterns"] == 448
    assert report["random_coverage"] == pytest.approx(88.18)


def test_a_log_without_a_coverage_line_is_refused():
    with pytest.raises(atpg_report.AtpgReportError, match="no coverage was measured"):
        atpg_report.parse("Analyzing network with 1 inputs, 1 outputs, 0 gates, "
                          "0 possible faults, 0 unique faults\n")


def test_a_log_without_a_fault_universe_is_refused():
    with pytest.raises(atpg_report.AtpgReportError, match="fault universe"):
        atpg_report.parse("Kept 1 patterns, detecting 1/1 faults (100.00% coverage)")


def test_stages_that_disagree_on_the_fault_universe_are_refused():
    log = (
        "Analyzing network with 1 inputs, 1 outputs, 2 gates, 8 possible faults, "
        "4 unique faults\n"
        "Kept 2 patterns, detecting 1/4 faults (25.00% coverage)\n"
        "Kept 2 patterns, detecting 2/9 faults (22.22% coverage)\n"
    )
    with pytest.raises(atpg_report.AtpgReportError, match="fault universe"):
        atpg_report.parse(log)


def test_a_detected_count_above_the_total_is_refused():
    log = (
        "Analyzing network with 1 inputs, 1 outputs, 2 gates, 4 possible faults, "
        "4 unique faults\n"
        "Kept 2 patterns, detecting 5/4 faults (125.00% coverage)\n"
    )
    with pytest.raises(atpg_report.AtpgReportError, match="cannot be summarized"):
        atpg_report.parse(log)


def test_kept_patterns_must_equal_the_patterns_in_the_file():
    report = atpg_report.parse(ATPG_LOG)
    assert atpg_report.check_pattern_count(report, 1949)
    with pytest.raises(atpg_report.AtpgReportError, match="wrote 1948"):
        atpg_report.check_pattern_count(report, 1948)


# -- the contract that binds the patterns to their run ------------------------


def _contract(tmp_path, **overrides):
    inputs = {}
    for role in ("cut_netlist", "chain_yml", "raw_tvs", "raw_au"):
        path = tmp_path / f"{role}.txt"
        path.write_text(f"{role}\n", encoding="utf8")
        inputs[role] = path
    outputs = {}
    for role in ("tvs", "au", "mask"):
        path = tmp_path / f"{role}.bin"
        path.write_bytes(role.encode())
        outputs[role] = path
    kwargs = dict(
        design="vexriscv",
        # one chain of eight, which is the single-chain case these tests are about;
        # multi-chain geometry has its own file (test_scan_pattern_io.py)
        chains=[{"id": 0, "length": 8, "padding": 0,
                 "scan_in": "scan_in_0", "scan_out": "scan_out_0"}],
        pattern_count=2,
        input_width=4,
        output_width=3,
        inputs=inputs,
        outputs=outputs,
    )
    kwargs.update(overrides)
    built = contract.build(**kwargs)
    contract.save(tmp_path / "pattern-contract.json", built)
    return built, inputs, outputs


def test_a_contract_survives_a_round_trip(tmp_path):
    built, _, _ = _contract(tmp_path)
    again = contract.load(tmp_path / "pattern-contract.json")
    assert again == built
    assert again["design"] == "vexriscv"
    assert again["bit_order"] == "msb-first"
    assert again["fault_model"] == "stuck-at"
    assert again["inputs"]["cut_netlist"]["sha256"] == contract.digest_file(
        tmp_path / "cut_netlist.txt"
    )


def test_a_missing_contract_is_refused_rather_than_ignored(tmp_path):
    with pytest.raises(contract.ContractError, match="no pattern contract"):
        contract.load(tmp_path / "absent.json")


def test_a_contract_from_another_schema_is_refused(tmp_path):
    built, _, _ = _contract(tmp_path)
    built["schema_version"] = contract.SCHEMA_VERSION + 1
    with pytest.raises(contract.ContractError, match="schema"):
        contract.check_shape(built)


def test_a_contract_for_another_fault_model_is_refused(tmp_path):
    built, _, _ = _contract(tmp_path)
    built["fault_model"] = "transition"
    with pytest.raises(contract.ContractError, match="transition"):
        contract.check_shape(built)


def test_a_contract_whose_bit_order_is_unknown_is_refused(tmp_path):
    built, _, _ = _contract(tmp_path)
    built["bit_order"] = "lsb-first"
    with pytest.raises(contract.ContractError, match="bit order"):
        contract.check_shape(built)


def test_an_artifact_that_changed_after_assembly_is_refused(tmp_path):
    built, _, outputs = _contract(tmp_path)
    contract.check_files(built, {"outputs": outputs}, groups=("outputs",))
    outputs["tvs"].write_bytes(b"tvs\x00")  # e.g. truncated by a rerun
    with pytest.raises(contract.ContractError, match="tvs.bin has changed"):
        contract.check_files(built, {"outputs": outputs}, groups=("outputs",))


def test_a_recorded_artifact_that_was_not_provided_is_refused(tmp_path):
    built, _, outputs = _contract(tmp_path)
    provided = dict(outputs)
    del provided["mask"]
    with pytest.raises(contract.ContractError, match="was not provided"):
        contract.check_files(built, {"outputs": provided})


def test_a_pattern_of_the_wrong_width_is_refused(tmp_path):
    built, _, _ = _contract(tmp_path)
    assert contract.check_patterns(
        built, ["10101010", "01010101"], width_key="pattern_width", what="test vector"
    ) == 2
    with pytest.raises(contract.ContractError, match="pattern 2 has 7 bits"):
        contract.check_patterns(
            built, ["10101010", "0101010"], width_key="pattern_width", what="test vector"
        )


def test_more_test_vectors_than_golden_outputs_is_refused(tmp_path):
    built, _, _ = _contract(tmp_path, pattern_count=3)
    with pytest.raises(contract.ContractError, match="would stop at the shorter one"):
        contract.check_counts(built, patterns=3, golden=2)


def test_a_pattern_file_that_is_shorter_than_the_contract_is_refused(tmp_path):
    built, _, _ = _contract(tmp_path, pattern_count=2)
    with pytest.raises(contract.ContractError, match="truncated or replaced"):
        contract.check_counts(built, patterns=1, golden=1)


def test_a_batch_outside_the_pattern_set_is_refused(tmp_path):
    built, _, _ = _contract(tmp_path, pattern_count=2)
    contract.check_batch(built, batch_from=0, batch_to=-1)
    contract.check_batch(built, batch_from=1, batch_to=1)
    for batch_from, batch_to, message in (
        (2, -1, "only 2 patterns"),
        (0, 2, "only 2 patterns"),
        (1, 0, "is empty"),
        (-1, -1, "negative"),
    ):
        with pytest.raises(contract.ContractError, match=message):
            contract.check_batch(built, batch_from=batch_from, batch_to=batch_to)


# -- the wiring: the steps have to use the two modules above ------------------


def _read(*parts):
    return (SCRIPTS / Path(*parts)).read_text(encoding="utf8")


def test_the_atpg_step_no_longer_reports_the_first_coverage_it_finds():
    steps = _read("..", "steps.py")
    assert "coverage_rx" not in steps
    assert "parse_atpg_report(" in steps
    assert "check_pattern_count(" in steps
    # and it publishes the counts, so the percentage is checkable afterwards
    for metric in (
        "design__atpg__coverage",
        "design__atpg__faults__unique",
        "design__atpg__faults__detected",
        "design__atpg__patterns",
    ):
        assert metric in steps


def test_the_atpg_step_passes_the_generation_options_through():
    steps = _read("..", "steps.py")
    for flag in ("--num-random", "--seed", "--num-cycles", "--with-redundant-faults"):
        assert f'"{flag}"' in steps


def test_the_assembly_step_writes_the_contract():
    assemble = _read("pyosys", "assemble.py")
    assert '"--contract-out"' in assemble
    assert "save(contract_out" in assemble
    # the widths are checked before a pattern is written, not by zip() silently
    assert "has {tv_width} inputs" in assemble
    assert "has {au_width} outputs" in assemble
    assert "strict=True" in assemble
    steps = _read("..", "steps.py")
    assert "DesignFormat.contract" in steps
    assert '"pattern-contract.json"' in steps


def test_the_simulation_step_verifies_the_contract_before_it_runs():
    run_tvs = _read("cocotb", "run_tvs.py")
    assert '"--contract"' in run_tvs
    assert "CURRENT_CONTRACT" in run_tvs
    assert "check_files(" in run_tvs
    # zip_longest, so unequal streams are reported instead of absorbed
    assert "itertools.zip_longest" in run_tvs
    assert "zip(read_patterns_bin" not in run_tvs
    # a batch that ran nothing is not a pass
    assert "no test vector ran" in run_tvs
