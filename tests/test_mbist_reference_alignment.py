"""The March C- controller against `deps/autoMBIST`, the reference generator.

Two implementations of the same algorithm exist in this tree, and the interesting
failure is not "one is broken" but "both pass their own tests while describing
different sequences". Section 6.1 of docs/dft_integration.md set the acceptance
condition for adopting the reference: its phase table has to be mapped onto ours
element by element, and both have to be 10N word operations over 6 phases.

So this test does not restate a table. It parses
`deps/autoMBIST/rtl/march_c/march_c_algo.sv` -- the generated table the reference
FSM walks -- and compares it with `litex_tapeout/ip/mbist.py`'s tables. If the
submodule is bumped and its algorithm changes, this fails instead of both files
quietly describing different tests.

The one thing this test does not read out of the reference is bit width: our
macro is 32 bits wide, so ``ALL_ONE`` is ``FULL`` here.
"""

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "sim" / "sram"))

from litex_tapeout.ip.mbist import (  # noqa: E402
    PHASE_COUNT,
    PHASE_DESCENDING,
    PHASE_READ,
    PHASE_WRITE,
    phase_table,
    run_cycles,
)

ALGO = ROOT / "deps" / "autoMBIST" / "rtl" / "march_c" / "march_c_algo.sv"
FULL = (1 << 32) - 1

_VALUES = {"ALL_ZERO": 0, "ALL_ONE": FULL}


def _ops(text):
    """The operations in one branch of the reference's case arm."""

    ops = []
    read = re.search(r"do_read\s*=\s*1'b1", text) is not None
    write = re.search(r"do_write\s*=\s*1'b1", text) is not None
    expected = re.search(r"expected_data\s*=\s*(ALL_ZERO|ALL_ONE)", text)
    written = re.search(r"write_data\s*=\s*(ALL_ZERO|ALL_ONE)", text)
    if read:
        assert expected, "a reading step without an expected value"
        ops.append(("read", _VALUES[expected.group(1)]))
    if write:
        assert written, "a writing step without a value"
        ops.append(("write", _VALUES[written.group(1)]))
    assert ops, "a case arm with neither a read nor a write"
    return ops


def reference_table():
    """``[(phase, descending, [(op, value), ...]), ...]`` from the reference RTL.

    The file is generated from a template, so it is regular: each phase is a
    ``3'dN: begin`` arm, and a phase that reads and then writes the same address
    has its two operations in the arm's ``if (op_step == 2'd0)`` / ``else``
    branches. Splitting on the arm markers rather than matching ``begin``/``end``
    keeps the nested branches out of it.
    """

    text = ALGO.read_text(encoding="utf8")
    arms = re.split(r"\n\s*3'd(\d+):\s*begin", text)
    preamble, rest = arms[0], arms[1:]
    assert "case (phase)" in preamble, "the reference table changed shape"

    table = []
    for index in range(0, len(rest), 2):
        phase = int(rest[index])
        # the last arm is followed by `default:`, which is not a phase of the
        # sequence (it is the don't-care case the template fills in)
        body = rest[index + 1].split("default:")[0]
        direction = re.search(r"phase_dir_up\s*=\s*1'b([01])", body)
        assert direction, f"phase {phase} has no direction"
        if "if (op_step == 2'd0)" in body:
            first, second = re.split(r"\bend\s*else\s*begin", body, maxsplit=1)
            ops = _ops(first) + _ops(second)
        else:
            ops = _ops(body)
        table.append((phase, direction.group(1) == "0", ops))
    return table


@pytest.mark.skipif(not ALGO.exists(), reason="deps/autoMBIST is not checked out")
def test_the_reference_and_this_controller_describe_the_same_sequence():
    reference = reference_table()

    assert len(reference) == PHASE_COUNT == 6
    for phase, descending, ops in reference:
        reads = [value for op, value in ops if op == "read"]
        writes = [value for op, value in ops if op == "write"]
        assert len(reads) <= 1 and len(writes) <= 1, ops

        assert PHASE_READ[phase] == (reads[0] if reads else None), (
            f"phase {phase}: reference reads {reads}, ours {PHASE_READ[phase]}")
        assert PHASE_WRITE[phase] == (writes[0] if writes else None), (
            f"phase {phase}: reference writes {writes}, ours {PHASE_WRITE[phase]}")
        assert PHASE_DESCENDING[phase] == descending, (
            f"phase {phase}: reference walks "
            f"{'down' if descending else 'up'}, ours "
            f"{'down' if PHASE_DESCENDING[phase] else 'up'}")


@pytest.mark.skipif(not ALGO.exists(), reason="deps/autoMBIST is not checked out")
def test_both_are_ten_word_operations_over_six_phases():
    reference = reference_table()
    assert sum(len(ops) for _, _, ops in reference) == 10

    ours = sum(1 for read in PHASE_READ if read is not None)
    ours += sum(1 for write in PHASE_WRITE if write is not None)
    assert ours == 10
    # and the cycle budget has to be derived from that 10N, not from the phase
    # count: four phases read and write the same address in two cycles
    assert run_cycles(1024) == 11 * 1024 + 2
    assert run_cycles(1024) > 10 * 1024


@pytest.mark.skipif(not ALGO.exists(), reason="deps/autoMBIST is not checked out")
def test_the_phase_table_is_what_the_parser_saw():
    # one place where the parsed shape and the RTL tables are compared wholesale,
    # so a parser that quietly stopped seeing a phase cannot pass the tests above
    parsed = []
    for _phase, descending, ops in reference_table():
        parsed.append((descending,
                       [value for op, value in ops if op == "read"],
                       [value for op, value in ops if op == "write"]))
    from_table = [(bool(descending),
                   [read] if read is not None else [],
                   [write] if write is not None else [])
                  for _phase, read, write, descending in phase_table()]
    assert parsed == from_table
