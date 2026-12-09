"""A plain-pin IEEE 1149.1 TAP backend for the ASIC flow.

The FPGA flow gets a BSCAN primitive from the vendor.  An ASIC does not:
``tck``/``tms``/``tdi``/``tdo`` are ordinary pads, so the TAP has to be built
from RTL while still presenting the interface LiteX's ``JTAGPHY`` expects.

This module deliberately separates three things that have different owners:

* :class:`ASICJTAGTAP` owns the TAP FSM, the active instruction and the TDO
  output register.  It owns the falling-edge TCK domain always, and the
  rising-edge TCK domain and its TRST reset when
  ``own_jtag_domain=True``.  When nested under a PHY,
  ``own_jtag_domain=False`` makes it share the PHY's rising-edge domain; the
  ASIC SoC integration uses the opposite direction (TAP owns, PHY reuses).
* :class:`ASICJTAGEndpoint` is a primitive-compatible view of one data
  register.  ``JTAGPHY`` sees the same ``tck/tdi/tdo/reset/capture/shift``
  signals it would see from an FPGA BSCAN primitive.
* :func:`add_asic_jtagbone` is the LiteX side: ``JTAGPHY`` + ``UARTBone`` on
  the system bus.  It is opt-in; the TAP works before any SoC firmware exists.

The TAP FSM runs on the rising edge of TCK.  IR/DR shift and capture happen on
the rising edge; the active instruction latch and the TDO output register
happen on the falling edge.  That gives the tester a full half-cycle to sample
TDO.  The falling-edge logic is a Migen domain whose clock is the inverted TCK
net (``jtag_neg_clk``).  The inverter is a hard library cell, and the SDC
constrains only the TCK port: CTS treats the inverter as part of the TCK clock
network and clones it next to the falling-edge registers.  Do not put a
``create_generated_clock`` on ``jtag_neg_clk`` -- ``repair_clock_inverters``
removes that net, leaving the generated clock bound to a freed object and
crashing CTS.  TDO and TDO_OE are also gated by ``trst_n`` so TRST can force the
pad safe while TCK is stopped.

Only the IEEE state behaviour that this project can prove is implemented here.
EXTEST/SAMPLE/PRELOAD still need a pad-level boundary-scan register and BSDL,
which the Difetto flow does not yet provide; they select the bypass path rather
than pretending a boundary test exists.
"""

from migen import (Case, Cat, ClockDomain, ClockDomainsRenamer, ClockSignal,
                   Constant, If, Module, Mux, Signal)
from migen.genlib.fsm import FSM, NextState
from migen.genlib.resetsync import AsyncResetSynchronizer

from litex_tapeout.ip.clocking import ClockInverter
from litex_tapeout.ip.test_access import JtagDataRegister

# IEEE 1149.1 instruction allocation for this project.  These are not an
# existing litex-tapeout ABI; they are the first internal map.  The 5-bit IR
# leaves room for the RISC-V DTM opcodes, but compatibility with the RISC-V
# JTAG DTM specification is a separate claim and is not made here.
IR_WIDTH = 5
IR_EXTEST = 0x00
IR_IDCODE = 0x01
IR_LITEX_STREAM = 0x02
IR_TEST_CONTROL = 0x03
IR_SAMPLE_PRELOAD = 0x04
IR_INTERNAL_SCAN = 0x05
IR_MBIST_CONTROL = 0x06
IR_MBIST_STATUS = 0x07
IR_ANALOG_TEST = 0x08
IR_SCAN_CONFIG = 0x09
IR_TEST_CONTROL_STATUS = 0x13
IR_DTMCS = 0x10
IR_DMI = 0x11
IR_BYPASS = 0x1f

# Opcodes that belong to the TAP's own instruction map.  They are never
# available to ``add_endpoint``/``register_dr``; an external DR must use one of
# the unclaimed opcodes.  EXTEST and SAMPLE/PRELOAD are listed even when no
# boundary register is supplied: an absent boundary register means BYPASS, not
# permission to repurpose their opcodes.
TAP_OWNED_OPCODES = frozenset({
    IR_EXTEST, IR_IDCODE, IR_TEST_CONTROL, IR_SAMPLE_PRELOAD,
    IR_INTERNAL_SCAN, IR_MBIST_CONTROL, IR_MBIST_STATUS, IR_ANALOG_TEST,
    IR_SCAN_CONFIG, IR_TEST_CONTROL_STATUS, IR_DTMCS, IR_DMI, IR_BYPASS,
})

# Opcodes that are intentionally left as placeholders in this revision.  They
# must resolve to BYPASS rather than presenting an empty register as a
# supported test feature.
TAP_UNIMPLEMENTED_OPCODES = frozenset({
    IR_INTERNAL_SCAN, IR_MBIST_CONTROL, IR_ANALOG_TEST, IR_SCAN_CONFIG,
    IR_DTMCS, IR_DMI,
})

INSTRUCTION_NAMES = {
    IR_EXTEST: "EXTEST",
    IR_IDCODE: "IDCODE",
    IR_LITEX_STREAM: "LITEX_STREAM",
    IR_TEST_CONTROL: "TEST_CONTROL",
    IR_SAMPLE_PRELOAD: "SAMPLE/PRELOAD",
    IR_INTERNAL_SCAN: "INTERNAL_SCAN",
    IR_MBIST_CONTROL: "MBIST_CONTROL",
    IR_MBIST_STATUS: "MBIST_STATUS",
    IR_ANALOG_TEST: "ANALOG_TEST",
    IR_SCAN_CONFIG: "SCAN_CONFIG",
    IR_TEST_CONTROL_STATUS: "TEST_CONTROL_STATUS",
    IR_DTMCS: "DTMCS",
    IR_DMI: "DMI",
    IR_BYPASS: "BYPASS",
}


def make_idcode(part_number=0, manufacturer=0, version=0):
    """Build a 32-bit IDCODE without borrowing a real vendor's JEDEC ID.

    The fields follow the IEEE layout (version[31:28], part[27:12],
    manufacturer[11:1], LSB=1).  The default all-zero fields are a test ID only;
    a product must supply its own assigned values.
    """

    if not 0 <= version <= 0xf:
        raise ValueError("IDCODE version must fit in 4 bits")
    if not 0 <= part_number <= 0xffff:
        raise ValueError("IDCODE part number must fit in 16 bits")
    if not 0 <= manufacturer <= 0x7ff:
        raise ValueError("IDCODE manufacturer must fit in 11 bits")
    return (version << 28) | (part_number << 12) | (manufacturer << 1) | 1


DEFAULT_IDCODE = make_idcode()


class TapInstructionRegister(Module):
    """IR shift register with Capture-IR loading ``...01``.

    The shift register and the *active* instruction are intentionally separate:
    shifting a new instruction through IR must not change DR selection or test
    mode before Update-IR.  This class provides the shift-register side; the
    TAP latches ``active_ir`` from it on the falling edge in Update-IR.

    ``latch_update=False`` drops this module's own instruction latch entirely.
    ``ASICJTAGTAP`` uses that mode because it commits the instruction itself on
    the falling edge; keeping a second latch would leave an ``update`` input
    with no driver.
    """

    def __init__(self, width=IR_WIDTH, reset_value=IR_IDCODE, latch_update=True):
        if width < 2:
            raise ValueError("IR must be at least two bits wide")
        self.width = width
        self.reset_value = reset_value
        self.latch_update = latch_update
        self.capture = Signal()
        self.shift = Signal()
        self.tdi = Signal()
        self.reset = Signal()
        self.tdo = Signal()
        self.shift_reg = Signal(width, reset=reset_value)

        self.comb += self.tdo.eq(self.shift_reg[0])
        self.sync += [
            # Test-Logic-Reset selects IDCODE.  Capture-IR is a separate
            # state and loads the required 01 pattern in the low two bits.
            If(self.reset,
               self.shift_reg.eq(reset_value),
               ).Elif(self.capture,
                     self.shift_reg.eq(Cat(Constant(1, 2),
                                          Constant(0, width - 2))),
                     ).Elif(self.shift,
                           self.shift_reg.eq(Cat(self.shift_reg[1:], self.tdi)),
                           ),
        ]
        if latch_update:
            # The latch is optional.  ``ASICJTAGTAP`` commits the instruction
            # itself, on the falling edge in Update-IR, so that a value still
            # being shifted never selects a DR or a test mode.  When the
            # caller owns that commit, this module must not also keep a
            # second, unreachable instruction register: an ``update`` input
            # nobody drives leaves an undriven net in the netlist, which
            # LibreLane's Yosys synth check treats as an error.
            self.update = Signal()
            self.instruction = Signal(width, reset=reset_value)
            self.sync += If(self.update, self.instruction.eq(self.shift_reg))
        else:
            self.update = None
            self.instruction = None


class ASICJTAGEndpoint(Module):
    """One DR exposed through the interface ``JTAGPHY`` expects.

    ``tdo`` is an input to the TAP (driven by ``JTAGPHY``), not the chip's TDO
    pad.  The TAP selects it when the active instruction equals ``opcode`` and
    registers it on the falling TCK edge.

    ``capture``/``shift``/``update`` are qualified by the TAP router with
    ``sel`` before they reach this endpoint.  ``sel`` is also exposed for
    ``JTAGPHY``; callers must never re-drive the raw global DR strokes into a
    new endpoint.
    """

    def __init__(self, opcode, tck, tdi, reset, capture, shift, update, sel):
        self.opcode = opcode
        self.tck = tck
        self.tdi = tdi
        self.tdo = Signal()
        self.reset = reset
        self.capture = capture
        self.shift = shift
        self.update = update
        self.sel = sel


class ASICJTAGTAPFSM(Module):
    """IEEE 1149.1 TAP state machine with true combinational decoders.

    LiteX's ``JTAGTAPFSM`` creates its ``ongoing`` signals as plain
    ``Signal()`` objects and assigns them with ``eq(1)`` inside ``fsm.act``.
    Migen then infers a hold for those signals in every other state, so
    ``TEST_LOGIC_RESET`` stays high after reset and keeps the IR (and the
    PHY) in reset forever.  ``fsm.ongoing`` adds the missing default-0
    assignment; the transition table is identical to the IEEE TAP.
    """

    def __init__(self, tms):
        self.submodules.fsm = fsm = FSM(reset_state="TEST_LOGIC_RESET")

        transitions = [
            ("TEST_LOGIC_RESET", "RUN_TEST_IDLE", "TEST_LOGIC_RESET"),
            ("RUN_TEST_IDLE", "RUN_TEST_IDLE", "SELECT_DR_SCAN"),
            ("SELECT_DR_SCAN", "CAPTURE_DR", "SELECT_IR_SCAN"),
            ("CAPTURE_DR", "SHIFT_DR", "EXIT1_DR"),
            ("SHIFT_DR", "SHIFT_DR", "EXIT1_DR"),
            ("EXIT1_DR", "PAUSE_DR", "UPDATE_DR"),
            ("PAUSE_DR", "PAUSE_DR", "EXIT2_DR"),
            ("EXIT2_DR", "SHIFT_DR", "UPDATE_DR"),
            ("UPDATE_DR", "RUN_TEST_IDLE", "SELECT_DR_SCAN"),
            ("SELECT_IR_SCAN", "CAPTURE_IR", "TEST_LOGIC_RESET"),
            ("CAPTURE_IR", "SHIFT_IR", "EXIT1_IR"),
            ("SHIFT_IR", "SHIFT_IR", "EXIT1_IR"),
            ("EXIT1_IR", "PAUSE_IR", "UPDATE_IR"),
            ("PAUSE_IR", "PAUSE_IR", "EXIT2_IR"),
            ("EXIT2_IR", "SHIFT_IR", "UPDATE_IR"),
            ("UPDATE_IR", "RUN_TEST_IDLE", "SELECT_DR_SCAN"),
        ]

        # fsm.ongoing() adds the state==name assignment.  Migen's Case
        # lowering adds a hold for a decoder that is not assigned in every
        # branch, so each state also clears all the other decoders.  Without
        # this, TEST_LOGIC_RESET stays high after the first reset and holds
        # the IR in reset.
        decoders = {}
        for name, _, _ in transitions:
            decoders[name] = fsm.ongoing(name)
            setattr(self, name, decoders[name])
        for name, on_zero, on_one in transitions:
            fsm.act(name,
                    If(tms,
                       NextState(on_one),
                       ).Else(
                           NextState(on_zero),
                       ),
                    *[decoder.eq(0) for other, decoder in decoders.items()
                      if other != name],
                    )


class ASICJTAGTAP(Module):
    """A 5-bit IEEE 1149.1 TAP on plain ASIC pins.

    Pads are a record with ``tck``, ``tms``, ``tdi``, ``trst_n``, ``tdo`` and,
    optionally, ``tdo_oe``.  ``trst_n`` is required in this first ASIC
    revision: a TRST-less power-up sequence has not been proven against the
    ASICPlatform register initialisation rules.  The TDO output and output
    enable are registered on the falling TCK edge; they are explicit pads, not
    a ``Tristate`` special, because the IHP pad provider exposes the enable
    separately.
    """

    def __init__(self, pads, ir_width=IR_WIDTH, idcode=DEFAULT_IDCODE,
                 boundary_register=None, test_control=None, mbist_status=None,
                 scan_config=None, own_jtag_domain=True, status_word=None,
                 transport_status=None):
        if idcode & 1 == 0:
            raise ValueError("IDCODE bit 0 must be 1 (IEEE 1149.1)")
        if ir_width < 5:
            raise ValueError("IR width must be at least five for this map")
        self.pads = pads
        self.ir_width = ir_width
        self.idcode_value = idcode
        self.endpoints = {}
        self.dr_registry = {}
        self.dr_selects = {}
        self.tck = pads.tck
        self.tms = pads.tms
        self.tdi = pads.tdi
        # TRST_N is part of the first ASIC TAP contract.  Without an
        # asynchronous reset, ASIC power-up state cannot be assumed to match an
        # FPGA configuration initialisation, so the reset pad stays mandatory
        # until a five-TMS/TCK recovery test exists for a TRST-less variant.
        if not hasattr(pads, "trst_n"):
            raise ValueError(
                "ASICJTAGTAP requires a trst_n pad in this revision; "
                "a TRST-less power-up sequence is not yet proven")
        self.trst_n = pads.trst_n
        self.tdo = pads.tdo
        # If the pad provider has a separate output enable, use it directly.
        # If it does not, this signal is driven by the falling-edge register
        # below; do not also drive it with a constant here.
        self.tdo_oe = getattr(pads, "tdo_oe", Signal(name="tap_tdo_oe"))

        # TCK and its falling-edge companion.  These are two clock domains.
        # The rising domain is owned here; the falling domain is a Migen
        # domain driven by an inverted TCK net and is constrained by an
        # inverted generated clock in the ASIC SDC.
        #
        # ``own_jtag_domain=False`` is used only when this TAP is nested under
        # LiteX's JTAGPHY: the PHY then owns the rising-edge TCK domain.  The
        # ASIC SoC path uses the preferred opposite direction and has the PHY
        # setting ``create_jtag_domain=False``.  The TAP always owns its
        # negedge domain.
        self.own_jtag_domain = own_jtag_domain
        self.clock_domains.cd_jtag_neg = ClockDomain("jtag_neg")
        # A behavioural ``~`` on a clock net is cloned once per sink by the
        # technology mapper, which leaves no single net for the inverted
        # generated clock in the SDC to bind to and hands TritonCTS a loadless
        # net to walk into.  ``ClockInverter`` lowers to one hard inverter cell
        # in the ASIC flow; see litex_tapeout.ip.clocking for the details.
        self.specials += ClockInverter(self.tck, self.cd_jtag_neg.clk)
        # ``keep`` on the inverted clock net is safe now that its driver is a
        # library cell: ABC cannot clone or re-drive it.  It is kept purely so
        # the name the SDC references survives.
        self.cd_jtag_neg.clk.attr.add("keep")
        if own_jtag_domain:
            self.clock_domains.cd_jtag = ClockDomain("jtag")
            self.comb += ClockSignal("jtag").eq(self.tck)
            # Deliberately no ``keep`` here.  ``jtag_clk`` is a pure alias of
            # the TCK port, and the SDC constrains TCK on the port, so there is
            # nothing for a preserved net to do.  ``keep`` on an alias made
            # yosys emit a buffer whose output net ended up with zero loads,
            # which is one more loadless net on the TCK clock network.
            self.specials += AsyncResetSynchronizer(
                self.cd_jtag, ~self.trst_n)
        self.specials += AsyncResetSynchronizer(
            self.cd_jtag_neg, ~self.trst_n)

        # TAP state machine.  It is reused, not reimplemented.
        self.submodules.tap = ClockDomainsRenamer("jtag")(
            ASICJTAGTAPFSM(self.tms))

        # IR shift/capture on the rising edge; active instruction is latched
        # on the falling edge in Update-IR so a Shift-IR value never selects a
        # DR or test mode before it is committed.
        self.submodules.ir = ClockDomainsRenamer("jtag")(
            TapInstructionRegister(ir_width, latch_update=False))
        self.comb += [
            self.ir.tdi.eq(self.tdi),
            self.ir.capture.eq(self.tap.CAPTURE_IR),
            self.ir.shift.eq(self.tap.SHIFT_IR),
            self.ir.reset.eq(self.tap.TEST_LOGIC_RESET),
        ]
        self.active_ir = active_ir = Signal(ir_width, reset=IR_IDCODE)
        self.sync.jtag_neg += [
            If(self.tap.TEST_LOGIC_RESET,
               active_ir.eq(IR_IDCODE),
               ).Elif(self.tap.UPDATE_IR,
                     active_ir.eq(self.ir.shift_reg),
                     ),
        ]

        # Required and project-defined DRs.  Only registers with a real
        # protocol are instantiated; an unimplemented opcode must resolve to
        # BYPASS, not to a writable-looking register that the host could
        # mistake for a supported feature.
        def dr(width, capture_value=None):
            return ClockDomainsRenamer("jtag")(
                JtagDataRegister(width, capture_value=capture_value))

        self.submodules.idcode = dr(32, Constant(idcode))
        self.submodules.bypass = dr(1, Constant(0))
        self.submodules.test_control = dr(32)
        self.submodules.mbist_status = dr(32)
        self.submodules.test_control_status = dr(32)
        # MBIST_CONTROL, ANALOG_TEST and SCAN_CONFIG are not instantiated in
        # this revision.  Their opcodes resolve to BYPASS until a real policy
        # and protocol exist; an empty writable register would advertise a
        # capability the silicon does not have.
        self.boundary = (boundary_register
                         if boundary_register is not None
                         else self.bypass)
        if boundary_register is not None:
            self.submodules.boundary = boundary_register

        # Status word is supplied by the SoC's status CDC in the TCK domain.
        # A standalone TAP has no policy layer to ask, so it presents zero.
        if status_word is None:
            self.comb += self.mbist_status.capture_value.eq(0)
        else:
            self.comb += self.mbist_status.capture_value.eq(status_word)
        if transport_status is None:
            self.comb += self.test_control_status.capture_value.eq(0)
        else:
            self.comb += self.test_control_status.capture_value.eq(
                transport_status)
        # TEST_CONTROL is a write-only command register: the host shifts a
        # command in and Update-DR strobes the transport CDC, which is the
        # only thing this DR drives.  Capture-DR has nothing to report, so it
        # presents zeros.  Leaving it undriven would not be harmless: TDO
        # would shift out whatever the undriven net happens to resolve to, and
        # the netlist would carry an undriven wire that LibreLane's Yosys
        # synth check rejects.
        self.comb += self.test_control.capture_value.eq(0)

        # One router owns all opcode claims.  The default data path is BYPASS;
        # every registered opcode clears the default and selects its one DR.
        self.dr_tdo = Signal(name="tap_dr_tdo")
        self.bypass_select = Signal(name="tap_bypass_select")
        self.dr_select_onehot = Signal(name="tap_dr_select_onehot")
        self.dr_select_error = Signal(name="tap_dr_select_error")
        self.comb += [
            self.dr_tdo.eq(self.bypass.tdo),
            self.bypass_select.eq(1),
            self.bypass.tdi.eq(self.tdi),
            self.bypass.capture.eq(self.tap.CAPTURE_DR & self.bypass_select),
            self.bypass.shift.eq(self.tap.SHIFT_DR & self.bypass_select),
            self.bypass.update.eq(self.tap.UPDATE_DR & self.bypass_select),
        ]

        self.unimplemented_opcodes = TAP_UNIMPLEMENTED_OPCODES
        if boundary_register is None:
            self.unimplemented_opcodes |= frozenset(
                {IR_EXTEST, IR_SAMPLE_PRELOAD})
        self._registered_endpoints = []
        self._register_dr(
            (IR_IDCODE,), self.idcode, width=32, name="IDCODE", internal=True)
        self._register_dr(
            (IR_TEST_CONTROL,), self.test_control, width=32,
            name="TEST_CONTROL", internal=True)
        self._register_dr(
            (IR_MBIST_STATUS,), self.mbist_status, width=32,
            name="MBIST_STATUS", internal=True)
        self._register_dr(
            (IR_TEST_CONTROL_STATUS,), self.test_control_status, width=32,
            name="TEST_CONTROL_STATUS", internal=True)
        if boundary_register is not None:
            self._register_dr(
                (IR_EXTEST, IR_SAMPLE_PRELOAD), boundary_register,
                width=getattr(boundary_register, "width", None),
                name="BOUNDARY", internal=True)
        self._refresh_router_check()

        # TDO and its output enable are registered on the falling edge.  The
        # last Shift bit is therefore stable before the tester's next rising
        # edge; OE drops only after the Shift state has ended.
        tdo_next = Signal()
        tdo_oe_next = Signal()
        tdo_reg = Signal()
        tdo_oe_reg = Signal()
        self.comb += [
            tdo_next.eq(Mux(self.tap.SHIFT_IR, self.ir.tdo,
                             Mux(self.tap.SHIFT_DR, self.dr_tdo, 0))),
            tdo_oe_next.eq(self.tap.SHIFT_IR | self.tap.SHIFT_DR),
        ]
        self.sync.jtag_neg += [
            tdo_reg.eq(tdo_next),
            tdo_oe_reg.eq(tdo_oe_next),
        ]
        self.comb += [
            # The falling-edge registers are ordinary domain flops in this
            # ASIC flow, so their domain reset is synchronous.  If TRST is
            # asserted while TCK is stopped there is no edge to clear them;
            # gate the pad outputs with TRST_N so TDO is low and the output
            # enable is off in that case.  This is an output-safety property,
            # not a claim that every TAP register has an async reset.
            self.tdo.eq(tdo_reg & self.trst_n),
            self.tdo_oe.eq(tdo_oe_reg & self.trst_n),
        ]

    def _validate_opcode(self, opcode, internal=False):
        if isinstance(opcode, bool) or not isinstance(opcode, int):
            raise ValueError(f"JTAG opcode must be an integer, not {opcode!r}")
        if opcode < 0 or opcode >= (1 << self.ir_width):
            raise ValueError(
                f"JTAG opcode {opcode:#x} is outside the {self.ir_width}-bit IR")
        if opcode in self.dr_registry:
            raise ValueError(f"JTAG opcode {opcode:#04x} is already registered")
        if not internal and opcode in TAP_OWNED_OPCODES:
            raise ValueError(
                f"JTAG opcode {opcode:#04x} is owned by the TAP instruction map")

    def _register_dr(self, opcodes, endpoint, width=None, name="jtag_dr",
                     internal=False):
        """Register one DR under one or more opcodes, atomically.

        The endpoint is a Migen module exposing at least ``tdi``, ``tdo``,
        ``capture``, ``shift`` and ``update``.  A data register may have several
        aliases (EXTEST and SAMPLE/PRELOAD are the canonical example), but each
        opcode has exactly one owner and the endpoint's control signals are
        driven once, from the OR of its select signals.
        """
        codes = (opcodes,) if isinstance(opcodes, int) else tuple(opcodes)
        if not codes:
            raise ValueError("at least one opcode is required")
        for opcode in codes:
            self._validate_opcode(opcode, internal=internal)
        if len(set(codes)) != len(codes):
            raise ValueError("opcode aliases must be unique")
        for existing in self._registered_endpoints:
            if existing is endpoint:
                raise ValueError("the same DR endpoint cannot be registered twice")
        for attr in ("tdi", "tdo", "capture", "shift", "update"):
            if not hasattr(endpoint, attr):
                raise ValueError(
                    f"DR endpoint is missing the {attr!r} port required by the TAP")

        if width is None:
            width = getattr(endpoint, "width", None)
        if width is None:
            width = 1
        if isinstance(width, bool) or not isinstance(width, int) or width <= 0:
            raise ValueError(f"DR width must be a positive integer, not {width!r}")

        selects = []
        for opcode in codes:
            select = Signal(name=f"tap_dr_select_{opcode}")
            selects.append(select)
            self.comb += select.eq(self.active_ir == opcode)
        select_expr = selects[0]
        for select in selects[1:]:
            select_expr = select_expr | select

        # Qualify the endpoint's strokes at the router boundary.  JTAGPHY
        # also checks sel, but an endpoint used without JTAGPHY must not see
        # capture/shift/update for another DR's scan.
        self.comb += [
            endpoint.capture.eq(self.tap.CAPTURE_DR & select_expr),
            endpoint.shift.eq(self.tap.SHIFT_DR & select_expr),
            endpoint.update.eq(self.tap.UPDATE_DR & select_expr),
        ]
        if getattr(endpoint, "tdi", None) is not self.tdi:
            self.comb += endpoint.tdi.eq(self.tdi)
        if (hasattr(endpoint, "reset")
                and endpoint.reset is not self.tap.TEST_LOGIC_RESET):
            self.comb += endpoint.reset.eq(self.tap.TEST_LOGIC_RESET)
        if hasattr(endpoint, "sel"):
            self.comb += endpoint.sel.eq(select_expr)

        for opcode, select in zip(codes, selects):
            self.dr_selects[opcode] = select
            self.dr_registry[opcode] = {
                "endpoint": endpoint,
                "width": width,
                "name": name,
                "select": select,
                "selects": tuple(selects),
            }
        self._registered_endpoints.append(endpoint)
        # BYPASS is the default; a registered opcode overrides both the data
        # mux and the default-select flag exactly once for all its aliases.
        self.comb += Case(self.active_ir, {
            opcode: self.dr_tdo.eq(endpoint.tdo) for opcode in codes})
        self.comb += Case(self.active_ir, {
            opcode: self.bypass_select.eq(0) for opcode in codes})
        return self.dr_registry[codes[0]]

    def register_dr(self, opcodes, endpoint, width=None, name="jtag_dr"):
        """Public single-registry entry point for an external DR.

        ``opcodes`` may be one integer or an iterable of aliases.  The endpoint
        is not added as a submodule here; the caller owns its placement.  Call
        this before the TAP is elaborated.
        """
        binding = self._register_dr(
            opcodes, endpoint, width=width, name=name, internal=False)
        self._refresh_router_check()
        return binding

    def _refresh_router_check(self):
        selects = list(self.dr_selects.values())
        count = self.bypass_select
        for select in selects:
            count = count + select
        self.comb += self.dr_select_onehot.eq(count == 1)
        self.comb += self.dr_select_error.eq(~self.dr_select_onehot)

    def add_endpoint(self, opcode, name="jtag_endpoint"):
        """Expose one DR through the ``JTAGPHY``/BSCAN-shaped interface.

        The returned endpoint is a view, not another TAP.  Its ``tdo`` must be
        driven by the stream PHY; this method only selects it when the active
        IR equals ``opcode``.  Built-in and reserved opcodes are rejected here
        before a second DR can participate in the same scan.
        """
        if isinstance(opcode, bool) or not isinstance(opcode, int):
            raise ValueError(f"JTAG opcode must be an integer, not {opcode!r}")
        if opcode in self.endpoints:
            raise ValueError(f"JTAG endpoint opcode {opcode:#04x} already exists")
        # Validate before constructing/registering anything.
        self._validate_opcode(opcode, internal=False)
        endpoint = ASICJTAGEndpoint(
            opcode=opcode,
            tck=self.tck,
            tdi=self.tdi,
            reset=self.tap.TEST_LOGIC_RESET,
            capture=Signal(),
            shift=Signal(),
            update=Signal(),
            sel=Signal(),
        )
        self.register_dr((opcode,), endpoint, width=1, name=name)
        self.submodules += endpoint
        self.endpoints[opcode] = endpoint
        return endpoint


def add_asic_jtagbone(soc, tap, opcode=IR_LITEX_STREAM, data_width=8,
                      name="jtagbone", clock_domain="sys"):
    """Attach LiteX ``JTAGPHY`` + ``UARTBone`` to an ASIC TAP endpoint.

    This is the ASIC equivalent of ``SoC.add_jtagbone()``.  It does not select
    an FPGA device or inspect ``platform.jtag_support``; the TAP is supplied by
    the caller.  ``tap.add_endpoint()`` uses the TAP's single opcode registry,
    so a built-in or reserved opcode is rejected before the PHY is attached.

    The TAP owns the rising-edge TCK domain (and its TRST reset), and the PHY
    is instantiated with ``create_jtag_domain=False``.  The PHY is nested below
    the TAP through ``UARTBone`` so its ``sync.jtag`` logic resolves to the
    TAP's domain.  Nesting the PHY under the TAP is the ownership direction
    recommended for the ASIC flow: the TAP can be reset by TRST while the PHY
    transport still has its own CDC/reset path on the system side.
    """

    from litex.soc.cores.jtag import JTAGPHY
    from litex.soc.cores.uart import UARTBone

    if not getattr(tap, "own_jtag_domain", False):
        raise ValueError(
            "add_asic_jtagbone needs ASICJTAGTAP(..., own_jtag_domain=True) "
            "so the TAP owns the TCK domain and its TRST reset")

    endpoint = tap.add_endpoint(opcode, name=f"{name}_endpoint")
    try:
        phy = JTAGPHY(jtag=endpoint, data_width=data_width,
                      clock_domain=clock_domain,
                      create_jtag_domain=False)
    except TypeError as error:
        raise RuntimeError(
            "this LiteX JTAGPHY lacks create_jtag_domain; apply "
            "patches/litex-jtag-phy-create-domain.patch to deps/litex") from error
    # UARTBone owns the PHY as its ``phy`` submodule.  Put the bone below the
    # TAP rather than below the SoC: the PHY then resolves ``sync.jtag`` to the
    # TAP's domain.  Do not also add the PHY at SoC level, or the same fragment
    # would be elaborated twice.
    bone = UARTBone(phy=phy, clk_freq=soc.sys_clk_freq,
                    address_width=soc.bus.address_width)
    tap.submodules.jtagbone = bone
    soc.submodules.jtag_tap = tap
    # Keep the handles available without LiteXModule's __setattr__ adding
    # another submodule with the same object.
    object.__setattr__(soc, "jtag_tap", tap)
    object.__setattr__(soc, "jtag_phy", phy)
    soc.bus.add_master(name, bone.wishbone)
    # Optional bus and stream signals the LiteX masters do not drive.  An
    # undriven net is not a synthesis detail on an ASIC: the pad or the
    # downstream logic reads whatever the net resolves to, and LibreLane's
    # Yosys synth check refuses the netlist.  Tie them to the documented
    # "not used" value instead.
    #
    # * ``cti``/``bte``: ``Stream2Wishbone`` issues single classic transfers,
    #   so the cycle type is CTI_CLASSIC (0) and there is no burst encoding.
    # * ``phy.sink.first``: this is the bone's outgoing stream.  The bone
    #   drives ``last`` from its own byte counter but never asserts ``first``,
    #   because the JTAG byte stream is not packet framed at this level -- the
    #   loader frames it with a SYNC byte.
    # * ``phy.rx_cdc.sink.first``/``last``: the PHY's shift FSM drives only
    #   valid/data into the CDC; ``stream.Endpoint.connect()`` does not carry
    #   the optional framing signals.
    tie_offs = [
        bone.wishbone.cti.eq(0),
        bone.wishbone.bte.eq(0),
        phy.sink.first.eq(0),
    ]
    rx_cdc = getattr(phy, "rx_cdc", None)
    if rx_cdc is not None:
        tie_offs += [rx_cdc.sink.first.eq(0), rx_cdc.sink.last.eq(0)]
    soc.comb += tie_offs
    # Deliberately no ``create_generated_clock`` on ``jtag_neg_clk``.  The
    # falling-edge registers are on the TCK clock network through a hard
    # inverter; LibreLane's ``repair_clock_inverters`` clones that inverter to
    # each sink and deletes the original net.  A generated clock bound to the
    # deleted net crashes TritonCTS setupCharacterization (SIGSEGV in
    # checkFanoutPreamble).  Constraining TCK on the port is sufficient: the
    # clock propagates through the inverter, so STA sees the falling edge.
    return phy, bone
