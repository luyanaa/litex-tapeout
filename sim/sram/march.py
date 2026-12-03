"""March test algorithms for the IHP SRAM BIST port.

The macro's ``_bm_bist`` personality exposes an independent test access port
(``A_BIST_CLK/EN/MEN/WEN/REN/ADDR/DIN/BM`` read back through ``A_DOUT``), but
that port is only a *mechanism*: the test sequence, the comparison and the
error accounting have to come from a controller.  This module is the sequence
and the checker, kept free of cocotb/migen so that it can be unit-tested on its
own and reused by an RTL MBIST engine later.

March C- is the default::

    { <=>(w0); =>(r0,w1); =>(r1,w0); <=(r0,w1); <=(r1,w0); <=>(r0) }

with six phases and 10N word operations (five read/write phases of 2N plus two
all-directional phases of N).  For the two 1024x32 macros of the reference SoC
that is 10,240 operations per macro and 20,480 in total.

Everything here is data: an operation list plus a comparison over read/write
callables, so the same sequence drives the cocotb harness, a future RTL
controller and a fast Python model.
"""

from dataclasses import dataclass

__all__ = [
    "MarchOp",
    "MarchFailure",
    "PHASES",
    "march_c_minus",
    "march_c_plus",
    "operation_count",
    "count_operations",
    "run_march",
]

UP = "\u21d1"        # ascending addresses
DOWN = "\u21d3"      # descending addresses
EITHER = "\u21d5"    # any direction


@dataclass(frozen=True)
class MarchOp:
    """One word-level memory operation of a March sequence."""

    phase: str
    direction: str
    addr: int
    read: int | None
    write: int | None

    def __str__(self):  # pragma: no cover - debugging aid
        parts = []
        if self.read is not None:
            parts.append(f"r{self.read:x}")
        if self.write is not None:
            parts.append(f"w{self.write:x}")
        return f"{self.phase}@{self.addr}({','.join(parts)})"


@dataclass(frozen=True)
class MarchFailure:
    """A read that did not return the value the March background demands."""

    phase: str
    addr: int
    expected: int
    actual: int

    def __str__(self):  # pragma: no cover - debugging aid
        return (f"{self.phase} address {self.addr}: expected "
                f"0x{self.expected:08x}, read 0x{self.actual:08x}")


#: (phase, direction, read value, write value) in execution order.  ``None``
#: means "no read" or "no write" for that phase.
PHASES = (
    ("M0", EITHER, None, 0),
    ("M1", UP, 0, 1),
    ("M2", UP, 1, 0),
    ("M3", DOWN, 0, 1),
    ("M4", DOWN, 1, 0),
    # March C- leaves this element "either direction"; it is pinned downwards to
    # match `litex_tapeout/ip/mbist.py` *and* deps/autoMBIST's march_c table, so
    # all three are the same concrete sequence and can be compared element by
    # element instead of "equivalent up to a coin flip"
    ("M5", DOWN, 0, None),
)


#: Weight of each phase in *memory operations* (a ``r0,w1`` phase is two
#: operations per address even though it is one sequence entry).
PHASE_WEIGHT = {"M0": 1, "M1": 2, "M2": 2, "M3": 2, "M4": 2, "M5": 1}


def _full(bits, value):
    return (1 << bits) - 1 if value == 1 else 0


def _order(words, direction):
    if direction == DOWN:
        return range(words - 1, -1, -1)
    return range(words)


def _sequence(words, bits, phases):
    for phase, direction, read, write in phases:
        r = None if read is None else _full(bits, read)
        w = None if write is None else _full(bits, write)
        for addr in _order(words, direction):
            yield MarchOp(phase, direction, addr, r, w)


def march_c_minus(words, bits=32):
    """March C- (10N): the default MBIST algorithm."""

    if words <= 0:
        raise ValueError("words must be positive")
    return list(_sequence(words, bits, PHASES))


def march_c_plus(words, bits=32):
    """March C+ (11N): March C- with the extra ``w0`` phase at the front."""

    if words <= 0:
        raise ValueError("words must be positive")
    phases = (("M0", EITHER, None, 0),) + PHASES
    return list(_sequence(words, bits, phases))


def operation_count(words, ops_per_word=10):
    """Number of word-level memory operations a March C- run costs (10N)."""

    return words * ops_per_word


def count_operations(ops):
    """Count operations in an explicit sequence using the phase weights."""

    return sum(PHASE_WEIGHT[op.phase] for op in ops)


def run_march(ops, read, write, limit=None):
    """Execute ``ops`` against ``read(addr)`` / ``write(addr, value)``.

    Returns the read mismatches; an empty list means the memory passed.  Kept
    strictly sequential in address order so that a real controller (where the
    comparison happens one cycle after the read) can use the same list.
    """

    failures = []
    for op in ops:
        if op.read is not None:
            got = read(op.addr)
            if got != op.read:
                failures.append(MarchFailure(op.phase, op.addr, op.read, got))
                if limit is not None and len(failures) >= limit:
                    return failures
        if op.write is not None:
            write(op.addr, op.write)
    return failures
