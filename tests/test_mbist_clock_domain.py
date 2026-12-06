"""`MbistCSR` with the March engine on a test clock of its own.

The IHP macro muxes its own clock (``CLK_MUX = A_BIST_CLK`` while ``A_BIST_EN``),
so a March run does not have to happen at the system frequency -- and on silicon
it must not, because the test clock comes from the tester.  ``MbistCSR``
therefore takes a ``bist_clock_domain``: the CSR bank stays on ``sys``, the
engine moves to that domain, and the two talk over toggles.

Why a toggle and not a level: a start request is asserted for one system cycle
and is 11N cycles long in effect; sampled directly by a slower clock it can be
seen zero times (period too long) or twice (if the FSM looked at it again after
leaving DONE).  A value that flips once per event is seen exactly once, whichever
clock is slower, and the receiving domain rebuilds a pulse of its own width from
the edge.

What is tested here, and where the rest is:

* this file -- the crossing, in migen simulation against a stub memory with the
  macro's timing, plus the netlist check that says which clock each register
  actually landed on;
* ``sim/sram/test_sram_mbist_csr.py`` -- the same path against the official IHP
  model, in cocotb, started through the CSR write path and read back through the
  status registers;
* ``sim/sram/test_sram_mbist.py`` -- the engine itself against the model, one
  clock, unchanged.
"""

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from migen import Array, Case, ClockDomain, If, Module, Signal  # noqa: E402
from migen.fhdl import verilog  # noqa: E402
from migen.fhdl.decorators import ClockDomainsRenamer  # noqa: E402
from migen.sim import run_simulation  # noqa: E402

from litex_tapeout.ip.ihp_sram import ADDR_WIDTH, WIDTH  # noqa: E402
from litex_tapeout.ip.mbist import (  # noqa: E402
    MarchCController,
    MbistCSR,
    run_cycles,
)

WORDS = 4
SYS_PERIOD = 10
BIST_PERIOD = 23  # deliberately not a multiple of the system period


class StubSram(Module):
    """A word-wide memory with the macro's port shape and read latency."""

    def __init__(self, words=WORDS, width=WIDTH):
        self.men = Signal()
        self.wen = Signal()
        self.adr = Signal(ADDR_WIDTH)
        self.din = Signal(width)
        self.dout = Signal(width)

        storage = [Signal(width) for _ in range(words)]
        read = Array(storage)
        self.sync += [
            If(self.men & self.wen,
               Case(self.adr, {index: read[index].eq(self.din)
                               for index in range(words)})),
            If(self.men & ~self.wen, self.dout.eq(read[self.adr])),
        ]


class Dut(Module):
    """`MbistCSR` in front of the stub, with ``bist`` as a real clock domain."""

    def __init__(self, bist_clock_domain="bist", words=WORDS):
        self.clock_domains.cd_sys = ClockDomain()
        self.clock_domains.cd_bist = ClockDomain()
        self.submodules.csr = MbistCSR(words=words, with_fault_inject=True,
                                       bist_clock_domain=bist_clock_domain)
        memory = StubSram(words)
        if bist_clock_domain is None:
            # no test clock: the array and the engine share the system clock, and
            # a memory left in another domain would fail every comparison for a
            # reason that has nothing to do with the crossing
            self.submodules.mem = memory
            self.comb += self.csr.bist.clk.eq(self.cd_sys.clk)
        else:
            self.submodules.mem = ClockDomainsRenamer(
                {"sys": bist_clock_domain})(memory)
            self.comb += self.csr.bist.clk.eq(self.cd_bist.clk)
        self.comb += [
            self.cd_bist.rst.eq(self.cd_sys.rst),
            self.mem.men.eq(self.csr.bist.men),
            self.mem.wen.eq(self.csr.bist.wen),
            self.mem.adr.eq(self.csr.bist.adr),
            self.mem.din.eq(self.csr.bist.din),
            self.csr.dout.eq(self.mem.dout),
            # the stub has no functional port, so it can grant immediately
            self.csr.bist.grant.eq(self.csr.bist.req),
        ]


def _netlist(dut):
    ios = {
        dut.cd_sys.clk, dut.cd_sys.rst, dut.cd_bist.clk, dut.cd_bist.rst,
        dut.csr.bist.clk, dut.csr.external_start, dut.csr.cpu_hold,
        dut.csr._start.storage, dut.csr._status.status, dut.csr._errors.status,
        dut.csr._fail.status, dut.csr._fail_bits.status,
        dut.csr.ctrl.fault_enable, dut.csr.ctrl.fault_addr,
    }
    return verilog.convert(dut, ios=ios, name="t").main_source


def _clocked_blocks(source):
    """``[(clock, {register names})]`` for every ``always @(posedge ...)``."""

    blocks = []
    for chunk in source.split("always @(posedge ")[1:]:
        clock, _, body = chunk.partition(")")
        names = set(re.findall(r"^\s+(\w+)\s*<=", body, re.M))
        blocks.append((clock.strip(), names))
    return blocks


def _clocks_of(source, name):
    return [clock for clock, names in _clocked_blocks(source) if name in names]


# --------------------------------------------------------------------------
# where the registers landed
# --------------------------------------------------------------------------

def test_one_domain_controller_has_no_second_clock():
    """Without a test clock, the engine, the mask and the handshake are all `sys`."""

    source = _netlist(Dut(bist_clock_domain=None))
    assert {clock for clock, _names in _clocked_blocks(source)} == {"sys_clk"}
    for register in ("mbist_errors", "mbist_done", "mbist_failed",
                     "mbist_fail_bits_latched", "mbist_done_sticky"):
        assert _clocks_of(source, register) == ["sys_clk"], register


def test_the_engine_moves_to_the_test_clock():
    source = _netlist(Dut(bist_clock_domain="bist"))

    # the counters and the comparator's state are the engine
    for register in ("mbist_errors", "mbist_done", "mbist_failed",
                     "mbist_fail_bits_latched"):
        assert _clocks_of(source, register) == ["bist_clk"], register


def test_the_csr_bank_stays_on_the_system_clock():
    source = _netlist(Dut(bist_clock_domain="bist"))

    # the handshake -- and nothing else -- is what the system domain keeps
    for register in ("mbist_run_active", "mbist_done_sticky",
                     "mbist_errors_csr", "mbist_fail_bits_csr"):
        assert _clocks_of(source, register) == ["sys_clk"], register


def test_the_state_machine_is_not_left_behind_in_the_system_domain():
    """A renamer around the instance would leave the FSM's state register in sys.

    migen's ``FSM`` registers its state from its own fragment, and
    ``rename_clock_domain`` rewrites one fragment, so the class has to be
    renamed.  This is the check that says the fix is in place: the system domain
    must not register the FSM at all, which is visible as "every system-clocked
    block only holds handshake registers".
    """

    source = _netlist(Dut(bist_clock_domain="bist"))
    handshake = {
        "mbist_run_active", "mbist_done_sticky", "mbist_start_csr_prev",
        "mbist_start_pin_prev", "mbist_start_level", "mbist_start_seen",
        "mbist_done_meta", "mbist_done_sync", "mbist_done_sync_prev",
        "mbist_start_ack_meta", "mbist_start_ack_sync",
        "mbist_start_ack_prev", "mbist_start_reject_meta",
        "mbist_start_reject_sync", "mbist_start_reject_prev",
        "mbist_start_rejected",
        "mbist_stale_run",
        "mbist_start_timeout", "mbist_timeout_count", "mbist_abort_sync",
        "mbist_timeout_release", "mbist_timeout_release_count",
        "mbist_abort_sync_prev", "mbist_abort_ack_meta",
        "mbist_abort_ack_sync", "mbist_abort_ack_prev",
        "mbist_failed_csr", "mbist_errors_csr",
        "mbist_fail_csr", "mbist_fail_bits_csr",
    }
    for clock, names in _clocked_blocks(source):
        if clock == "sys_clk":
            stray = names - handshake - {"mbist_start"}
            assert not stray, f"{sorted(stray)} registered on the system clock"


# --------------------------------------------------------------------------
# the crossing, in simulation
# --------------------------------------------------------------------------

class _Done(Exception):
    def __init__(self, results):
        super().__init__("done")
        self.results = results


def simulate(*faults, bist_clock_domain="bist", leave_start_set=False):
    """One March C- run per entry of ``faults``; the CSR readings after each."""

    dut = Dut(bist_clock_domain=bist_clock_domain)

    def bench():
        results = []
        for fault in faults:
            yield dut.csr.ctrl.fault_enable.eq(0 if fault is None else 1)
            if fault is not None:
                yield dut.csr.ctrl.fault_addr.eq(fault)
            yield dut.csr._start.storage.eq(1)
            yield
            if not leave_start_set:
                yield dut.csr._start.storage.eq(0)
            # the run is counted in BIST cycles; a system cycle covers at most
            # ceil(BIST/SYS) of them, and the handshake costs a few more
            budget = run_cycles(WORDS) * (BIST_PERIOD // SYS_PERIOD + 2) + 64
            busy_cycles = 0
            held_cycles = 0
            cycles = 0
            for _ in range(budget):
                yield
                cycles += 1
                status = yield dut.csr._status.status
                hold = yield dut.csr.cpu_hold
                busy_cycles += 1 if status & 4 else 0
                held_cycles += 1 if hold else 0
                if status & 1:
                    break
            else:
                raise AssertionError(
                    f"no completion within {budget} system cycles")
            status = yield dut.csr._status.status
            # The start bit is deliberately left set: the CSR write is a
            # command, not a hold.  If it were still in cpu_hold this would
            # deadlock the core (the core cannot clear a register while it is
            # held in reset).
            hold_after = 1
            for _ in range(9):
                yield
                hold_after = yield dut.csr.cpu_hold
            results.append({
                "done": status & 1,
                "failed": (status >> 1) & 1,
                "busy_now": (status >> 2) & 1,
                "storage": (yield dut.csr._start.storage),
                "hold_after_done": hold_after,
                "errors": (yield dut.csr._errors.status),
                "fail": (yield dut.csr._fail.status),
                "fail_bits": (yield dut.csr._fail_bits.status),
                "cycles": cycles,
                "busy_cycles": busy_cycles,
                "held_cycles": held_cycles,
            })
        raise _Done(results)

    box = {}

    def wrapped():
        try:
            yield from bench()
        except _Done as finished:
            box["results"] = finished.results

    # no generator for `bist`: the domain still ticks, and a generator that never
    # ends would keep the simulation running after the bench is done
    run_simulation(dut, {"sys": wrapped()},
                   clocks={"sys": SYS_PERIOD, "bist": BIST_PERIOD})
    return box["results"]


def test_the_cpu_is_released_even_when_the_start_bit_stays_set():
    """The CSR bit is a command, not the CPU-hold condition.

    This is the deadlock the hold expression used to have: a ``1`` written to
    ``_start.storage`` held the core in reset, but the core is the only thing
    that can clear the register.  The run ends, the hold must drop, and only
    then can software write the zero that arms the next run.
    """

    (result,) = simulate(None, leave_start_set=True)
    assert result["storage"] == 1, "the test did not leave the command bit set"
    assert result["hold_after_done"] == 0, "the core is still held by the start bit"


def test_a_start_while_busy_is_rejected_not_queued():
    """A second command during a run must not start a second run."""

    dut = Dut(bist_clock_domain="bist")
    seen = {}

    def bench():
        yield dut.csr._start.storage.eq(1)
        yield
        yield dut.csr._start.storage.eq(0)
        # let the first run reach the engine
        for _ in range(40):
            yield
        status = yield dut.csr._status.status
        assert status & 4, "the first run never became busy"
        yield dut.csr._start.storage.eq(1)
        yield
        yield dut.csr._start.storage.eq(0)
        yield
        status = yield dut.csr._status.status
        seen["rejected"] = bool(status & 8)
        seen["busy"] = bool(status & 4)
        # the first run is still the only one; wait for it to finish
        for _ in range(run_cycles(WORDS) * 3 + 64):
            yield
            status = yield dut.csr._status.status
            if status & 1:
                break
        seen["done"] = bool((yield dut.csr._status.status) & 1)
        raise _Done(seen)

    def wrapped():
        try:
            yield from bench()
        except _Done as finished:
            seen.update(finished.results)

    run_simulation(dut, {"sys": wrapped()},
                   clocks={"sys": SYS_PERIOD, "bist": BIST_PERIOD})
    assert seen["busy"] and seen["rejected"], seen
    assert seen["done"], seen


def test_the_run_is_paced_by_the_test_clock():
    """BIST is slower than the system clock, and the run has to notice.

    A run of ``run_cycles`` BIST cycles cannot fit in fewer than
    ``run_cycles * BIST_PERIOD / SYS_PERIOD`` system cycles.  If the engine were
    still clocked by ``sys`` the number would be ~2.3x smaller, which is the
    failure this catches.
    """

    (result,) = simulate(None)

    least = run_cycles(WORDS) * BIST_PERIOD / SYS_PERIOD
    assert result["cycles"] >= least, (
        f"finished in {result['cycles']} system cycles; a BIST-paced run needs "
        f"at least {least:.1f}")


def test_the_cpu_is_held_for_almost_the_whole_run():
    (result,) = simulate(None)

    # the hold is released a couple of handshake cycles after the run ends, so
    # it cannot be exactly the busy cycles; it does have to cover them
    assert result["busy_cycles"] > 0
    assert result["held_cycles"] >= result["busy_cycles"]


def test_one_bad_bit_crosses_the_domain_and_is_latched():
    fault = 2
    (result,) = simulate(fault)

    assert result["done"] == 1
    assert result["failed"] == 1
    assert result["errors"] == 5, "one per phase that reads the address"
    assert result["fail"] == (1 << ADDR_WIDTH) | fault
    assert result["fail_bits"] == 1, "only bit 0 of the expectation is inverted"


def test_a_second_run_rearms_the_handshake():
    """The toggle has to work again, not only once.

    A single run would also pass with a crossing that latches the first rising
    edge and then ignores the line forever, which is exactly the bug a toggle
    scheme is prone to.
    """

    first, second = simulate(2, None)

    assert first["failed"] == 1 and first["fail_bits"] == 1
    assert second["done"] == 1
    assert second["failed"] == 0
    assert second["errors"] == 0
    assert second["fail_bits"] == 0, "the next start clears the mask"


def test_a_stalled_test_clock_times_out_and_aborts():
    """A very slow BIST clock must not hold the CPU forever.

    The timeout is counted in the system domain.  When it fires it raises the
    abort request; the engine can only act on it on its next clock, and then
    parks in IDLE and drops A_BIST_EN before the CPU is released.  The result is
    ``timeout``, not ``done`` -- a run that did not finish must not be reported
    as a pass.
    """

    dut = Dut(bist_clock_domain="bist")
    seen = {}

    def bench():
        yield dut.csr._start.storage.eq(1)
        yield
        yield dut.csr._start.storage.eq(0)
        for _ in range(2000):
            yield
            status = yield dut.csr._status.status
            if status & 16:
                break
        seen["timeout"] = bool(status & 16)
        seen["done"] = bool(status & 1)
        # the abort has to cross to the slow BIST domain and back; give it a
        # few BIST periods before sampling the release
        for _ in range(400):
            yield
        seen["hold"] = yield dut.csr.cpu_hold
        raise _Done(seen)

    def wrapped():
        try:
            yield from bench()
        except _Done as finished:
            seen.update(finished.results)

    run_simulation(dut, {"sys": wrapped()},
                   clocks={"sys": SYS_PERIOD, "bist": 200})
    assert seen["timeout"], "the system-side watchdog never fired"
    assert not seen["done"], "a timed-out run must not report done"
    assert seen["hold"] == 0, "the abort did not release the CPU"


def test_a_stopped_test_clock_still_releases_the_cpu():
    """If the BIST clock never returns, the sys watchdog still lets the CPU go.

    The first recovery path waits for an abort acknowledge, which requires a
    BIST edge.  This test removes that edge entirely: after the timeout plus its
    grace window, sys drops ``bist.req``, the wrapper's grant follows, and every
    A_BIST_* output is gated off.  The run must report ``timeout`` and must not
    report ``done``.
    """

    dut = Dut(bist_clock_domain="bist")
    seen = {}

    def bench():
        yield dut.csr._start.storage.eq(1)
        yield
        yield dut.csr._start.storage.eq(0)
        for _ in range(run_cycles(WORDS) * 8 + 256 + 512):
            yield
            status = yield dut.csr._status.status
            if (status & 16) and not (yield dut.csr.cpu_hold):
                break
        seen["timeout"] = bool(status & 16)
        seen["done"] = bool(status & 1)
        seen["hold"] = yield dut.csr.cpu_hold
        seen["req"] = yield dut.csr.bist.req
        # A new start while the old BIST side has not acknowledged the abort
        # must be refused, not queued behind an unknown FSM state.
        yield dut.csr._start.storage.eq(0)
        yield
        yield dut.csr._start.storage.eq(1)
        yield
        yield dut.csr._start.storage.eq(0)
        yield
        status = yield dut.csr._status.status
        seen["retry_rejected"] = bool(status & 8)
        seen["retry_hold"] = yield dut.csr.cpu_hold
        seen["retry_req"] = yield dut.csr.bist.req
        raise _Done(seen)

    def wrapped():
        try:
            yield from bench()
        except _Done as finished:
            seen.update(finished.results)

    # Deliberately no "bist" entry: cd_bist.clk never gets an edge.
    run_simulation(dut, {"sys": wrapped()}, clocks={"sys": SYS_PERIOD})
    assert seen["timeout"], "the system-side watchdog never fired"
    assert not seen["done"], "a timed-out run must not report done"
    assert seen["hold"] == 0, "the CPU is still held by a clock that never ticked"
    assert seen["req"] == 0, "the BIST request was not withdrawn"
    assert seen["retry_rejected"], "a new start was accepted while the old run was stale"
    assert seen["retry_hold"] == 0 and seen["retry_req"] == 0


def test_test_session_holds_the_cpu_without_a_run():
    """TEST_SESSION is a separate input from START_COMMAND.

    A tester can hold test mode for a whole session without asserting a start
    pulse, and releasing the session releases the core even if no March run ever
    started.  This is the distinction the old ``external_start | storage``
    expression did not have.
    """

    dut = Dut(bist_clock_domain="bist")
    seen = {}

    def bench():
        yield dut.csr.test_session.eq(0)
        yield
        seen["before"] = yield dut.csr.cpu_hold
        yield dut.csr.test_session.eq(1)
        yield
        yield
        seen["during"] = yield dut.csr.cpu_hold
        yield dut.csr.test_session.eq(0)
        yield
        yield
        seen["after"] = yield dut.csr.cpu_hold
        raise _Done(seen)

    def wrapped():
        try:
            yield from bench()
        except _Done as finished:
            seen.update(finished.results)

    run_simulation(dut, {"sys": wrapped()},
                   clocks={"sys": SYS_PERIOD, "bist": BIST_PERIOD})
    assert seen == {"before": 0, "during": 1, "after": 0}, seen


def test_the_single_clock_path_still_works():
    """The default (no test clock) must not regress while the crossing is added."""

    (result,) = simulate(None, bist_clock_domain=None)
    assert result["done"] == 1
    assert result["errors"] == 0


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
