"""A March C- memory BIST controller for the IHP SRAM BIST access port.

``sim/sram/march.py`` describes the sequence as data and the cocotb tests drive
it from Python.  That verifies the *macro*, not a controller: a fabricated chip
needs something on silicon to generate the sequence, compare the read data and
record the failure.  This module is that controller, built from the same March
C- table so the RTL and the reference test cannot drift apart.

Sequence (10N word operations, 6 phases)::

    { =>(w0); =>(r0,w1); =>(r1,w0); <=(r0,w1); <=(r1,w0); <=(r0) }

Every phase but the first two walks upwards and the last three downwards, which
is the same concrete sequence ``deps/autoMBIST``'s generator emits for March C-;
March C- leaves the first and last elements "either direction", and a sequence
that is only *equivalent* to the reference is not something two implementations
can be compared on.

The cycle budget is fixed by the macro, not by taste: a read loads the internal
data register at the clock edge that samples ``MEN & REN``, so the data for
address ``a`` is only comparable in the *next* cycle.  The controller therefore

* issues a read and comes back one cycle later to compare it, and
* issues that address's write in the same cycle as the comparison, because the
  macro samples the write at the end of the cycle while the comparator still
  sees the previous ``A_DOUT``.

A read/write phase costs 2 cycles per word and a write-only phase 1, so a full
run over 1024 words takes 11N+2 = 11,266 cycles for 10N = 10,240 word
operations.

``A_BIST_EN`` is only asserted while the run is in progress, so a design that
never starts the controller keeps its functional port.

Failures are reported two ways, because the two questions are different:

* ``failed`` / ``errors`` / ``first_fail_{addr,phase}`` -- the aggregate a
  manufacturing test asks: did it pass, and where did it first go wrong;
* ``fail_valid`` / ``fail_addr`` / ``fail_bitmask`` -- a live per-cell strobe for
  as long as the failing comparison is on the bus.  This is the interface an
  on-chip BIRA/BISR analyzer wants (it is ``deps/autoMBIST``'s, kept identical on
  purpose): a 2D analyzer has to see *which bits* of which row failed, and a
  sticky aggregate cannot tell it.  The aggregate is derived from the same
  comparison, so the two cannot disagree.

``fault_enable`` / ``fault_addr`` invert **bit 0** of the expected data for one
address: that is how the comparator, the counters and the bit mask are shown to
fire, since the IHP behavioral model cannot be made to fail.  One bit, not the
whole word, because a full-word inversion makes ``fail_bitmask`` all ones and
hides whether the per-bit path works at all.  Tie both low in anything that is
fabricated.
"""

from migen import Cat, Case, Constant, FSM, If, Module, Mux, NextState, Signal
from migen.fhdl.decorators import ClockDomainsRenamer

from litex.soc.interconnect.csr import AutoCSR, CSRStatus, CSRStorage

from .ihp_sram import ADDR_WIDTH, WIDTH, BistPorts

__all__ = [
    "MarchCController",
    "MbistCSR",
    "PHASE_READ",
    "PHASE_WRITE",
    "PHASE_DESCENDING",
    "PHASE_COUNT",
    "phase_table",
    "run_cycles",
]

FULL = (1 << WIDTH) - 1

#: Expected read data per phase (``None``: the phase does not read).
PHASE_READ = (None, 0, FULL, 0, FULL, 0)
#: Data written per phase (``None``: the phase does not write).
PHASE_WRITE = (0, FULL, 0, FULL, 0, None)
#: Addresses walk downwards in these phases.
#:
#: March C- writes the last element as ``{<=>(r0)}`` -- either direction -- so
#: this is a free choice, and it is pinned to the one
#: ``deps/autoMBIST/rtl/march_c/march_c_algo.sv`` makes (``phase_dir_up = 0``
#: for phase 5) so the two tables are comparable element by element instead of
#: only "both test all addresses".  ``tests/test_mbist_reference_alignment.py``
#: parses that file and fails if they ever disagree.
PHASE_DESCENDING = (False, False, False, True, True, True)
PHASE_COUNT = len(PHASE_READ)


def phase_table():
    """``(phase, read, write, descending)`` -- the single source for the RTL."""

    return tuple(zip(range(PHASE_COUNT), PHASE_READ, PHASE_WRITE,
                     PHASE_DESCENDING))


def run_cycles(words):
    """Cycles a complete run takes.

    A write-only phase costs one cycle per word; a phase that reads costs two,
    because the data of a read is only comparable in the following cycle.  The
    final phase is read-only and still pays for the comparison, which is why
    this is 11N + 2 for March C- (1 + 4 x 2 + 2 cycles per word).
    """

    per_word = sum(1 if read is None else 2
                   for read in PHASE_READ)
    return words * per_word + 2


def _fsm_class(clock_domain):
    """``FSM``, moved to ``clock_domain`` unless that is the default one.

    A ``ClockDomainsRenamer`` around a *module* only rewrites that module's own
    fragment, and migen's ``FSM`` registers its state in a fragment of its own,
    so the class is what has to be renamed.  Verified by elaborating the
    controller into a netlist and looking for the state register; see
    ``tests/test_mbist_clock_domain.py``.
    """

    if clock_domain == "sys":
        return FSM
    return ClockDomainsRenamer({"sys": clock_domain})(FSM)


class MarchCController(Module):
    """March C- engine for one SRAM macro behind :class:`BistPorts`.

    ``clock_domain`` says which clock the engine runs on.  The IHP macro muxes
    *its own* clock (``CLK_MUX = A_BIST_CLK`` while ``A_BIST_EN``), so a March run
    may be clocked by a test clock that has nothing to do with the system clock;
    the comparator's one-cycle read latency is then counted in BIST cycles, which
    is what makes the cycle budget below independent of the system frequency.
    """

    def __init__(self, words=1024, fault_inject=True, clock_domain="sys"):
        if not 1 < words <= (1 << ADDR_WIDTH):
            raise ValueError(f"words must be in 2..{1 << ADDR_WIDTH}, got {words}")
        self.words = words
        self.clock_domain = clock_domain
        # everything below registers in this domain; `self.sync` is only the
        # spelling for the default one
        sync = getattr(self.sync, clock_domain)

        self.bist = BistPorts()
        self.dout = Signal(WIDTH, name="mbist_dout")  # A_DOUT, one cycle after a read
        self.start = Signal(name="mbist_start")
        self.busy = Signal(name="mbist_busy")
        self.done = Signal(name="mbist_done")
        self.failed = Signal(name="mbist_failed")
        self.errors = Signal(16, name="mbist_errors")
        self.first_fail_addr = Signal(ADDR_WIDTH, name="mbist_first_fail_addr")
        self.first_fail_phase = Signal(3, name="mbist_first_fail_phase")
        # the live 2D view of a failing comparison: which row, and which bits of
        # it, for a BIRA/BISR analyzer. Same names as deps/autoMBIST's controller
        # so an analyzer written for one plugs into the other.
        self.fail_valid = Signal(name="mbist_fail_valid")
        self.fail_addr = Signal(ADDR_WIDTH, name="mbist_fail_addr")
        self.fail_bitmask = Signal(WIDTH, name="mbist_fail_bitmask")
        if fault_inject:
            self.fault_enable = Signal(name="mbist_fault_enable")
            self.fault_addr = Signal(ADDR_WIDTH, name="mbist_fault_addr")

        phase = Signal(3)
        addr = Signal(ADDR_WIDTH)
        phase_next = Signal(3)
        descend_next = Signal()

        # per-phase constants (expected data, data to write, direction)
        expect = Signal(WIDTH)
        write_value = Signal(WIDTH)
        has_read = Signal()
        has_write = Signal()
        descend = Signal()
        self.comb += Case(phase, {
            index: [expect.eq(read if read is not None else 0),
                    has_read.eq(int(read is not None)),
                    write_value.eq(write if write is not None else 0),
                    has_write.eq(int(write is not None)),
                    descend.eq(int(down))]
            for index, read, write, down in phase_table()})

        last = Signal()
        self.comb += last.eq(Mux(descend, addr == 0, addr == words - 1))
        # the next phase is resolved while the current one is still valid, so
        # the first address of a descending phase is the highest one
        self.comb += phase_next.eq(
            Mux(last & (phase != PHASE_COUNT - 1), phase + 1, phase))
        has_next_read = Signal()
        self.comb += Case(phase_next, {
            index: [descend_next.eq(int(down)),
                    has_next_read.eq(int(read is not None))]
            for index, read, _write, down in phase_table()})

        expected = Signal(WIDTH)
        if fault_inject:
            # one bit, not the whole word: inverting every bit makes the per-bit
            # mask all ones, which cannot distinguish "the mask works" from "the
            # mask is stuck at FULL"
            self.comb += expected.eq(expect ^ Mux(
                self.fault_enable & (addr == self.fault_addr),
                Constant(1, WIDTH), Constant(0, WIDTH)))
        else:
            self.comb += expected.eq(expect)

        self.submodules.fsm = fsm = _fsm_class(clock_domain)(reset_state="IDLE")
        write_now = Signal()
        advance = Signal()
        finish = Signal()
        # one comparison, three consequences: the streaming strobe, the aggregate
        # counters and the bit mask all come from here, so they cannot disagree
        fail_now = Signal()
        self.comb += [
            write_now.eq(fsm.ongoing("WRITE")
                         | (fsm.ongoing("CHECK") & has_write)),
            advance.eq(fsm.ongoing("CHECK") | fsm.ongoing("WRITE")),
            finish.eq(fsm.ongoing("CHECK") & last & (phase == PHASE_COUNT - 1)),
            self.busy.eq(~fsm.ongoing("IDLE") & ~fsm.ongoing("DONE")),
            # BIST owns the array only while the run is in progress.
            self.bist.en.eq(~fsm.ongoing("IDLE") & ~fsm.ongoing("DONE")),
            self.bist.adr.eq(addr),
            self.bist.bm.eq(FULL),
            self.bist.men.eq(fsm.ongoing("READ") | write_now),
            self.bist.ren.eq(fsm.ongoing("READ")),
            self.bist.wen.eq(write_now),
            self.bist.din.eq(write_value),
            fail_now.eq(fsm.ongoing("CHECK") & has_read
                        & (self.dout != expected)),
            self.fail_valid.eq(fail_now),
            self.fail_addr.eq(addr),
            self.fail_bitmask.eq(self.dout ^ expected),
        ]

        # Registers live in one place: the FSM only sequences.  Everything here
        # is registered, so neither the address nor the phase can feed back
        # combinationally into the comparison that decides the next one.
        sync += [
            If(fsm.ongoing("IDLE") & self.start,
               phase.eq(0),
               addr.eq(0),
               self.errors.eq(0),
               self.failed.eq(0),
               self.first_fail_addr.eq(0),
               self.first_fail_phase.eq(0),
               ).Elif(advance,
                     If(last,
                        phase.eq(phase_next),
                        addr.eq(Mux(descend_next, words - 1, 0)),
                        ).Else(
                        addr.eq(Mux(descend, addr - 1, addr + 1)),
                        ),
                     ),
            If(fail_now,
               self.errors.eq(self.errors + 1),
               If(~self.failed,
                  self.failed.eq(1),
                  self.first_fail_addr.eq(addr),
                  self.first_fail_phase.eq(phase),
                  ),
               ),
            If(fsm.ongoing("IDLE") | (fsm.ongoing("DONE") & ~self.start),
               self.done.eq(0),
               ).Elif(finish,
                     self.done.eq(1),
                     ),
        ]

        fsm.act("IDLE",
                If(self.start,
                   If(has_read,
                      NextState("READ"),
                      ).Else(
                      NextState("WRITE"),
                      ),
                   ))
        fsm.act("READ",
                NextState("CHECK"),
                )
        fsm.act("CHECK",
                If(finish,
                   NextState("DONE"),
                   ).Elif(has_next_read,
                          NextState("READ"),
                          ).Else(
                          NextState("WRITE"),
                          ),
                )
        fsm.act("WRITE",
                If(finish,
                   NextState("DONE"),
                   ).Elif(has_next_read,
                          NextState("READ"),
                          ).Else(
                          NextState("WRITE"),
                          ),
                )
        fsm.act("DONE",
                If(~self.start,
                   NextState("IDLE"),
                   ),
                )


class MbistCSR(Module, AutoCSR):
    """CSR and pin access to a :class:`MarchCController`, plus the CPU hold.

    There are two ways to start a run because they answer different questions:

    * a CSR write (debug, post-boot diagnostics), and
    * an external start pin gated by test mode, because DFT-009 asks that MBIST
      does not depend on the CPU having booted -- and if the CPU is the one
      fetching from the array under test, it cannot be the one starting the run
      either.

    A run takes 11N+2 cycles and owns the array for all of it, so ``cpu_hold``
    stays asserted while the controller is busy or while the pad asks for test
    mode: a CPU issuing fetches into an array that BIST is walking would execute
    whatever the March pattern happened to leave there.

    ``done`` is latched here.  The controller's own done is one cycle wide by
    design (the FSM leaves DONE as soon as it can), and software polling a CSR
    would never see it.

    ``bist_clock_domain`` splits the two clocks a manufactured test mode has: the
    CSR bank stays on ``sys``, the March engine moves to the named domain, and
    the two talk over toggles instead of levels (a level held for 11N cycles is
    sampled a whole number of times only if the periods happen to line up).  The
    start path is one toggle per start event, edge-detected after two flops in the
    BIST domain, exactly like LiteX crosses a pulse between two unrelated clocks.
    The result path is the same in reverse: the aggregate counters are copied into
    ``sys`` once, when the run's completion toggle arrives, because a multi-bit
    bus cannot be synchronised bit by bit.  ``None`` (the default) keeps the whole
    thing in one domain and is what a design without a test clock gets.
    """

    def __init__(self, words=1024, with_fault_inject=False,
                 bist_clock_domain=None):
        self.bist_clock_domain = bist_clock_domain
        domain = "sys" if bist_clock_domain is None else bist_clock_domain
        # submodule, not a plain attribute: the controller's combinational
        # drives of the BIST port only reach the netlist when migen collects it
        self.submodules.ctrl = MarchCController(
            words=words, fault_inject=with_fault_inject, clock_domain=domain)
        self.bist = self.ctrl.bist
        self.dout = self.ctrl.dout
        # a BIRA analyzer sits beside the CSR bank, not inside it: the stream is
        # exposed unwrapped, while software gets the first failing word's mask
        self.fail_valid = self.ctrl.fail_valid
        self.fail_addr = self.ctrl.fail_addr
        self.fail_bitmask = self.ctrl.fail_bitmask
        self.external_start = Signal()
        self.cpu_hold = Signal()

        self._start = CSRStorage(1, description=(
            "Write 1 to run March C-. The write is taken as an edge, so a "
            "second run needs another 0->1 transition. Status stays readable "
            "after the run finishes."))
        self._status = CSRStatus(3, description=(
            "bit 0: done (latched until the next start, bit 1: failed, "
            "bit 2: busy"))
        self._errors = CSRStatus(16, description=(
            "Mismatching words in the last run; a fault in one address is "
            "reported once per phase that reads it"))
        self._fail = CSRStatus(ADDR_WIDTH + 3, description=(
            "First failing address and phase of the last run, 0 if none"))
        self._fail_bits = CSRStatus(WIDTH, description=(
            "Which bits of the first failing word differed. Latched on the first "
            "failure of the run and cleared by the next start, so software sees it "
            "after the run instead of having to catch the cycle it happened"))

        # named, because the clock each of these lives on is part of the
        # contract and a test reads it back out of the netlist
        prev_csr = Signal(name="mbist_start_csr_prev")
        prev_pin = Signal(name="mbist_start_pin_prev")
        done_sticky = Signal(name="mbist_done_sticky")
        fail_bits = Signal(WIDTH, name="mbist_fail_bits_latched")
        start_req = Signal(name="mbist_start_req")
        self.sync += [
            prev_csr.eq(self._start.storage),
            prev_pin.eq(self.external_start),
        ]
        # an edge, not a level: the controller needs a pulse so it can leave DONE
        # on its own, and a start pin held high must not start a second run
        self.comb += start_req.eq((self._start.storage & ~prev_csr)
                                  | (self.external_start & ~prev_pin))

        if bist_clock_domain is None:
            self.sync += [
                If(self.ctrl.busy,
                   done_sticky.eq(0),
                   ).Elif(self.ctrl.done,
                         done_sticky.eq(1),
                         ),
                # the first failure of a run, taken from the same strobe the
                # analyzer sees; `ctrl.failed` is one run behind by a cycle, which
                # is what makes this the *first* one
                If(self.ctrl.start,
                   fail_bits.eq(0),
                   ).Elif(self.ctrl.fail_valid & ~self.ctrl.failed,
                         fail_bits.eq(self.ctrl.fail_bitmask),
                         ),
            ]
            self.comb += [
                self.ctrl.start.eq(start_req),
                self.cpu_hold.eq(self.ctrl.busy | self.external_start
                                 | self._start.storage),
                self._status.status.eq(Cat(done_sticky, self.ctrl.failed,
                                           self.ctrl.busy)),
                self._errors.status.eq(self.ctrl.errors),
                self._fail.status.eq(Cat(self.ctrl.first_fail_addr,
                                         self.ctrl.first_fail_phase)),
                self._fail_bits.status.eq(fail_bits),
            ]
            return

        # ---- two clock domains ------------------------------------------------
        sync_bist = getattr(self.sync, bist_clock_domain)

        start_toggle = Signal(name="mbist_start_toggle")
        start_sync = Signal(name="mbist_start_sync")
        start_sync_prev = Signal(name="mbist_start_sync_prev")
        self.sync += If(start_req, start_toggle.eq(~start_toggle))
        sync_bist += [
            start_sync.eq(start_toggle),
            start_sync_prev.eq(start_sync),
        ]

        done_toggle = Signal(name="mbist_done_toggle")
        done_sync = Signal(name="mbist_done_sync")
        done_sync_prev = Signal(name="mbist_done_sync_prev")
        sync_bist += If(self.ctrl.done, done_toggle.eq(~done_toggle))
        self.sync += [
            done_sync.eq(done_toggle),
            done_sync_prev.eq(done_sync),
        ]
        run_done = Signal(name="mbist_run_done")
        self.comb += run_done.eq(done_sync ^ done_sync_prev)

        # The CSR side keeps its own run-in-progress flag instead of
        # synchronising the controller's `busy` level: it is set by the event that
        # starts the run and cleared by the event that ends it, so it is never
        # sampled halfway through a handshake.
        run_active = Signal(name="mbist_run_active")
        self.sync += If(start_req,
                        run_active.eq(1),
                        done_sticky.eq(0),
                        ).Elif(run_done,
                              run_active.eq(0),
                              done_sticky.eq(1),
                              )

        # The first failing mask is latched where the comparison happens -- it has
        # to be, the strobe lasts one cycle -- and everything the CSR bank reports
        # is copied over once, when the run is known to be over.
        failed_snapshot = Signal(name="mbist_failed_csr")
        errors_snapshot = Signal(16, name="mbist_errors_csr")
        fail_snapshot = Signal(ADDR_WIDTH + 3, name="mbist_fail_csr")
        fail_bits_snapshot = Signal(WIDTH, name="mbist_fail_bits_csr")
        sync_bist += [
            If(self.ctrl.start,
               fail_bits.eq(0),
               ).Elif(self.ctrl.fail_valid & ~self.ctrl.failed,
                     fail_bits.eq(self.ctrl.fail_bitmask),
                     ),
        ]
        self.sync += If(run_done,
                        failed_snapshot.eq(self.ctrl.failed),
                        errors_snapshot.eq(self.ctrl.errors),
                        fail_snapshot.eq(Cat(self.ctrl.first_fail_addr,
                                             self.ctrl.first_fail_phase)),
                        fail_bits_snapshot.eq(fail_bits),
                        )

        self.comb += [
            # recomputing the pulse in the BIST domain keeps its width that
            # domain's, whatever the system period is
            self.ctrl.start.eq(start_sync ^ start_sync_prev),
            self.cpu_hold.eq(run_active | self.external_start
                             | self._start.storage),
            self._status.status.eq(Cat(done_sticky, failed_snapshot, run_active)),
            self._errors.status.eq(errors_snapshot),
            self._fail.status.eq(fail_snapshot),
            self._fail_bits.status.eq(fail_bits_snapshot),
        ]
