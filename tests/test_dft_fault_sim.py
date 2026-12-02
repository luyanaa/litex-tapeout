"""The independent stuck-at simulation: the parts that can be wrong quietly.

`deps/difetto/.../scripts/common/faults.py` and `fault_coverage.py` exist to
check the coverage Quaigh reports, so they have to be right in the ways a wrong
fault simulator is wrong but still convincing:

* the fault list -- which faults exist, and which polarity of a constant is a
  fault at all;
* the injection point -- a fault on a *net* is seen by every consumer, a fault
  on a *pin* by exactly one gate;
* the pattern packing -- bit *i* of a value has to be pattern *i*, or every
  number is a number about a different pattern set;
* the self-check -- the netlist has to reproduce the golden outputs before a
  coverage figure is worth reporting.

The circuits below are small enough to check by hand; the expected masks are
written out and were worked through by hand, not recorded from a run.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = (
    Path(__file__).resolve().parent.parent
    / "deps"
    / "difetto"
    / "librelane_plugin_difetto"
    / "scripts"
    / "common"
)


# the scripts import each other by plain module name, as they do when the step
# runs them; loading them by path needs that directory on the path
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def _load(name):
    spec = importlib.util.spec_from_file_location(f"difetto_{name}",
                                                  SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    # the module has to be in `sys.modules` while its body runs: `dataclass`
    # looks the defining module up there, and finds nothing otherwise
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


faults = _load("faults")
# `fault_coverage` does `import faults`, which would otherwise load a second
# copy of the module -- and then `except BenchError` would not catch the error
# the other copy raises
sys.modules.setdefault("faults", faults)
fault_coverage = _load("fault_coverage")
sys.modules.setdefault("fault_coverage", fault_coverage)
miter = _load("miter") if "miter" not in sys.modules else sys.modules["miter"]

AND_NOT = """\
INPUT(a)
INPUT(b)
OUTPUT(y)
OUTPUT(n)
y = AND(a, b)
n = NOT(y)
"""

# `a` reaches `x` directly and `y` through one pin: the two ways of naming a
# fault on the same net that must not be confused
SHARED = """\
INPUT(a)
INPUT(b)
OUTPUT(x)
OUTPUT(y)
n1 = NOT(a)
x = BUF(n1)
y = AND(a, b)
"""


def masks(text, patterns, golden=None):
    bench = faults.Bench.parse(text)
    if golden is None:
        golden = ["0" * len(bench.outputs)] * len(patterns)
    assignment = dict(
        zip(bench.inputs, fault_coverage.columns(patterns, len(bench.inputs), "p"),
            strict=True)
    )
    good = bench.evaluate(assignment, len(patterns))
    return {
        str(fault): faults.simulate_fault(bench, good, fault, len(patterns))
        for fault in faults.enumerate_faults(bench)
    }


# -- the fault list ---------------------------------------------------------


def test_both_polarities_of_every_net_and_pin_are_listed():
    bench = faults.Bench.parse(AND_NOT)
    listed = [str(fault) for fault in faults.enumerate_faults(bench)]
    assert listed == [
        "a stuck-at 0", "a stuck-at 1",
        "b stuck-at 0", "b stuck-at 1",
        "y stuck-at 0", "y stuck-at 1",
        "y/A0 stuck-at 0", "y/A0 stuck-at 1",
        "y/A1 stuck-at 0", "y/A1 stuck-at 1",
        "n stuck-at 0", "n stuck-at 1",
        "n/A0 stuck-at 0", "n/A0 stuck-at 1",
    ]


def test_a_constant_is_listed_once_and_only_with_the_faulting_polarity():
    bench = faults.Bench.parse("INPUT(a)\nv = VDD()\nOUTPUT(y)\ny = AND(a, v)\n")
    listed = [str(fault) for fault in faults.enumerate_faults(bench)
              if fault.net == "v"]
    # `v` stuck at 1 is the good circuit; only stuck-at-0 is a fault
    assert listed == ["v stuck-at 0"]


# -- injection: net faults versus pin faults --------------------------------


def test_every_fault_of_the_small_circuit_lands_on_the_patterns_it_should():
    # patterns: P0 = (a=1, b=1), P1 = (a=1, b=0); good y = (1, 0), n = (0, 1)
    assert masks(AND_NOT, ["11", "10"], ["10", "01"]) == {
        "a stuck-at 0": 0b01,
        "a stuck-at 1": 0b00,
        "b stuck-at 0": 0b01,
        "b stuck-at 1": 0b10,
        "y stuck-at 0": 0b01,
        "y stuck-at 1": 0b10,
        "y/A0 stuck-at 0": 0b01,
        "y/A0 stuck-at 1": 0b00,
        "y/A1 stuck-at 0": 0b01,
        "y/A1 stuck-at 1": 0b10,
        "n stuck-at 0": 0b10,
        "n stuck-at 1": 0b01,
        "n/A0 stuck-at 0": 0b01,
        "n/A0 stuck-at 1": 0b10,
    }


def test_a_net_fault_is_seen_by_every_consumer_and_a_pin_fault_by_one():
    # patterns: P0 = (a=1, b=1), P1 = (a=1, b=0); x = NOT(a), y = a AND b
    seen = masks(SHARED, ["11", "10"])
    # a stuck at 0 shows up on x for both patterns
    assert seen["a stuck-at 0"] == 0b11
    # ... while a stuck at 0 on `y`'s own first pin only shows up where y = 1
    assert seen["y/A0 stuck-at 0"] == 0b01


# -- pattern packing --------------------------------------------------------


def test_bit_i_of_a_value_is_pattern_i():
    # rows are patterns 0 and 1, so bit 0 of each word is the first row:
    # position 0 is "1","1"; position 3 is "1","0"
    assert fault_coverage.columns(["1001", "1100"], 4, "p") == [
        0b11, 0b10, 0b00, 0b01]


def test_a_pattern_of_the_wrong_width_is_refused():
    with pytest.raises(faults.BenchError, match="different runs"):
        fault_coverage.columns(["101"], 4, "pattern")


def test_pattern_rows_are_read_past_comments_and_indexes():
    assert fault_coverage.read_rows("* generated by quaigh\n1: 0101\n2: 1100\n") == [
        "0101", "1100"]


def test_parallel_patterns_agree_with_one_pattern_at_a_time():
    bench = faults.Bench.parse(SHARED)
    patterns = ["11", "10", "01", "00"]
    together = masks(SHARED, patterns)
    for fault in faults.enumerate_faults(bench):
        separately = 0
        for index, pattern in enumerate(patterns):
            assignment = dict(
                zip(bench.inputs,
                    fault_coverage.columns([pattern], len(bench.inputs), "p"),
                    strict=True)
            )
            good = bench.evaluate(assignment, 1)
            if faults.simulate_fault(bench, good, fault, 1):
                separately |= 1 << index
        assert together[str(fault)] == separately, str(fault)


# -- the netlist reader -----------------------------------------------------


def test_a_bench_that_is_not_topologically_sorted_is_refused():
    with pytest.raises(faults.BenchError, match="topologically"):
        faults.Bench.parse("INPUT(a)\nOUTPUT(y)\ny = NOT(n)\nn = NOT(a)\n")


def test_a_net_defined_twice_is_refused():
    with pytest.raises(faults.BenchError, match="defined twice"):
        faults.Bench.parse("INPUT(a)\nOUTPUT(y)\nx = NOT(a)\nx = BUF(a)\n")


def test_an_output_nothing_drives_is_refused():
    with pytest.raises(faults.BenchError, match="not driven"):
        faults.Bench.parse("INPUT(a)\nOUTPUT(y)\nOUTPUT(z)\ny = NOT(a)\n")


def test_an_unknown_gate_function_is_refused_rather_than_guessed():
    with pytest.raises(faults.BenchError, match="unknown gate function"):
        faults.Bench.parse("INPUT(a)\nOUTPUT(y)\ny = FOO(a)\n").evaluate({"a": 0}, 1)


# -- the self-check and the report -----------------------------------------


def test_a_golden_output_the_netlist_does_not_reproduce_stops_the_run():
    bench = faults.Bench.parse(AND_NOT)
    with pytest.raises(faults.BenchError, match="golden output"):
        fault_coverage.coverage(bench, ["11", "10"], ["10", "11"])


def test_the_self_check_passes_when_the_golden_outputs_are_the_right_ones():
    bench = faults.Bench.parse(AND_NOT)
    summary = fault_coverage.coverage(bench, ["11", "10"], ["10", "01"])
    assert summary["golden_checked"]["mismatched"] == 0
    assert summary["golden_checked"]["outputs"] == 2


def test_the_report_counts_each_polarity_and_keeps_the_undetected_names():
    bench = faults.Bench.parse(AND_NOT)
    summary = fault_coverage.coverage(bench, ["11", "10"], ["10", "01"],
                                     undetected_limit=5)
    assert summary["faults"] == 14
    assert summary["detected"] == 12
    assert summary["undetected"] == 2
    # `a sa1` and `y/A0 sa1` change nothing: both are stuck-at-1 faults
    assert summary["uncovered"] == {"sa0": 0, "sa1": 2}
    assert summary["undetected_examples"] == [
        "a stuck-at 1", "y/A0 stuck-at 1"]
    assert summary["ratio"] == pytest.approx(100.0 * 12 / 14)


def test_a_capped_run_says_it_was_capped():
    bench = faults.Bench.parse(AND_NOT)
    summary = fault_coverage.coverage(bench, ["11", "10"], ["10", "01"], max_faults=4)
    assert summary["faults"] == 4
    assert summary["capped_at"] == 4


def test_detected_by_counts_the_patterns_in_a_mask():
    assert faults.detected_by(0, 8) == 0
    assert faults.detected_by(0b1011, 8) == 3
    # bits outside the pattern count are not patterns
    assert faults.detected_by(0b1011, 2) == 2


# -- the real artifacts, when this machine has a run to look at ------------

RUN = Path("/grid/litex-tapeout/build/ihp130/vexriscv/dft")
ARTIFACTS = [RUN / "6-cutaway.bench", RUN / "7-test-vectors.txt", RUN / "7-golden.txt"]


@pytest.mark.skipif(not all(path.exists() for path in ARTIFACTS),
                    reason="no IHP DFT run on this machine")
def test_the_real_netlist_reproduces_the_real_golden_outputs():
    """The one check that makes a real coverage number mean anything.

    A capped fault list keeps this fast; what is being tested is the netlist
    reader and the pattern packing, which are shared with the full run.
    """

    bench = faults.Bench.parse(ARTIFACTS[0].read_text(errors="replace"))
    patterns = fault_coverage.read_rows(ARTIFACTS[1].read_text(errors="replace"))
    golden = fault_coverage.read_rows(ARTIFACTS[2].read_text(errors="replace"))
    assert len(patterns) == len(golden) > 0
    assert len(patterns[0]) == len(bench.inputs)
    assert len(golden[0]) == len(bench.outputs)

    summary = fault_coverage.coverage(bench, patterns, golden, max_faults=40)
    assert summary["golden_checked"]["mismatched"] == 0
    assert summary["gates"] == 30137
    # the first faults of the list are primary-input stuck-ats
    assert summary["faults"] == 40


# -- equivalence collapsing and the redundancy proof -----------------------


def test_equivalence_classes_cover_the_fault_list_and_are_checked_by_masks():
    bench = faults.Bench.parse(AND_NOT)
    listed = faults.enumerate_faults(bench)
    summary = fault_coverage.coverage(bench, ["11", "10"], ["10", "01"])
    # 14 faults collapse to: 4 primary-input faults, 4 for the AND, 2 for the NOT
    assert summary["classes"]["classes"] == 10
    assert summary["classes"]["detected_classes"] == 8
    assert summary["classes"]["undetected_classes"] == 2
    assert summary["classes"]["violations"] == []
    # the classes partition the list: every fault is in exactly one
    classes, violations = faults.equivalence_classes(
        bench, listed, [1] * len(listed))
    assert violations == []
    assert sorted(index for cls in classes for index in cls) == list(range(len(listed)))


def test_a_collapsing_rule_whose_members_disagree_is_reported_not_applied():
    bench = faults.Bench.parse(AND_NOT)
    listed = faults.enumerate_faults(bench)
    # lie about one member's mask: the rule must not survive that
    masks = [0] * len(listed)
    for index, fault in enumerate(listed):
        if fault.net == "y" and fault.pin == 0 and fault.value == 0:
            masks[index] = 0b1
    classes, violations = faults.equivalence_classes(bench, listed, masks)
    assert len(violations) == 1 and "y (AND)" in violations[0]
    assert sorted(index for cls in classes for index in cls) == list(range(len(listed)))


def test_the_testable_coverage_leaves_proven_redundant_classes_out():
    bench = faults.Bench.parse(AND_NOT)
    listed = faults.enumerate_faults(bench)
    classes = [[index] for index in range(len(listed))]
    masks = [1 if index < 10 else 0 for index in range(len(listed))]
    plain = faults.class_report(bench, listed, masks, classes, 2)
    assert plain["classes"] == 14 and plain["detected_classes"] == 10
    assert plain["testable_coverage"] == pytest.approx(100.0 * 10 / 14)
    proved = faults.class_report(bench, listed, masks, classes, 2, redundant=4)
    # four undetected classes are redundant, so they are not the design's fault
    assert proved["testable_classes"] == 10
    assert proved["testable_coverage"] == pytest.approx(100.0)
    undetected = faults.class_report(bench, listed, masks, classes, 2, missed=2)
    # a fault that is detectable but not covered stays in the denominator
    assert undetected["testable_coverage"] == pytest.approx(100.0 * 10 / 14)
    assert undetected["missed"] == 2


# -- writing a fault into a netlist ----------------------------------------


def test_a_pin_fault_changes_exactly_one_argument():
    text = "INPUT(a)\nINPUT(b)\nOUTPUT(y)\ny = AND(a, b)\nn = NOT(y)\n"
    mutated = faults.faulty_bench(text, faults.Fault("y", 0, pin=1))
    lines = mutated.splitlines()
    # declared before the first gate that reads it, not at the end of the file
    assert mutated.index("__fault_vss__ = VSS()") < mutated.index("y = AND(")
    assert "y = AND(a, __fault_vss__)" in lines
    assert "n = NOT(y)" in lines
    faults.Bench.parse(mutated)  # and it is still a netlist


def test_a_net_fault_rewrites_the_driver_or_every_consumer():
    text = "INPUT(a)\nOUTPUT(y)\nOUTPUT(z)\ny = AND(a, a)\nz = OR(a, y)\n"
    # the net is a gate output: its driver becomes the constant
    mutated = faults.faulty_bench(text, faults.Fault("y", 1))
    assert "y = BUF(__fault_vdd__)" in mutated.splitlines()
    faults.Bench.parse(mutated)
    # the net is a primary input: every consumer reads the constant instead
    mutated = faults.faulty_bench(text, faults.Fault("a", 0))
    assert "y = AND(__fault_vss__, __fault_vss__)" in mutated.splitlines()
    assert "z = OR(__fault_vss__, y)" in mutated.splitlines()
    faults.Bench.parse(mutated)


# -- reading the equivalence checker --------------------------------------

STUB = """#!/bin/sh
cat <<'OUT'
Networks are not equivalent
Test pattern:
\t{witness}
OUT
exit {code}
"""


def _stub(tmp_path, witness="0101", code=1):
    path = tmp_path / "stub-quaigh"
    path.write_text(STUB.format(witness=witness, code=code))
    path.chmod(0o755)
    return path


def test_the_printed_pattern_is_read_last_input_first(tmp_path):
    prover = fault_coverage.Equivalence(_stub(tmp_path, "0110"), "good.bench",
                                        AND_NOT, tmp_path / "work")
    verdict = prover.prove(faults.Fault("a", 0))
    assert verdict["equivalent"] is False
    # quaigh prints the last input first; the report needs netlist order
    assert verdict["witness"] == "0110"[::-1]


def test_an_equivalent_verdict_needs_no_pattern(tmp_path):
    prover = fault_coverage.Equivalence(_stub(tmp_path, code=0), "good.bench",
                                        AND_NOT, tmp_path / "work")
    assert prover.prove(faults.Fault("a", 0)) == {"equivalent": True,
                                                  "witness": None}


def test_a_checker_that_fails_for_another_reason_is_an_error(tmp_path):
    prover = fault_coverage.Equivalence(_stub(tmp_path, code=2), "good.bench",
                                        AND_NOT, tmp_path / "work")
    with pytest.raises(faults.BenchError, match="failed on"):
        prover.prove(faults.Fault("a", 0))


def test_a_fault_the_checker_calls_detectable_is_counted_as_missed(tmp_path):
    # printed "1100" reverses to a=0,b=0, which detects nothing: the tool's
    # pattern is unusable, but the fault is still an ATPG miss, because the
    # random search supplies a pattern that does detect it
    prover = fault_coverage.Equivalence(_stub(tmp_path, "1100"), "good.bench",
                                        AND_NOT, tmp_path / "work")
    summary = fault_coverage.coverage(
        faults.Bench.parse(AND_NOT), ["11", "10"], ["10", "01"], prover=prover,
        random_tries=64, witnesses=5)
    assert summary["classes"]["redundant"] == 0
    assert summary["classes"]["missed"] == 2
    # ... and the random search supplies a real test for both of them
    assert summary["classes"]["witness_verified"] == 2
    assert summary["classes"]["witness_unverified"] == 0
    sources = {entry.get("source") for entry in summary["classes"]["proofs"]}
    assert sources == {"random search"}


def test_a_verdict_without_a_working_pattern_is_unproven_not_a_coverage_hole(
        tmp_path):
    # The checker is not sound in the direction that matters least: it has been
    # observed to answer "not equivalent" for a fault that no input can detect,
    # and to print a pattern that distinguishes nothing. Counting that against
    # the design would invent a coverage hole, and calling it redundant would
    # launder a claim into a proof. It is neither: it is unproven, and it leaves
    # the denominator while staying visible in the report.
    #
    # y is always 0 here, so most of these faults cannot be detected by any
    # pattern; the lying checker calls all of them detectable.
    text = "INPUT(a)\nOUTPUT(y)\nna = NOT(a)\nz = AND(a, na)\ny = BUF(z)\n"
    constant = faults.Bench.parse(text)
    prover = fault_coverage.Equivalence(_stub(tmp_path, "1100"), "good.bench",
                                        text, tmp_path / "work")
    out = tmp_path / "exclusions.json"
    summary = fault_coverage.coverage(
        constant, ["0", "1"], ["0", "0"], prover=prover, random_tries=64,
        witnesses=5, exclusions_out=str(out), bench_digest="0" * 64)
    classes = summary["classes"]
    assert classes["unproven"] == classes["undetected_classes"] > 0
    assert classes["missed"] == 0 and classes["redundant"] == 0
    assert classes["witness_unverified"] == classes["unproven"]
    # an unproven class is counted as if it were detectable in the lower bound,
    # and removed only from the upper one
    assert classes["testable_classes"] == classes["classes"]
    assert classes["coverage_lower"] == classes["testable_coverage"]
    assert classes["coverage_upper"] == pytest.approx(
        100.0 * classes["detected_classes"] /
        (classes["classes"] - classes["unproven"]))
    assert classes["coverage_upper"] == 100.0
    assert classes["coverage_lower"] < classes["coverage_upper"]
    assert all(entry["witness"] is None for entry in classes["proofs"])
    assert all("unproven" in entry["note"] for entry in classes["proofs"])
    # and nothing enters the exclusion list on the strength of it
    assert json.loads(out.read_text())["faults"] == []


def test_an_equivalent_verdict_goes_into_the_exclusion_list(tmp_path):
    prover = fault_coverage.Equivalence(_stub(tmp_path, code=0), "good.bench",
                                        AND_NOT, tmp_path / "work")
    out = tmp_path / "exclusions.json"
    summary = fault_coverage.coverage(
        faults.Bench.parse(AND_NOT), ["11", "10"], ["10", "01"], prover=prover,
        exclusions_out=str(out), bench_digest="0" * 64)
    assert summary["classes"]["redundant"] == 2
    assert summary["classes"]["missed"] == 0
    written = json.loads(out.read_text())
    assert written["fault_model"] == "stuck-at"
    assert written["bench_sha256"] == "0" * 64
    assert written["faults"] == ["a stuck-at 1", "y/A0 stuck-at 1"]


def test_random_search_finds_tests_for_detectable_faults_only():
    bench = faults.Bench.parse(SHARED)
    pattern = fault_coverage.random_search(bench, faults.Fault("a", 0), 64)
    assert pattern is not None and set(pattern) <= {"0", "1"}
    # a net that is stuck at its own constant can never be detected, however
    # hard the search tries: z = a AND NOT(a) is always 0, so z sa0 is redundant
    constant = faults.Bench.parse(
        "INPUT(a)\nOUTPUT(y)\nna = NOT(a)\nz = AND(a, na)\ny = BUF(z)\n")
    assert fault_coverage.random_search(constant, faults.Fault("z", 0), 256) is None
    # ... while the other polarity changes every pattern
    assert fault_coverage.random_search(constant, faults.Fault("z", 1), 4) is not None


def test_dominance_collapse_drops_a_class_only_where_it_is_implied():
    bench = faults.Bench.parse(AND_NOT)
    listed = faults.enumerate_faults(bench)
    summary = fault_coverage.coverage(bench, ["11", "10"], ["10", "01"])
    masks = [1] * len(listed)
    classes, _ = faults.equivalence_classes(bench, listed, masks)
    dropped, violations = faults.dominance_collapse(bench, listed, masks, classes)
    assert violations == []
    # with everything detected, the AND's output sa1 is implied by its pins
    assert len(dropped) == 1

    # masks that break both implications are reported, and nothing is dropped
    broken = [0] * len(listed)
    for index, fault in enumerate(listed):
        if fault.net == "y" and fault.pin is not None and fault.value == 1:
            broken[index] = 0b1
    dropped, violations = faults.dominance_collapse(bench, listed, broken, classes)
    assert len(violations) == 2 and "not dominated" in violations[0]
    assert dropped == set()
    assert summary["classes"]["dominance_dropped"] == 1


# `quaigh optimize` is the one netlist writer this module reads that is not
# `nl2bench`. It is worth reading, because the optimized netlist is what ATPG
# then runs on, so the fault simulation can be pointed at exactly the same
# circuit. But it writes a different dialect, and each difference below is a way
# the simulation could quietly stop describing the same circuit:

OPTIMIZED = """\
# .bench (ISCAS) file
# Generated by quaigh
INPUT(a)
INPUT(b)
OUTPUT(y)
OUTPUT(gnd)
y = MUX(b, x, a)
x = NOT(a)
"""


def test_a_mux_is_read_in_the_order_quaigh_writes_it():
    """`MUX(select, then, else)`, and the select is *not* the last argument."""

    bench = faults.Bench.parse(OPTIMIZED, strict=False)
    # y = b ? NOT(a) : a, worked out by hand for all four assignments; reading
    # the arguments as (then, else, select) instead gives 0 for (1, 0), so the
    # table below cannot pass with the wrong order.
    expected = {(0, 0): 0, (0, 1): 1, (1, 0): 1, (1, 1): 0}
    for assignment, value in expected.items():
        good = bench.evaluate({"a": assignment[0], "b": assignment[1]}, 1)
        assert good["y"] == value, assignment


def test_an_unsorted_bench_is_sorted_only_when_asked():
    """`quaigh optimize` writes hash order, so the reader has to sort it."""

    with pytest.raises(faults.BenchError, match="topologically"):
        faults.Bench.parse(OPTIMIZED)

    bench = faults.Bench.parse(OPTIMIZED, strict=False)
    # the point is the order, not a particular order: every gate has to come
    # after the nets it reads, so the cone of a fault can be walked by index
    seen = set(bench.inputs)
    for gate in bench.gates:
        assert all(arg in seen for arg in gate.args), gate
        seen.add(gate.name)
    # a cycle is still not a netlist, whichever way it is read
    with pytest.raises(faults.BenchError, match="not a DAG"):
        faults.Bench.parse("INPUT(a)\nOUTPUT(y)\ny = AND(n)\nn = AND(y)\n",
                           strict=False)


def test_a_constant_output_without_a_gate_is_filled_in_and_recorded():
    """`OUTPUT(gnd)` with no `gnd = VSS()` is a constant, not a broken file."""

    bench = faults.Bench.parse(OPTIMIZED, strict=False)
    assert bench.filled_constants == ("gnd",)
    assert bench.evaluate({"a": 0, "b": 0}, 1)["gnd"] == 0
    # the fill is not a licence to ignore any undriven output
    with pytest.raises(faults.BenchError, match="not driven"):
        faults.Bench.parse("INPUT(a)\nOUTPUT(y)\nOUTPUT(q)\ny = NOT(a)\n",
                           strict=False)


def test_the_unoptimized_writer_is_still_read_strictly():
    """The new tolerance must not weaken the check on `nl2bench` output."""

    bench = faults.Bench.parse(AND_NOT)
    assert bench.filled_constants == ()
    with pytest.raises(faults.BenchError, match="topologically"):
        faults.Bench.parse("INPUT(a)\nOUTPUT(y)\ny = NOT(n)\nn = NOT(a)\n")


# -- the miter, and the second opinion it gives ---------------------------

MITERS = """#!/bin/sh
cat <<'OUT'
SAT solving finished - model found:

  Signal Name             Dec       Hex           Bin
  --------------- ----------- --------- -------------
  \\i0                      1         1             1
  \\i1                      0         0             0

OUT
exit 0
"""

NO_MODEL = """#!/bin/sh
cat <<'OUT'
SAT solving finished - no model found.
OUT
exit 0
"""


def _fake_yosys(tmp_path, body):
    path = tmp_path / "fake-yosys"
    path.write_text(body)
    path.chmod(0o755)
    return path


def test_a_miter_compares_the_outputs_the_fault_reaches_and_shared_inputs():
    # x feeds `y` only; `z` is independent of the fault, so putting it in the
    # miter would only make the SAT problem bigger
    bench = faults.Bench.parse(
        "INPUT(a)\nINPUT(b)\nOUTPUT(y)\nOUTPUT(z)\n"
        "x = AND(a, b)\ny = NOT(x)\nz = XOR(a, b)\n")
    text = miter.miter_text(bench, faults.Fault("x", 1))
    diff = [line for line in text.splitlines() if "assign diff" in line][0]
    assert diff.count("^ 1") == 0           # one XOR'd output pair, not two
    assert diff.count(" ^ ") == 1
    # both copies of the netlist read the same input ports: a second set of
    # input names would be implicit wires, tied to nothing, on one side
    assert "input i0;" in text and "input i1;" in text
    for line in text.splitlines():
        if "assign" in line and "diff" not in line:
            assert "good_i0" not in line and "bad_i0" not in line


def test_the_miter_reads_the_model_yosys_prints(tmp_path):
    bench = faults.Bench.parse(
        "INPUT(a)\nINPUT(b)\nOUTPUT(y)\ny = AND(a, b)\n")
    backend = miter.YosysMiter(bench, binary=_fake_yosys(tmp_path, MITERS),
                               workdir=tmp_path / "miter")
    verdict = backend.prove(faults.Fault("y", 1))
    assert verdict["equivalent"] is False
    # the table's last column is the value; the name column carries a backslash
    assert verdict["witness"] == "10"
    assert backend.calls == 1


def test_a_miter_yosys_cannot_solve_stays_unknown(tmp_path):
    bench = faults.Bench.parse(
        "INPUT(a)\nOUTPUT(y)\ny = NOT(a)\n")
    unsat = miter.YosysMiter(bench, binary=_fake_yosys(tmp_path, NO_MODEL),
                             workdir=tmp_path / "a")
    assert unsat.prove(faults.Fault("y", 0))["equivalent"] is True
    broken = miter.YosysMiter(bench, binary=_fake_yosys(tmp_path, "#!/bin/sh\nexit 0\n"),
                              workdir=tmp_path / "b")
    verdict = broken.prove(faults.Fault("y", 0))
    assert verdict["equivalent"] is None and "neither" in verdict["note"]


class _Second:
    """A stand-in backend with only the interface the caller uses."""

    NAME = "stub"

    def __init__(self, verdict):
        self.verdict = verdict
        self.calls = 0

    def prove(self, fault, bench=None):
        self.calls += 1
        return dict(self.verdict)


def test_the_second_backend_can_prove_what_the_first_only_claimed(tmp_path):
    # the first backend calls everything detectable and prints a useless pattern;
    # the second proves equivalence, so the classes are redundant after all
    first = fault_coverage.Equivalence(_stub(tmp_path, "1100"), "good.bench",
                                       AND_NOT, tmp_path / "work")
    second = _Second({"equivalent": True, "witness": None, "backend": "stub"})
    out = tmp_path / "exclusions.json"
    summary = fault_coverage.coverage(
        faults.Bench.parse(AND_NOT), ["11", "10"], ["10", "01"], prover=first,
        second=second, random_tries=4, exclusions_out=str(out),
        bench_digest="0" * 64)
    classes = summary["classes"]
    assert classes["redundant"] == 2 and classes["unproven"] == 0
    assert classes["missed"] == 0
    assert classes["coverage_lower"] == classes["coverage_upper"] == 100.0
    assert json.loads(out.read_text())["faults"] != []


def test_a_second_witness_has_to_simulate_before_it_counts(tmp_path):
    # y is always 0 here, so a pattern that "witnesses" a difference cannot
    # exist; the backend's pattern must not be believed on its word
    text = "INPUT(a)\nOUTPUT(y)\nna = NOT(a)\nz = AND(a, na)\ny = BUF(z)\n"
    constant = faults.Bench.parse(text)
    first = fault_coverage.Equivalence(_stub(tmp_path, "1100"), "good.bench",
                                       text, tmp_path / "work")
    second = _Second({"equivalent": False, "witness": "11", "backend": "stub"})
    summary = fault_coverage.coverage(
        constant, ["0", "1"], ["0", "0"], prover=first, second=second,
        random_tries=16)
    classes = summary["classes"]
    assert classes["missed"] == 0 and classes["witness_verified"] == 0
    assert classes["unproven"] == classes["undetected_classes"]
    assert all("does not detect" in entry["note"] for entry in classes["proofs"])


def test_a_second_witness_that_simulates_turns_the_class_into_a_miss(tmp_path):
    first = fault_coverage.Equivalence(_stub(tmp_path, "1100"), "good.bench",
                                       AND_NOT, tmp_path / "work")
    # AND_NOT is y = AND(a, b), n = NOT(y): pattern 01 detects a stuck-at 1 on a
    second = _Second({"equivalent": False, "witness": "01", "backend": "stub"})
    summary = fault_coverage.coverage(
        faults.Bench.parse(AND_NOT), ["11", "10"], ["10", "01"], prover=first,
        second=second, random_tries=4)
    classes = summary["classes"]
    assert classes["missed"] == 2 and classes["witness_verified"] == 2
    assert classes["coverage_lower"] < 100.0


# -- the dominance denominator is computed over class ids ----------------

def test_dominance_does_not_subtract_a_redundant_class_twice():
    # y = AND(a, b): the output's stuck-at 1 is dominated by either input's, so
    # it leaves the target list. Make that *same* class redundant as well, and
    # the denominator must not lose it twice.
    bench = faults.Bench.parse(AND_NOT)
    listed = faults.enumerate_faults(bench)
    classes = [[index] for index in range(len(listed))]
    masks = [1] * len(listed)
    masks[0] = 0                        # one undetected class, class id 0
    # the redundant class (id 0) is also the one dominance collapses away
    statuses = [faults.DETECTED] * len(listed)
    statuses[0] = faults.REDUNDANT
    report = faults.class_report(
        bench, listed, masks, classes, 2, statuses=statuses, dominance=[0])
    assert report["redundant"] == 1
    # all 14 classes survive collapsing except id 0, and the redundant one is
    # exactly the dropped one: nothing redundant is left to subtract
    assert report["dominance_classes"] == len(listed) - 1
    assert report["dominance_coverage_lower"] == 100.0
    # subtracting the global count would have claimed a smaller denominator
    assert report["dominance_coverage_upper"] == 100.0


def test_the_two_coverage_bounds_bracket_the_truth():
    bench = faults.Bench.parse(AND_NOT)
    listed = faults.enumerate_faults(bench)
    classes = [[index] for index in range(len(listed))]
    masks = [1] * len(listed)
    masks[0] = masks[1] = 0
    statuses = [faults.DETECTED] * len(listed)
    statuses[0] = faults.REDUNDANT
    statuses[1] = faults.UNPROVEN
    report = faults.class_report(bench, listed, masks, classes, 2,
                                 statuses=statuses)
    detected = report["detected_classes"]
    assert report["coverage_lower"] == pytest.approx(
        100.0 * detected / (len(listed) - 1))
    assert report["coverage_upper"] == pytest.approx(
        100.0 * detected / (len(listed) - 2))
    assert report["coverage_lower"] < report["coverage_upper"]
    # the signoff figure is the pessimistic one
    assert report["testable_coverage"] == report["coverage_lower"]


def test_the_injected_netlist_detects_exactly_what_the_simulator_says():
    """The simulator and the fault-injected netlist have to agree, fault by fault.

    They are two independent implementations of the same idea, and the coverage
    number comes from the simulator while the redundancy proof comes from the
    injected netlist. Any disagreement is a number about a different circuit, so
    this walks every fault of a circuit that is awkward on purpose: `a` is both a
    primary input and a primary output, which an earlier version of
    :func:`faults.faulty_bench` silently failed to observe.
    """

    text = ("INPUT(a)\nINPUT(b)\nOUTPUT(y)\nOUTPUT(a)\n"
            "y = AND(a, b)\n")
    bench = faults.Bench.parse(text)
    patterns = ["00", "01", "10", "11"]
    assignment = dict(zip(bench.inputs,
                          fault_coverage.columns(patterns, len(bench.inputs),
                                                 "pattern"), strict=True))
    good = bench.evaluate(assignment, len(patterns))

    for fault in faults.enumerate_faults(bench):
        injected = faults.Bench.parse(faults.faulty_bench(text, fault),
                                      strict=False)
        assert len(injected.outputs) == len(bench.outputs)
        bad = injected.evaluate(assignment, len(patterns))
        # compare by position: a fault on a net that is observed directly
        # renames that observation point in the injected netlist
        mask = 0
        for pattern in range(len(patterns)):
            if any(((good[name] >> pattern) & 1) !=
                   ((bad[injected.outputs[position]] >> pattern) & 1)
                   for position, name in enumerate(bench.outputs)):
                mask |= 1 << pattern
        assert mask == faults.simulate_fault(bench, good, fault, len(patterns)), \
            fault
