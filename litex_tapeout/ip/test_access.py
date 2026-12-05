"""The policy half of a manufacturing test controller.

``ASICDftEndpoint`` reserves and synchronises the pins.  ``TestModeController``
is the part that decides what those pins are allowed to do:

* it turns a poor test request into a single owner (scan, MBIST, loader or
  analog), and refuses conflicting requests instead of letting two blocks drive
  the same SRAM,
* it holds the CPU during test mode while keeping the scan reset separate,
* it gates the scan clock and the loader, so a request outside test mode cannot
  start a memory transaction,
* it exposes the control wires a JTAG DR router (or a pin-level transport) can
  write.  This module does not implement a TAP: a LiteX TAP, a JTAG PHY or an
  external tester can drive the request record.

The distinction matters for the failure modes this project has already hit:
``test_mode`` is a session, ``mbist_start`` is a command, and ``scan_reset`` is
a chain reset, not a CPU reset.  Keeping them as separate fields makes it
impossible to accidentally derive one from another in the transport layer.

JTAG DR routing is separate from policy on purpose.  ``JtagDRRouter`` only knows
about capture/shift/update and TDI/TDO; it does not know what a test mode is.
That keeps the TAP protocol reusable for CPU debug, JTAGBone and future
instrumentation without copying the scan/MBIST ownership rules into each one.
"""

from migen import (Case, Cat, Constant, If, Instance, Module, Mux, Record,
                   Signal)

from litex.soc.interconnect import stream, wishbone
from litex.soc.interconnect.csr import AutoCSR, CSRStatus, CSRStorage

from litex_tapeout.ip.loader import WishboneStreamLoader


# Test modes.  A request carries exactly one of these, so a mode field cannot
# represent "scan and MBIST at the same time"; explicit component enables are
# checked against it and reported as a conflict if they disagree.
MODE_IDLE = 0
MODE_SCAN = 1
MODE_MBIST = 2
MODE_LOADER = 3
MODE_ANALOG = 4

MODE_COUNT = 5


class TestRequest(Record):
    """What a transport asks the controller to do.

    All fields are levels.  ``mbist_start`` is deliberately a level too: the
    MBIST CSR already turns a pin/CSR level into a one-shot command with its
    edge detector, and having two edge detectors in series would make the
    command width depend on which clock is slower.
    """

    __test__ = False

    def __init__(self):
        super().__init__([
            ("test_mode", 1),
            ("mode", 3),
            ("scan_enable", 1),
            ("scan_reset", 1),
            ("scan_clock_enable", 1),
            ("mbist_start", 1),
            ("mbist_abort", 1),
            ("loader_enable", 1),
            ("analog_enable", 1),
            ("analog_select", 4),
        ])


class TestStatus(Record):
    """What the controller and the attached blocks report back."""

    __test__ = False

    def __init__(self):
        super().__init__([
            ("test_mode", 1),
            ("mode", 3),
            ("conflict", 1),
            ("scan_clock_enabled", 1),
            ("loader_active", 1),
            ("mbist_busy", 1),
            ("mbist_done", 1),
            ("mbist_failed", 1),
            ("mbist_timeout", 1),
            ("analog_enabled", 1),
        ])


class IhpClockGate(Module):
    """IHP SG13CMOS5L clock-gate cell, used only when the flow maps it.

    The library has two relevant cells: ``sg13cmos5l_lgcp_1`` is marked
    ``dont_use`` and has no test enable; ``sg13cmos5l_slgcp_1`` is
    ``dont_touch`` and has a latch-based gate plus ``SCE``.  Tying ``SCE`` low
    keeps the gate controlled by ``GATE``; the tester still has to change
    ``GATE`` while ``CLK`` is low.  The cell removes the combinational-AND
    glitch, not the enable's setup requirement.
    """

    __test__ = False

    def __init__(self, clk, gate, gclk_):
        self.specials += Instance(
            "sg13cmos5l_slgcp_1",
            i_CLK=clk, i_GATE=gate, i_SCE=Constant(0),
            o_GCLK=gclk_,
        )


class ScanClockControl(Module):
    """Gate the tester's scan clock and keep reset separate from CPU hold.

    With ``use_icg=False`` the gate is a combinational AND: the tester owns
    the scan clock and must change ``scan_clock_enable`` while it is low; RTL
    does not claim glitch-free behavior.  With ``use_icg=True`` the gate is
    ``sg13cmos5l_slgcp_1`` and the library cell provides the latch; the
    enable setup protocol is still required.  The default is false because
    the flow must read the IHP Liberty and preserve the ``dont_touch`` cell
    before this can be closed.
    """

    def __init__(self, use_icg=False):
        self.scan_clk_in = Signal()
        self.test_mode = Signal()
        self.scan_enable = Signal()
        self.scan_reset = Signal()
        self.scan_clock_enable = Signal()
        self.scan_clk = Signal()
        self.scan_enable_out = Signal()
        self.scan_reset_out = Signal()

        gate = Signal()
        self.comb += gate.eq(self.scan_clock_enable & self.test_mode)
        if use_icg:
            self.submodules.icg = IhpClockGate(
                self.scan_clk_in, gate, self.scan_clk)
        else:
            self.comb += self.scan_clk.eq(self.scan_clk_in & gate)
        self.comb += [
            self.scan_enable_out.eq(self.scan_enable & self.test_mode),
            self.scan_reset_out.eq(self.scan_reset & self.test_mode),
        ]
        for signal in (self.scan_clk, self.scan_enable_out,
                       self.scan_reset_out):
            signal.attr.add("keep")


class MbistOwnership(Module):
    """Decode one test mode into exactly one owner.

    ``conflict`` is not just a status bit: when it is high the component
    enables are all forced low, so a buggy transport cannot start a March run
    and a loader transaction on the same cycle.  That is the safe failure
    direction for a controller that sits in front of a hard macro.
    """

    def __init__(self, request):
        self.request = request
        self.test_mode = Signal()
        self.scan_owner = Signal()
        self.mbist_owner = Signal()
        self.loader_owner = Signal()
        self.analog_owner = Signal()
        self.conflict = Signal()
        self.mbist_session = Signal()
        self.mbist_start = Signal()
        self.mbist_abort = Signal()
        self.loader_enable = Signal()
        self.analog_enable = Signal()
        self.analog_select = Signal(4)

        mode = request.mode
        self.comb += [
            self.test_mode.eq(request.test_mode),
            self.scan_owner.eq(request.test_mode & (mode == MODE_SCAN)),
            self.mbist_owner.eq(request.test_mode & (mode == MODE_MBIST)),
            self.loader_owner.eq(request.test_mode & (mode == MODE_LOADER)),
            self.analog_owner.eq(request.test_mode & (mode == MODE_ANALOG)),
            # A component enable outside its own mode is a programming error.
            # mode > MODE_ANALOG covers a transport that leaves a reserved code
            # on the wire.
            self.conflict.eq(request.test_mode & (
                (request.scan_enable & (mode != MODE_SCAN))
                | (request.scan_clock_enable & (mode != MODE_SCAN))
                | (request.mbist_start & (mode != MODE_MBIST))
                | (request.mbist_abort & (mode != MODE_MBIST))
                | (request.loader_enable & (mode != MODE_LOADER))
                | (request.analog_enable & (mode != MODE_ANALOG))
                | (request.mode > MODE_ANALOG)
            )),
            # A session is the whole test window, not just the MBIST run: the
            # CPU stays held while the scan or loader owns the design too.
            self.mbist_session.eq(request.test_mode),
            self.mbist_start.eq(self.mbist_owner & request.mbist_start
                                & ~self.conflict),
            self.mbist_abort.eq(self.mbist_owner & request.mbist_abort
                                & ~self.conflict),
            self.loader_enable.eq(self.loader_owner & request.loader_enable
                                  & ~self.conflict),
            self.analog_enable.eq(self.analog_owner & request.analog_enable
                                  & ~self.conflict),
            self.analog_select.eq(Mux(self.analog_enable,
                                      request.analog_select, 0)),
        ]


class LoaderAccess(Module):
    """A Wishbone loader whose byte stream is physically gated in test mode.

    ``flush`` is held high whenever the controller has not granted loader
    ownership.  That does more than stop new frames: it drops CYC/STB of an
    in-flight transaction, which is the same abort convention ``WishboneSRAM``
    already uses.  The loader cannot touch the bus while it is disabled, even
    if a stale byte or a truncated host frame arrives.  ``adr_base``/``adr_limit``
    are the inclusive word-address window; a frame outside it gets an error
    reply and never reaches the SoC bus.
    """

    def __init__(self, rst=None, adr_base=None, adr_limit=None):
        self.bus = wishbone.Interface(data_width=32, address_width=32,
                                      addressing="word")
        self.enable = Signal()
        self.flush_ext = Signal()
        self.flush = Signal()
        self.loader = WishboneStreamLoader(
            self.bus, rst=rst, flush=self.flush,
            adr_base=adr_base, adr_limit=adr_limit)
        self.submodules.loader = self.loader
        self.source = self.loader.source
        self.sink = self.loader.sink
        self.loader_active = self.loader.loader_active

        self.comb += self.flush.eq(~self.enable | self.flush_ext)
        self.flush.attr.add("keep")


class AnalogTestAccess(Module):
    """Digital control for an analog test bus; the switch is a library cell.

    RTL cannot model an analog transmission gate.  What this block can do is
    guarantee that the select lines are zero and the enable is low outside test
    mode, so a wrong transport state cannot short a reference or inject a
    probe into the functional analog island.
    """

    def __init__(self):
        self.test_mode = Signal()
        self.enable = Signal()
        self.select = Signal(4)
        self.analog_enable = Signal()
        self.analog_select = Signal(4)

        self.comb += [
            self.analog_enable.eq(self.test_mode & self.enable),
            self.analog_select.eq(Mux(self.analog_enable, self.select, 0)),
        ]
        for signal in (self.analog_enable, self.analog_select):
            signal.attr.add("keep")


class TestModeController(Module):
    """Top-level test policy: ownership, CPU hold, scan and loader gating.

    The controller is deliberately clocked in ``sys``.  A JTAG TAP runs on
    TCK, so a transport that crosses from TCK to ``sys`` must present
    ``request`` in the system domain (a handshake or a stable register update);
    doing a raw multi-bit 2FF here would make the mode field change
    incoherently.  The single-bit JTAG DR router below is clocked by the TAP
    and can feed a transport-side CDC.
    """

    __test__ = False

    def __init__(self, request=None, with_loader=True, rst=None,
                 loader_base=None, loader_limit=None, scan_clock_icg=False):
        self.request = request if request is not None else TestRequest()
        self.status = TestStatus()
        self.test_mode = Signal()
        self.scan_clk_in = Signal()
        self.scan_clk = Signal()
        self.scan_reset = Signal()
        self.scan_enable = Signal()
        self.scan_clock_enable = Signal()
        self.cpu_hold = Signal()
        self.mbist_session = Signal()
        self.mbist_start = Signal()
        self.mbist_abort = Signal()
        self.mbist_busy = Signal()
        self.mbist_done = Signal()
        self.mbist_failed = Signal()
        self.mbist_timeout = Signal()
        self.conflict = Signal()
        self.analog_enable = Signal()
        self.analog_select = Signal(4)

        self.submodules.ownership = MbistOwnership(self.request)
        self.submodules.scan = ScanClockControl(use_icg=scan_clock_icg)
        self.submodules.analog = AnalogTestAccess()

        ownership = self.ownership
        scan = self.scan
        analog = self.analog

        self.comb += [
            self.test_mode.eq(self.request.test_mode),
            # The controller passes the owner-qualified mode to the scan
            # block: it is a test-mode session for scan only when scan owns
            # the design.  MBIST/loader modes cannot run the scan clock even
            # if a transport leaves scan_clock_enable high.
            scan.test_mode.eq(self.test_mode & ownership.scan_owner),
            scan.scan_enable.eq(self.request.scan_enable),
            scan.scan_reset.eq(self.request.scan_reset),
            scan.scan_clock_enable.eq(self.request.scan_clock_enable),
            scan.scan_clk_in.eq(self.scan_clk_in),
            self.scan_clk.eq(scan.scan_clk),
            self.scan_enable.eq(scan.scan_enable_out),
            self.scan_reset.eq(scan.scan_reset_out),
            # The policy-level gate state, not the gated clock waveform: the
            # latter is zero whenever the tester stops the clock, which would
            # make a status read indistinguishable from a disabled owner.
            self.scan_clock_enable.eq(scan.scan_clock_enable
                                      & scan.test_mode),
            # The CPU is held for the whole test session.  scan_reset is not
            # part of this expression; it may reach a scanned flop's async
            # reset and must be usable without stopping the CPU hold policy.
            self.cpu_hold.eq(self.test_mode),
            self.mbist_session.eq(ownership.mbist_session),
            self.mbist_start.eq(ownership.mbist_start),
            self.mbist_abort.eq(ownership.mbist_abort),
            self.conflict.eq(ownership.conflict),
            analog.test_mode.eq(self.request.test_mode),
            analog.enable.eq(ownership.analog_enable),
            analog.select.eq(self.request.analog_select),
            self.analog_enable.eq(analog.analog_enable),
            self.analog_select.eq(analog.analog_select),
        ]

        # The scan clock output must only be active when the scan owner is
        # selected.  `scan_clock_enable` above is the observable gate state.
        self.scan_clock_enable.attr.add("keep")

        self.loader = None
        if with_loader:
            self.loader = LoaderAccess(
                rst=rst, adr_base=loader_base, adr_limit=loader_limit)
            self.submodules.loader = self.loader
            self.loader_source = self.loader.source
            self.loader_sink = self.loader.sink
            self.loader_bus = self.loader.bus
            self.comb += [
                self.loader.enable.eq(ownership.loader_enable),
                self.loader.flush_ext.eq(0),
            ]

        self.comb += [
            self.status.test_mode.eq(self.test_mode),
            self.status.mode.eq(self.request.mode),
            self.status.conflict.eq(self.conflict),
            self.status.scan_clock_enabled.eq(self.scan_clock_enable),
            self.status.loader_active.eq(
                self.loader.loader_active if self.loader is not None
                else Constant(0)),
            self.status.mbist_busy.eq(self.mbist_busy),
            self.status.mbist_done.eq(self.mbist_done),
            self.status.mbist_failed.eq(self.mbist_failed),
            self.status.mbist_timeout.eq(self.mbist_timeout),
            self.status.analog_enabled.eq(self.analog_enable),
        ]


class TestStatusCSR(Module, AutoCSR):
    """A CSR view of :class:`TestStatus`, with sticky outcome bits.

    The live bits are useful while a test is running; ``done``/``failed``/
    ``timeout`` are one-cycle strobes in the controller, so a CSR read a few
    cycles later would miss them.  Those three are latched here and cleared by
    writing the ``clear`` CSR; the live bits remain live.
    """

    __test__ = False

    def __init__(self, status):
        self.status = status
        self._status = CSRStatus(16, description=(
            "bit 0: test_mode, bit 1: ownership conflict, bit 2: scan clock "
            "gate enabled, bit 3: loader active, bit 4: MBIST busy, bit 5: "
            "MBIST done (live), bit 6: MBIST failed (live), bit 7: MBIST "
            "timeout (live), bit 8: analog enabled, bits 9-11: mode, bit 12: "
            "done sticky, bit 13: failed sticky, bit 14: timeout sticky"))
        self._clear = CSRStorage(1, description=(
            "Write 1 to clear the sticky done/failed/timeout bits."))

        done_sticky = Signal(name="test_status_done_sticky")
        failed_sticky = Signal(name="test_status_failed_sticky")
        timeout_sticky = Signal(name="test_status_timeout_sticky")
        self.sync += [
            If(self._clear.re,
               done_sticky.eq(0),
               failed_sticky.eq(0),
               timeout_sticky.eq(0),
               ),
            If(status.mbist_done, done_sticky.eq(1)),
            If(status.mbist_failed, failed_sticky.eq(1)),
            If(status.mbist_timeout, timeout_sticky.eq(1)),
        ]
        self.comb += self._status.status.eq(Cat(
            status.test_mode,
            status.conflict,
            status.scan_clock_enabled,
            status.loader_active,
            status.mbist_busy,
            status.mbist_done,
            status.mbist_failed,
            status.mbist_timeout,
            status.analog_enabled,
            status.mode[0],
            status.mode[1],
            status.mode[2],
            done_sticky,
            failed_sticky,
            timeout_sticky,
            Constant(0),
        ))


class JtagDataRegister(Module):
    """One TAP data register: capture, shift and update are explicit.

    The TAP state machine owns those three strokes; this module only implements
    the register protocol.  ``capture_value`` is sampled on ``capture``,
    ``tdi`` enters at the most-significant end on ``shift`` so the captured
    LSB leaves TDO first; ``update_value`` is latched on
    ``update``.  TDO is the current LSB, which is the value the TAP presents on
    the falling edge after the shift.
    """

    def __init__(self, width, capture_value=None, reset=0):
        self.width = width
        self.capture = Signal()
        self.shift = Signal()
        self.update = Signal()
        self.tdi = Signal()
        self.tdo = Signal()
        self.capture_value = (Signal(width) if capture_value is None
                              else capture_value)
        self.update_value = Signal(width)
        self.shift_value = Signal(width)

        shift_reg = Signal(width, reset=reset)
        self.comb += [
            self.tdo.eq(shift_reg[0]),
            self.shift_value.eq(shift_reg),
        ]
        shift_next = (self.tdi if width == 1
                      else Cat(shift_reg[1:], self.tdi))
        self.sync += [
            If(self.capture,
               shift_reg.eq(self.capture_value),
               ).Elif(self.shift,
                     # TDI enters at the most-significant end so the LSB
                     # captured first leaves TDO first (IEEE 1149.1 scan
                     # order).  Putting TDI at bit 0 would make TDO repeat
                     # only the newly shifted bit.
                     shift_reg.eq(shift_next),
                     ).Elif(self.update,
                           self.update_value.eq(shift_reg),
                           ),
        ]


class JtagInstructionRegister(Module):
    """The IR shift register and its update latch.

    It is separate from the DR router because IR and DR are different TAP
    scans: sharing one shift register would make the instruction visible as
    data for one TCK between Update-IR and the next Capture-DR.
    """

    def __init__(self, width=4, reset_value=1):
        self.width = width
        self.shift = Signal()
        self.update = Signal()
        self.tdi = Signal()
        self.reset = Signal()
        self.tdo = Signal()
        self.instruction = Signal(width)
        shift_reg = Signal(width, reset=reset_value)

        self.comb += self.tdo.eq(shift_reg[0])
        self.sync += [
            If(self.reset,
               shift_reg.eq(reset_value),
               self.instruction.eq(reset_value),
               ).Elif(self.shift,
                     # TDI enters at the most-significant end so the LSB
                     # captured first leaves TDO first (IEEE 1149.1 scan
                     # order).  Putting TDI at bit 0 would make TDO repeat
                     # only the newly shifted bit.
                     shift_reg.eq(Cat(shift_reg[1:], self.tdi)),
                     ).Elif(self.update,
                           self.instruction.eq(shift_reg),
                           ),
        ]


class JtagDRRouter(Module):
    """Route TDI/TDO and the three TAP strokes to one data register.

    ``registers`` maps an instruction code to a :class:`JtagDataRegister`.
    Unselected registers still receive TDI, but their capture/shift/update
    strokes stay low, so their contents are stable.  An unknown instruction
    falls back to the one-bit bypass register and presents TDI on TDO, which is
    the JTAG-required safe path.
    """

    def __init__(self, instruction, registers, bypass_code=None):
        self.instruction = instruction
        self.capture = Signal()
        self.shift = Signal()
        self.update = Signal()
        self.tdi = Signal()
        self.tdo = Signal()
        self.selected = Signal()

        if bypass_code is None:
            bypass = JtagDataRegister(1)
            self.submodules.bypass = bypass
        else:
            bypass = registers[bypass_code]
        self.bypass = bypass

        selects = {}
        for code in registers:
            selects[code] = Signal(name=f"dr_sel_{code}")
        self.selects = selects

        for code, register in registers.items():
            self.submodules += register
            self.comb += [
                register.tdi.eq(self.tdi),
                register.capture.eq(self.capture & selects[code]),
                register.shift.eq(self.shift & selects[code]),
                register.update.eq(self.update & selects[code]),
            ]

        # Default is bypass.  A Case with no matching code leaves the default
        # assignments in place.
        self.comb += [
            self.tdo.eq(self.tdi),
            self.selected.eq(0),
        ]
        self.comb += Case(self.instruction, {
            code: [selects[code].eq(1),
                   self.tdo.eq(register.tdo),
                   self.selected.eq(1)]
            for code, register in registers.items()
        })
