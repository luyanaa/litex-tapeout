"""A March C- memory BIST controller for the IHP SRAM BIST access port.

``sim/sram/march.py`` describes the sequence as data and the cocotb tests drive
it from Python.  That verifies the *macro*, not a controller: a fabricated chip
needs something on silicon to generate the sequence, compare the read data and
record the failure.  This module is that controller, built from the same March
C- table so the RTL and the reference test cannot drift apart.

Sequence (10N word operations, 6 phases)::

    { <=>(w0); =>(r0,w1); =>(r1,w0); <=(r0,w1); <=(r1,w0); <=>(r0) }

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
never starts the controller keeps its functional port.  ``fault_enable`` /
``fault_addr`` invert the expected data for one address: that is how the
comparator and the error counters are shown to fire, since the IHP behavioral
model cannot be made to fail.  Tie them low in anything that is fabricated.
"""

from migen import Cat, Case, Constant, FSM, If, Module, Mux, NextState, Signal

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
PHASE_DESCENDING = (False, False, False, True, True, False)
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


class MarchCController(Module):
    """March C- engine for one SRAM macro behind :class:`BistPorts`."""

    def __init__(self, words=1024, fault_inject=True):
        if not 1 < words <= (1 << ADDR_WIDTH):
            raise ValueError(f"words must be in 2..{1 << ADDR_WIDTH}, got {words}")
        self.words = words
        self.bist = BistPorts()
        self.dout = Signal(WIDTH, name="mbist_dout")  # A_DOUT, one cycle after a read
        self.start = Signal(name="mbist_start")
        self.busy = Signal(name="mbist_busy")
        self.done = Signal(name="mbist_done")
        self.failed = Signal(name="mbist_failed")
        self.errors = Signal(16, name="mbist_errors")
        self.first_fail_addr = Signal(ADDR_WIDTH, name="mbist_fail_addr")
        self.first_fail_phase = Signal(3, name="mbist_fail_phase")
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
            self.comb += expected.eq(expect ^ Mux(
                self.fault_enable & (addr == self.fault_addr),
                Constant(FULL, WIDTH), Constant(0, WIDTH)))
        else:
            self.comb += expected.eq(expect)

        self.submodules.fsm = fsm = FSM(reset_state="IDLE")
        write_now = Signal()
        advance = Signal()
        finish = Signal()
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
        ]

        # Registers live in one place: the FSM only sequences.  Everything here
        # is registered, so neither the address nor the phase can feed back
        # combinationally into the comparison that decides the next one.
        self.sync += [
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
            If(fsm.ongoing("CHECK") & (self.dout != expected),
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
    """

    def __init__(self, words=1024, with_fault_inject=False):
        # submodule, not a plain attribute: the controller's combinational
        # drives of the BIST port only reach the netlist when migen collects it
        self.submodules.ctrl = MarchCController(
            words=words, fault_inject=with_fault_inject)
        self.bist = self.ctrl.bist
        self.dout = self.ctrl.dout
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

        prev_csr = Signal()
        prev_pin = Signal()
        done_sticky = Signal()
        self.sync += [
            prev_csr.eq(self._start.storage),
            prev_pin.eq(self.external_start),
            If(self.ctrl.busy,
               done_sticky.eq(0),
               ).Elif(self.ctrl.done,
                     done_sticky.eq(1),
                     ),
        ]
        self.comb += [
            # edge-triggered from either source; the controller needs the
            # assertion to be a pulse so it can leave DONE on its own
            self.ctrl.start.eq((self._start.storage & ~prev_csr)
                               | (self.external_start & ~prev_pin)),
            self.cpu_hold.eq(self.ctrl.busy | self.external_start
                             | self._start.storage),
            self._status.status.eq(Cat(done_sticky, self.ctrl.failed,
                                       self.ctrl.busy)),
            self._errors.status.eq(self.ctrl.errors),
            self._fail.status.eq(Cat(self.ctrl.first_fail_addr,
                                     self.ctrl.first_fail_phase)),
        ]
