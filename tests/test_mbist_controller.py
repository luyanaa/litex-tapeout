"""The RTL March C- controller must agree with the reference sequence.

``sim/sram/march.py`` is the executable description of the sequence and
``litex_tapeout/ip/mbist.py`` is the RTL that a chip would carry.  Two copies of
a test algorithm drift, so the RTL tables are checked against the reference one
here instead of being trusted to stay in step.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "sim" / "sram"))

from march import PHASES, DOWN, march_c_minus  # noqa: E402

from litex_tapeout.ip.mbist import (  # noqa: E402
    PHASE_COUNT,
    PHASE_DESCENDING,
    PHASE_READ,
    PHASE_WRITE,
    MarchCController,
    phase_table,
    run_cycles,
)

FULL = (1 << 32) - 1


def test_rtl_tables_match_the_reference_sequence():
    assert PHASE_COUNT == len(PHASES)
    for index, (_name, direction, read, write) in enumerate(PHASES):
        assert PHASE_READ[index] == (None if read is None else FULL * read)
        assert PHASE_WRITE[index] == (None if write is None else FULL * write)
        assert PHASE_DESCENDING[index] == (direction == DOWN)


def test_the_rtl_covers_every_reference_phase():
    phases_in_sequence = list(dict.fromkeys(op.phase for op in march_c_minus(8)))
    assert len(phases_in_sequence) == PHASE_COUNT


def test_run_budget_is_eleven_cycles_per_word():
    # one write-only walk, four read/write walks and one read-only walk, where
    # a reading phase pays two cycles for the comparison
    assert run_cycles(1024) == 11 * 1024 + 2
    assert run_cycles(2) == 24
    assert run_cycles(1024) > 10 * 1024, "must budget more than the operation count"


def test_parameter_validation():
    with pytest.raises(ValueError, match="words must be"):
        MarchCController(words=1)
    with pytest.raises(ValueError, match="words must be"):
        MarchCController(words=1 << 11)


def test_phase_table_is_the_single_source():
    table = phase_table()
    assert [entry[0] for entry in table] == list(range(PHASE_COUNT))
    assert tuple(entry[1] for entry in table) == PHASE_READ
    assert tuple(entry[2] for entry in table) == PHASE_WRITE
    assert tuple(bool(entry[3]) for entry in table) == PHASE_DESCENDING
