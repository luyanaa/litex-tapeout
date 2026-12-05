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

from migen import (Case, Cat, ClockDomain, ClockSignal, Constant, If,
                   Instance, Module, Mux, Record, ResetSignal, Signal)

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
            # A scan session is the ownership window.  scan_enable is the
            # chain shift enable and scan_clock_enable is the clock gate; both
            # may be low during capture while the session stays selected.
            ("scan_session", 1),
            ("scan_enable", 1),
            ("scan_reset", 1),
            ("scan_clock_enable", 1),
            ("capture_request", 1),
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
        self.capture_request = Signal()
        # There is no automatic capture-pulse generator.  The tester owns
        # the complete scan clock pulse and changes capture_request while
        # scan_clk_in is low; a SYS-domain oversampler cannot guarantee the
        # standard-cell minimum pulse width.
        self.capture_ack = Signal()
        self.capture_busy = Signal()
        self.scan_clk = Signal()
        self.scan_enable_out = Signal()
        self.scan_reset_out = Signal()

        # Capture is a separate request, but the clock pulse itself comes
        # from the ATE.  The gate is a plain AND; the tester must change
        # scan_clock_enable/capture_request while scan_clk_in is low.
        gate = Signal()
        self.comb += gate.eq(
            (self.scan_clock_enable | self.capture_request)
            & self.test_mode)
        self.comb += [
            self.capture_ack.eq(0),
            self.capture_busy.eq(0),
        ]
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
        self.owner_valid = Signal()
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
            # A conflict invalidates the whole request, not only the field
            # that caused it.  Grants are all derived from this one signal so
            # scan, MBIST, loader and analog cannot disagree about whether the
            # owner is valid.
            self.conflict.eq(request.test_mode & (
                # A scan session and its chain/clock/capture controls must all
                # live in MODE_SCAN.  The scan_session check is what keeps a
                # stale SCE or capture bit from enabling a chain in MBIST mode.
                (request.scan_session & (mode != MODE_SCAN))
                | ((request.scan_enable
                    | request.scan_clock_enable
                    | request.capture_request) & (mode != MODE_SCAN))
                # A scan control without a session is just as dangerous as a
                # scan control in the wrong mode.
                | ((request.scan_enable
                    | request.scan_clock_enable
                    | request.capture_request) & ~request.scan_session)
                | (request.mbist_start & (mode != MODE_MBIST))
                | (request.mbist_abort & (mode != MODE_MBIST))
                | (request.loader_enable & (mode != MODE_LOADER))
                | (request.analog_enable & (mode != MODE_ANALOG))
                | (request.mode > MODE_ANALOG)
            )),
            self.owner_valid.eq(request.test_mode & ~self.conflict),
            # The mode field is only an ownership request.  scan_session is
            # the actual scan ownership bit, so lowering SCE does not silently
            # hand the design to the loader.
            self.scan_owner.eq(self.owner_valid & request.scan_session),
            self.mbist_owner.eq(self.owner_valid & (mode == MODE_MBIST)),
            self.loader_owner.eq(self.owner_valid & (mode == MODE_LOADER)),
            self.analog_owner.eq(self.owner_valid & (mode == MODE_ANALOG)),
            # A session is the whole test window, not just the MBIST run: the
            # CPU stays held while the scan or loader owns the design too.
            self.mbist_session.eq(request.test_mode),
            self.mbist_start.eq(self.mbist_owner & request.mbist_start),
            self.mbist_abort.eq(self.mbist_owner & request.mbist_abort),
            self.loader_enable.eq(self.loader_owner & request.loader_enable),
            self.analog_enable.eq(self.analog_owner & request.analog_enable),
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
                 loader_base=None, loader_limit=None, scan_clock_icg=False,
                 transport_id=None, quiesce_ack=None, mbist_grant=None,
                 restore_ack=None):
        self.request = request if request is not None else TestRequest()
        self.status = TestStatus()
        self.test_mode = Signal()
        self.scan_clk_in = Signal()
        self.scan_clk = Signal()
        self.scan_reset = Signal()
        self.scan_enable = Signal()
        self.scan_clock_enable = Signal()
        self.capture_request = Signal()
        self.capture_ack = Signal()
        self.capture_busy = Signal()
        self.scan_session = Signal()
        self.session_active = Signal()
        self.cpu_hold = Signal()
        self.cpu_hold_request = Signal()
        self.mbist_session = Signal()
        self.mbist_start = Signal()
        self.mbist_abort = Signal()
        self.mbist_busy = Signal()
        self.mbist_done = Signal()
        self.mbist_failed = Signal()
        self.mbist_timeout = Signal()
        self.conflict = Signal()
        self.request_conflict = Signal()
        self.analog_enable = Signal()
        self.analog_select = Signal(4)
        self.owner_transport = Signal(2)
        self.transport_id = (
            transport_id if transport_id is not None
            else Signal(2, reset=1, name="test_local_transport"))
        # These three are consumed by DFT insertion, not by RTL: the scan cells'
        # shift enable, the scan reset tree and the shift clock are bound to
        # them after synthesis.  Without ``keep`` an unused net is removed by
        # ``opt_clean`` and the pattern in DFT_SCAN_ENABLE_PATTERN no longer
        # resolves, so the flow would silently fall back to the raw pad signal
        # and let the chain shift with no scan owner.
        for signal in (self.scan_clk, self.scan_reset, self.scan_enable):
            signal.attr.add("keep")
        # The registered owner FSM.  It never derives a grant from a live
        # transport field: the mode and transport are latched at acquire time
        # and released only after the active block has drained.
        fsm_idle = 0
        fsm_quiesce = 1
        fsm_acquire = 2
        fsm_active = 3
        fsm_drain = 4
        fsm_restore = 5
        self.fsm_state = Signal(3, reset=fsm_idle)
        # The controller's policy view is separate from the transport record:
        # owner_mode is the latched owner, and policy_request is the record the
        # ownership decoder actually sees.  This is where a direct-pad mode
        # change is stopped while a March engine is still running.
        self.policy_request = TestRequest()
        self.policy_mode = Signal(3)
        self.owner_mode = Signal(3, reset=MODE_IDLE)
        self.owner_active = Signal()
        self.mbist_run = Signal()
        self.mbist_start_pending = Signal()
        self.mbist_start_prev = Signal()
        self.mbist_start_pulse = Signal()
        self.mbist_acquire = Signal()
        self.loader_active = Signal()
        # Resource acknowledgements are explicit ports, not assumptions.
        # ``quiesce_ack`` says the functional bus has no accepted transaction,
        # ``mbist_grant`` says the SRAM wrapper has handed the array to BIST,
        # and ``restore_ack`` says the array and clock mux are back on the
        # functional side.  Defaults are tied high for unit tests and for
        # designs with no such resources; the SoC connects the real signals.
        self.quiesce_ack = (quiesce_ack if quiesce_ack is not None
                            else Signal(reset=1))
        self.mbist_grant = (mbist_grant if mbist_grant is not None
                            else Signal(reset=1))
        self.restore_ack = (restore_ack if restore_ack is not None
                            else Signal(reset=1))

        self.submodules.ownership = MbistOwnership(self.policy_request)
        self.submodules.scan = ScanClockControl(use_icg=scan_clock_icg)
        self.submodules.analog = AnalogTestAccess()

        ownership = self.ownership
        scan = self.scan
        analog = self.analog

        self.comb += [
            self.session_active.eq(self.fsm_state != fsm_idle),
            self.test_mode.eq(self.request.test_mode | self.session_active),
            self.owner_active.eq(self.fsm_state != fsm_idle),
            self.policy_mode.eq(Mux(self.fsm_state == fsm_idle,
                                    self.request.mode, self.owner_mode)),
            # Policy is live only in ACTIVE.  QUIESCE/ACQUIRE hold the CPU but
            # cannot start a scan clock, MBIST or loader transaction.
            self.policy_request.test_mode.eq(self.test_mode),
            self.policy_request.mode.eq(self.policy_mode),
            self.policy_request.scan_session.eq(
                self.request.scan_session & (self.fsm_state == fsm_active)),
            self.policy_request.scan_enable.eq(
                self.request.scan_enable & (self.fsm_state == fsm_active)),
            self.policy_request.scan_reset.eq(
                self.request.scan_reset & (self.fsm_state == fsm_active)),
            self.policy_request.scan_clock_enable.eq(
                self.request.scan_clock_enable
                & (self.fsm_state == fsm_active)),
            self.policy_request.capture_request.eq(
                self.request.capture_request & (self.fsm_state == fsm_active)),
            # The start pulse is launched by the FSM, not by a live transport
            # field.  A one-cycle JTAG command must survive QUIESCE/ACQUIRE.
            self.policy_request.mbist_start.eq(self.mbist_start_pulse),
            self.policy_request.mbist_abort.eq(
                self.request.mbist_abort
                & ((self.fsm_state == fsm_active)
                   | (self.fsm_state == fsm_drain))),
            self.policy_request.loader_enable.eq(
                self.request.loader_enable & (self.fsm_state == fsm_active)),
            self.policy_request.analog_enable.eq(
                self.request.analog_enable & (self.fsm_state == fsm_active)),
            self.policy_request.analog_select.eq(self.request.analog_select),
            # Hold the SRAM array from QUIESCE through ACTIVE.  This is the
            # ownership request that makes the wrapper stop accepting new
            # functional Wishbone transactions before the March engine can
            # start; waiting for grant in ACQUIRE then covers an in-flight
            # transaction that was accepted before test mode.
            self.mbist_acquire.eq(
                ((self.fsm_state == fsm_quiesce)
                 | (self.fsm_state == fsm_acquire)
                 | (self.fsm_state == fsm_active))
                & (self.owner_mode == MODE_MBIST) & ~self.conflict),
        ]

        self.sync += [
            If(self.fsm_state == fsm_idle,
               If(self.request.test_mode & (self.transport_id != 0),
                  self.owner_transport.eq(self.transport_id),
                  self.owner_mode.eq(self.request.mode),
                  self.fsm_state.eq(fsm_quiesce),
                  ),
               ).Elif(self.fsm_state == fsm_quiesce,
                     If(self.quiesce_ack,
                        self.fsm_state.eq(fsm_acquire),
                        ),
                     ).Elif(self.fsm_state == fsm_acquire,
                           If((self.owner_mode != MODE_MBIST)
                              | self.mbist_grant,
                              self.fsm_state.eq(fsm_active),
                              ),
                           ).Elif(self.fsm_state == fsm_active,
                                 If(~self.request.test_mode
                                    | self.request.mbist_abort
                                    | (self.request.mode != self.owner_mode)
                                    | ((self.owner_mode == MODE_SCAN)
                                       & ~self.request.scan_session),
                                    self.fsm_state.eq(fsm_drain),
                                    ),
                                 ).Elif(self.fsm_state == fsm_drain,
                                       If(~self.mbist_run & ~self.mbist_busy
                                          & ~self.loader_active
                                          & ~self.capture_busy
                                          & ~self.analog_enable,
                                          self.fsm_state.eq(fsm_restore),
                                          ),
                                       ).Elif(self.fsm_state == fsm_restore,
                                             If(self.restore_ack,
                                                self.fsm_state.eq(fsm_idle),
                                                self.owner_mode.eq(MODE_IDLE),
                                                self.owner_transport.eq(0),
                                                ),
                                             ),
            If(self.fsm_state == fsm_active,
               If(self.mbist_start_pulse, self.mbist_run.eq(1)),
               If(self.mbist_abort | self.mbist_done,
                  self.mbist_run.eq(0)),
               ).Elif(self.fsm_state == fsm_drain,
                     If(~self.mbist_busy, self.mbist_run.eq(0)),
                     ).Elif(self.fsm_state == fsm_restore,
                           self.mbist_run.eq(0),
                           ),
        ]

        self.sync += [
            self.mbist_start_prev.eq(self.request.mbist_start),
            self.mbist_start_pulse.eq(0),
            If(~self.request.test_mode | (self.request.mode != MODE_MBIST),
               self.mbist_start_pending.eq(0),
               ).Elif(self.request.mbist_start & ~self.mbist_start_prev,
                     self.mbist_start_pending.eq(1),
                     ),
            If((self.fsm_state == fsm_active)
               & self.mbist_start_pending & ~self.conflict
               & self.mbist_grant
               & ~self.mbist_busy & ~self.mbist_run,
               self.mbist_start_pulse.eq(1),
               self.mbist_start_pending.eq(0),
               ),
        ]

        self.comb += [
            # The transport's assertion is visible immediately; the latch only
            # extends the session after the transport drops test_mode while an
            # owner is still draining.

            scan.test_mode.eq(
                (self.fsm_state == fsm_active) & ownership.scan_owner),
            scan.scan_enable.eq(
                self.request.scan_enable & (self.fsm_state == fsm_active)),
            scan.scan_reset.eq(
                self.request.scan_reset & (self.fsm_state == fsm_active)),
            scan.scan_clock_enable.eq(
                self.request.scan_clock_enable
                & (self.fsm_state == fsm_active)),
            scan.capture_request.eq(
                self.request.capture_request & (self.fsm_state == fsm_active)),
            scan.scan_clk_in.eq(self.scan_clk_in),
            self.scan_clk.eq(scan.scan_clk),
            self.scan_enable.eq(scan.scan_enable_out),
            self.scan_reset.eq(scan.scan_reset_out),
            self.capture_request.eq(
                scan.capture_request & scan.test_mode),
            self.capture_ack.eq(scan.capture_ack),
            self.capture_busy.eq(scan.capture_busy),
            self.scan_session.eq(ownership.scan_owner),
            self.scan_clock_enable.eq(
                (scan.scan_clock_enable | scan.capture_request)
                & scan.test_mode),
            self.cpu_hold.eq(self.test_mode | self.cpu_hold_request),
            self.mbist_session.eq(ownership.mbist_session),
            self.mbist_start.eq(ownership.mbist_start),
            self.mbist_abort.eq(ownership.mbist_abort),
            self.request_conflict.eq(self.request.test_mode & (
                (self.request.scan_session
                 & (self.request.mode != MODE_SCAN))
                | ((self.request.scan_enable
                    | self.request.scan_clock_enable
                    | self.request.capture_request)
                   & (self.request.mode != MODE_SCAN))
                | ((self.request.scan_enable
                    | self.request.scan_clock_enable
                    | self.request.capture_request)
                   & ~self.request.scan_session)
                | ((self.request.mbist_start | self.request.mbist_abort)
                   & (self.request.mode != MODE_MBIST))
                | (self.request.loader_enable
                   & (self.request.mode != MODE_LOADER))
                | (self.request.analog_enable
                   & (self.request.mode != MODE_ANALOG))
                | (self.request.mode > MODE_ANALOG)
            )),
            self.conflict.eq(ownership.conflict | self.request_conflict),
            analog.test_mode.eq(self.fsm_state == fsm_active),
            analog.enable.eq(ownership.analog_enable),
            analog.select.eq(self.request.analog_select),
            self.analog_enable.eq(analog.analog_enable),
            self.analog_select.eq(analog.analog_select),
        ]

        self.loader = None
        if with_loader:
            self.loader = LoaderAccess(
                rst=rst, adr_base=loader_base, adr_limit=loader_limit)
            self.submodules.loader = self.loader
            self.loader_source = self.loader.source
            self.loader_sink = self.loader.sink
            self.loader_bus = self.loader.bus
            self.comb += [
                self.loader.enable.eq(
                    ((self.fsm_state == fsm_active)
                     & ownership.loader_enable)
                    | ((self.fsm_state == fsm_drain)
                       & (self.owner_mode == MODE_LOADER))),
                self.loader.flush_ext.eq(0),
            ]
            # Register the activity indication before it feeds owner_active;
            # loader_active itself depends on loader.enable, which depends on
            # policy_mode.  Combining that with owner_active would create a
            # combinational loop around the owner hold.
            self.sync += self.loader_active.eq(self.loader.loader_active)
        else:
            self.comb += self.loader_active.eq(0)

        self.comb += [
            self.status.test_mode.eq(self.test_mode),
            self.status.mode.eq(self.policy_mode),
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
        self.clear = Signal()
        self.word = Signal(16)
        self.comb += self.word.eq(self._status.status)

        done_sticky = Signal(name="test_status_done_sticky")
        failed_sticky = Signal(name="test_status_failed_sticky")
        timeout_sticky = Signal(name="test_status_timeout_sticky")
        self.sync += [
            If(self._clear.re | self.clear,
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


class TestControlCDC(Module):
    """Carry a 32-bit JTAG command into the system-domain request record.

    The command register lives in the TCK domain and is stable across the
    handshake.  A request toggle crosses into ``sys``; the system side captures
    the *stable* payload only after the toggle has been synchronised, then
    acknowledges it with a second toggle.  There is never a per-bit 2FF on the
    command bus, and a second command while the first is outstanding is
    rejected instead of overwriting the payload.

    The command bit map is the first project map (not an IEEE-mandated one):

    ===== =====================================================
    bit   meaning
    ===== =====================================================
    0     request a test session
    1     release the test session
    2     independent CPU-hold request
    3     select internal scan (scan enable + scan clock gate)
    4     select MBIST and issue one start pulse
    5     select analog test
    6     select loader/debug access
    7     clear sticky status (one pulse)
    11:8  analog/instrument select
    15:12 scan target/bank (reserved for the scan architecture)
    16    cancel the outstanding/accepted request (takes precedence)
    31:17 reserved
    ===== =====================================================

    ``busy`` is in the TCK domain and tells the host why a new Update-DR was
    not accepted.  ``rejected`` is a one-cycle TCK pulse for the same event.
    A busy command is always rejected, including cancel: cancel is a normal
    command that may only be sent after the previous ACK, so the stable
    payload invariant is never broken.
    """

    __test__ = False

    def __init__(self, command, strobe, request=None):
        self.command = command
        self.strobe = strobe
        self.request = request if request is not None else TestRequest()
        self.request_valid = Signal()
        self.busy = Signal()
        self.rejected = Signal()
        self.rejected_sticky = Signal()
        self.cancel_sticky = Signal()
        self.clear = Signal()
        self.cpu_hold_request = Signal()
        self.link_ready = Signal()
        self.link_reset = Signal()
        self.command_sequence = Signal(4)
        self.command_sequence_hold = Signal(4)
        self.last_accepted_sequence = Signal(4)

        # TCK-side request/acknowledge state.  A reset in either domain must not
        # look like a command: the system side drives link_reset while the
        # link is not established, and the TCK side clears both toggles,
        # payload and busy before advertising link_ready again.
        req_toggle = Signal(name="test_control_req")
        ack_meta = Signal(name="test_control_ack_meta")
        ack_sync = Signal(name="test_control_ack_sync")
        ack_toggle = Signal(name="test_control_ack_toggle")
        remote_reset_meta = Signal(name="test_control_link_reset_meta")
        remote_reset_sync = Signal(name="test_control_link_reset_sync")
        command_hold = Signal(32, name="test_control_command_hold")
        self.command_sequence_hold.attr.add("keep")
        for signal in (ack_meta, ack_sync, remote_reset_meta,
                       remote_reset_sync):
            signal.attr.add("async_reg")
            signal.attr.add("keep")
        command_hold.attr.add("keep")
        self.sync.jtag += [
            ack_meta.eq(ack_toggle),
            ack_sync.eq(ack_meta),
            remote_reset_meta.eq(self.link_reset),
            remote_reset_sync.eq(remote_reset_meta),
            self.rejected.eq(0),
            If(remote_reset_sync,
               # The other domain has reset or has not established the link.
               # Clear the complete request half, do not let a toggle edge
               # carry the old payload across as a fresh command.
               command_hold.eq(0),
               self.command_sequence_hold.eq(0),
               self.command_sequence.eq(0),
               req_toggle.eq(0),
               self.busy.eq(0),
               self.rejected_sticky.eq(0),
               self.cancel_sticky.eq(0),
               self.link_ready.eq(1),
               ).Else(
                   self.link_ready.eq(1),
                   If(self.strobe,
                      If(~self.busy,
                         command_hold.eq(self.command),
                         self.command_sequence_hold.eq(
                             self.command_sequence + 1),
                         self.command_sequence.eq(
                             self.command_sequence + 1),
                         req_toggle.eq(~req_toggle),
                         self.busy.eq(1),
                         self.rejected_sticky.eq(0),
                         If(self.command[7],
                            self.rejected_sticky.eq(0),
                            self.cancel_sticky.eq(0),
                            ),
                         If(self.command[16],
                            self.cancel_sticky.eq(1),
                            ),
                         ).Else(
                             self.rejected.eq(1),
                             self.rejected_sticky.eq(1),
                         ),
                      ).Else(
                          If(ack_sync == req_toggle,
                             self.busy.eq(0),
                             ),
                      ),
               ),
        ]

        # System-side synchronisers and command application.
        req_meta = Signal(name="test_control_req_meta")
        req_sync = Signal(name="test_control_req_sync")
        tck_ready_meta = Signal(name="test_control_link_ready_meta")
        tck_ready_sync = Signal(name="test_control_link_ready_sync")
        for signal in (req_meta, req_sync, tck_ready_meta, tck_ready_sync):
            signal.attr.add("async_reg")
            signal.attr.add("keep")
        link_up = Signal(reset=0, name="test_control_link_up")
        cmd = command_hold
        self.comb += self.link_reset.eq(~link_up)
        self.sync.sys += [
            req_meta.eq(req_toggle),
            req_sync.eq(req_meta),
            tck_ready_meta.eq(self.link_ready),
            tck_ready_sync.eq(tck_ready_meta),
            self.request_valid.eq(0),
            self.clear.eq(0),
            self.request.mbist_start.eq(0),
            self.request.mbist_abort.eq(0),
            If(~link_up,
               # The link is not established.  Clear the entire request so a
               # stale toggle or payload cannot leak into policy after a reset
               # in either domain.  The TCK side is doing the same on its
               # link_reset input.
               self.request.test_mode.eq(0),
               self.request.mode.eq(MODE_IDLE),
               self.request.scan_session.eq(0),
               self.request.scan_enable.eq(0),
               self.request.scan_reset.eq(0),
               self.request.scan_clock_enable.eq(0),
               self.request.capture_request.eq(0),
               self.request.mbist_start.eq(0),
               self.request.mbist_abort.eq(0),
               self.request.loader_enable.eq(0),
               self.request.analog_enable.eq(0),
               self.request.analog_select.eq(0),
               self.cpu_hold_request.eq(0),
               If(tck_ready_sync,
                  link_up.eq(1),
                  # Baseline the acknowledgement against the cleared TCK
                  # toggle.  This also discards a toggle left over from a
                  # system-only reset.
                  ack_toggle.eq(req_sync),
                  ),
               ).Elif(~tck_ready_sync,
                     # A TCK reset drops link_ready.  Tear the link down and
                     # make the TCK side clear its half before accepting any
                     # new command.
                     link_up.eq(0),
                     ).Else(
                         If(req_sync != ack_toggle,
                            ack_toggle.eq(req_sync),
                            self.request_valid.eq(1),
                            self.last_accepted_sequence.eq(
                                self.command_sequence_hold),
                            If(cmd[16],
                               # Cancel is a complete teardown, like release,
                               # and is checked before every other bit.
                               self.request.test_mode.eq(0),
                               self.request.mode.eq(MODE_IDLE),
                               self.request.scan_session.eq(0),
                               self.request.scan_enable.eq(0),
                               self.request.scan_reset.eq(0),
                               self.request.scan_clock_enable.eq(0),
                               self.request.capture_request.eq(0),
                               self.request.mbist_start.eq(0),
                               self.request.mbist_abort.eq(0),
                               self.request.loader_enable.eq(0),
                               self.request.analog_enable.eq(0),
                               self.request.analog_select.eq(0),
                               self.cpu_hold_request.eq(0),
                               ).Elif(cmd[1],
                               # Release wins over every request bit in the
                               # same word.
                               self.request.test_mode.eq(0),
                               self.request.mode.eq(MODE_IDLE),
                               self.request.scan_session.eq(0),
                               self.request.scan_enable.eq(0),
                               self.request.scan_reset.eq(0),
                               self.request.scan_clock_enable.eq(0),
                               self.request.capture_request.eq(0),
                               self.request.mbist_start.eq(0),
                               self.request.mbist_abort.eq(0),
                               self.request.loader_enable.eq(0),
                               self.request.analog_enable.eq(0),
                               self.request.analog_select.eq(0),
                               self.cpu_hold_request.eq(0),
                               ).Elif(cmd[0],
                                     self.request.test_mode.eq(1),
                                     self.request.mode.eq(Mux(
                                         cmd[3], MODE_SCAN,
                                         Mux(cmd[4], MODE_MBIST,
                                             Mux(cmd[5], MODE_ANALOG,
                                                 Mux(cmd[6], MODE_LOADER,
                                                     MODE_IDLE))))),
                                     # bit3 selects the scan session; bit13
                                     # asks for a capture cycle.  During
                                     # capture SCE and the chain shift enable
                                     # are low, but the session remains
                                     # selected so the clock gate can issue
                                     # the capture pulse through
                                     # capture_request.
                                     self.request.scan_session.eq(cmd[3]),
                                     self.request.scan_enable.eq(
                                         cmd[3] & ~cmd[13]),
                                     self.request.scan_reset.eq(0),
                                     self.request.scan_clock_enable.eq(
                                         cmd[3] & ~cmd[13]),
                                     self.request.capture_request.eq(cmd[13]),
                                     self.request.mbist_start.eq(cmd[4]),
                                     self.request.mbist_abort.eq(0),
                                     self.request.loader_enable.eq(cmd[6]),
                                     self.request.analog_enable.eq(cmd[5]),
                                     self.request.analog_select.eq(cmd[8:12]),
                                     self.cpu_hold_request.eq(cmd[2]),
                                     ).Elif(cmd[2],
                                           self.cpu_hold_request.eq(1),
                                           ),
                            If(cmd[7],
                               self.clear.eq(1),
                               ),
                            ),
                     ),
        ]


class TestStatusCDC(Module):
    """Carry the system-domain status word into the TAP's TCK domain.

    Status is a level, not an event that can be lost: the system side keeps the
    latest value, sends one stable snapshot at a time, and only starts the next
    transfer after the TAP acknowledges the previous one.  A value that changes
    during a transfer is retained and sent afterwards.  The TAP never captures
    a live multi-bit value directly; it sees the held snapshot in
    ``status_word``.
    """

    __test__ = False

    def __init__(self, status, epoch=None):
        self.status = status
        #: High while the transport link is in reset.  A reset invalidates the
        #: in-flight snapshot and forces the next full status word to be
        #: retransmitted even if the live status has not changed.
        self.epoch = Signal() if epoch is None else epoch
        self.status_word = Signal(32)

        status_ext = Signal(32)
        self.comb += status_ext.eq(Cat(status,
                                       Constant(0, 32 - len(status))))

        # System side: two explicit storage elements instead of a pending bit
        # racing a snapshot register.  ``status_current`` always tracks the
        # live word; ``status_inflight`` is the one stable word currently on
        # the wire (or empty).  A change that arrives while a word is in flight
        # stays in status_current and is sent only after the acknowledgement,
        # so a BUSY->DONE transition cannot be erased by the same edge that
        # launches the previous snapshot.
        status_current = Signal(32)
        status_inflight = Signal(32)
        status_inflight_valid = Signal()
        req_toggle = Signal(name="test_status_req")
        ack_meta = Signal(name="test_status_ack_meta")
        ack_sync = Signal(name="test_status_ack_sync")
        ack_toggle = Signal(name="test_status_ack_toggle")
        for signal in (ack_meta, ack_sync):
            signal.attr.add("async_reg")
            signal.attr.add("keep")
        status_inflight.attr.add("keep")
        self.sync.sys += [
            status_current.eq(status_ext),
            If(self.epoch,
               # A TCK reset (or a link epoch change) clears the TAP's copy of
               # the word.  Mark the in-flight snapshot invalid and use a
               # sentinel that cannot equal a real status word (the upper 24
               # bits are always zero), so the next non-epoch cycle always
               # launches a fresh transfer even when the live value is
               # unchanged.  Re-baseline the request toggle against the
               # current acknowledgement so a reset edge is not consumed as
               # a new status event.
               status_inflight_valid.eq(0),
               status_inflight.eq(Constant((1 << 32) - 1, 32)),
               req_toggle.eq(ack_sync),
               ).Else(
                   If(~status_inflight_valid,
                      # Compare against the last snapshot that actually crossed, not
                      # against status_current.  A value that arrived while the link
                      # was busy must still be sent after the acknowledgement even
                      # though status_current has already moved to it.
                      If(status_inflight != status_current,
                         status_inflight.eq(status_current),
                         status_inflight_valid.eq(1),
                         req_toggle.eq(~req_toggle),
                         ),
                      ).Elif(req_toggle == ack_sync,
                            status_inflight_valid.eq(0),
                            ),
               ),
            ack_meta.eq(ack_toggle),
            ack_sync.eq(ack_meta),
        ]

        # TCK side: capture the held snapshot, then acknowledge.
        req_meta = Signal(name="test_status_req_meta")
        req_sync = Signal(name="test_status_req_sync")
        for signal in (req_meta, req_sync):
            signal.attr.add("async_reg")
            signal.attr.add("keep")
        self.sync.jtag += [
            req_meta.eq(req_toggle),
            req_sync.eq(req_meta),
            If(req_sync != ack_toggle,
               self.status_word.eq(status_inflight),
               ack_toggle.eq(req_sync),
               ),
        ]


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
