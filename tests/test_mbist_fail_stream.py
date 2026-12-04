"""`MbistCSR`: the latched view of a run, against a stub memory.

`sim/sram/test_sram_mbist.py` proves the controller on the official IHP macro
model, with cocotb and Icarus. That is the right place for the macro's own
semantics -- the one-cycle read latency, the BIST clock mux, the array hand-back.

This test is the other half, and it can be quick because it does not need the
macro: a four-word stub memory with the same timing (a read returns its data one
cycle later) lets a run finish in 46 cycles, and what is under test is not the
array but what software reads out afterwards:

* `done` is latched, because the controller's own `done` is one cycle wide and a
  polling loop would never see it;
* `errors` counts one per failing comparison, so a single bad address shows up
  once per phase that reads it;
* `_fail` names the first row and phase;
* `_fail_bits` is the *latched* bit mask of that first failing word -- the same
  information the live BIRA strobe carries, kept long enough for software to read
  after the run instead of having to catch the cycle it happened.

The mask is the interesting one: the fault hook flips bit 0 of the expectation
only, so a working path yields exactly `1`. Inverting the whole word (the first
version of this hook did) makes the mask `FULL`, which is also what a stuck mask
produces.

All runs of one test share a single simulation, because "the next start clears
the previous result" is a property of the registers, not of the simulator's
initialisation.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from migen import Array, Case, If, Module, Signal  # noqa: E402
from migen.sim import run_simulation  # noqa: E402

from litex_tapeout.ip.ihp_sram import ADDR_WIDTH, WIDTH  # noqa: E402
from litex_tapeout.ip.mbist import MbistCSR, run_cycles  # noqa: E402

WORDS = 4


class StubSram(Module):
    """A word-wide memory with the macro's port shape and read latency.

    ``MEN & WEN`` writes at the clock edge; ``MEN & ~WEN`` loads ``dout`` at the
    edge, so the data is comparable in the following cycle -- which is the
    behaviour the controller's two-cycle read/compare was built around.
    """

    def __init__(self, words=WORDS, width=WIDTH):
        self.men = Signal()
        self.wen = Signal()
        self.adr = Signal(ADDR_WIDTH)
        self.din = Signal(width)
        self.dout = Signal(width)

        storage = [Signal(width) for _ in range(words)]
        read = Array(storage)
        # `Array` for both directions: a python list cannot be indexed with a
        # Signal, which is what the write port is
        self.sync += [
            If(self.men & self.wen,
               Case(self.adr, {index: read[index].eq(self.din)
                               for index in range(words)})),
            If(self.men & ~self.wen, self.dout.eq(read[self.adr])),
        ]


class Dut(Module):
    def __init__(self, with_fault_inject=True):
        self.submodules.csr = MbistCSR(words=WORDS,
                                       with_fault_inject=with_fault_inject)
        self.submodules.mem = StubSram()
        self.comb += [
            self.mem.men.eq(self.csr.bist.men),
            self.mem.wen.eq(self.csr.bist.wen),
            self.mem.adr.eq(self.csr.bist.adr),
            self.mem.din.eq(self.csr.bist.din),
            self.csr.dout.eq(self.mem.dout),
            # the stub has no functional port, so it can grant immediately
            self.csr.bist.grant.eq(1),
        ]


class _Done(Exception):
    def __init__(self, results):
        super().__init__("done")
        self.results = results


def simulate(*faults, with_fault_inject=True):
    """Run one March C- per entry of ``faults``; return the CSR readings after each.

    ``None`` means "no injected fault for this run", which is how the clearing of
    the previous result is observed without turning the hook off from the outside.
    """

    dut = Dut(with_fault_inject=with_fault_inject)

    def bench():
        results = []
        for fault in faults:
            if with_fault_inject:
                yield dut.csr.ctrl.fault_enable.eq(0 if fault is None else 1)
                if fault is not None:
                    yield dut.csr.ctrl.fault_addr.eq(fault)
            yield dut.csr._start.storage.eq(1)
            yield
            yield dut.csr._start.storage.eq(0)
            # one extra cycle after the documented budget, so a run that finishes
            # on its last cycle is not mistaken for one that hung
            for _ in range(run_cycles(WORDS) + 8):
                yield
            status = yield dut.csr._status.status
            errors = yield dut.csr._errors.status
            fail = yield dut.csr._fail.status
            fail_bits = yield dut.csr._fail_bits.status
            results.append({
                "done": status & 1,
                "failed": (status >> 1) & 1,
                "busy": (status >> 2) & 1,
                "errors": errors,
                "fail": fail,
                "fail_bits": fail_bits,
            })
        raise _Done(results)

    box = {}

    def wrapped():
        try:
            yield from bench()
        except _Done as finished:
            box["results"] = finished.results

    run_simulation(dut, wrapped())
    return box["results"]


def test_a_clean_run_reports_done_and_no_failure():
    (result,) = simulate(None)

    assert result["done"] == 1, "the run finished inside its documented budget"
    assert result["busy"] == 0
    assert result["failed"] == 0
    assert result["errors"] == 0
    assert result["fail"] == 0
    assert result["fail_bits"] == 0


def test_one_bad_bit_is_latched_as_that_bit():
    fault = 2
    (result,) = simulate(fault)

    assert result["done"] == 1
    assert result["failed"] == 1
    # five read phases walk over the address, and the hook is not phase dependent
    assert result["errors"] == 5, (
        f"{result['errors']} errors: expected one per read phase")
    # `_fail` is Cat(addr, phase): the first phase that reads is phase 1
    assert result["fail"] == (1 << ADDR_WIDTH) | fault, (
        "the first failure is at phase 1, at the injected address")
    assert result["fail_bits"] == 1, (
        "only bit 0 of the expectation was inverted, so only bit 0 is reported")


def test_the_mask_is_the_difference_not_the_word():
    # a phase can expect FULL as easily as zero; the mask is `dout ^ expected`, so
    # it reports the bit that differed rather than "the data that was read"
    for fault in (0, 1, 3):
        (result,) = simulate(fault)
        assert result["failed"] == 1
        assert result["fail_bits"] == 1, f"address {fault}"
        assert result["errors"] == 5


def test_a_second_run_clears_the_previous_result():
    first, second = simulate(2, None)

    assert first["failed"] == 1 and first["fail_bits"] == 1
    assert second["failed"] == 0
    assert second["errors"] == 0
    assert second["fail_bits"] == 0, "the mask has to be cleared by the next start"
    assert second["done"] == 1, "and the run still has to complete"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
