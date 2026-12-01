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
    spec.loader.exec_module(module)
    return module


faults = _load("faults")
# `fault_coverage` does `import faults`, which would otherwise load a second
# copy of the module -- and then `except BenchError` would not catch the error
# the other copy raises
sys.modules.setdefault("faults", faults)
fault_coverage = _load("fault_coverage")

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
