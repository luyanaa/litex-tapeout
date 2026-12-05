"""A plain-pin IEEE 1149.1 TAP backend for the ASIC flow.

The FPGA flow gets a BSCAN primitive from the vendor.  An ASIC does not:
``tck``/``tms``/``tdi``/``tdo`` are ordinary pads, so the TAP has to be built
from RTL while still presenting the interface LiteX's ``JTAGPHY`` expects.

This module deliberately separates three things that have different owners:

* :class:`ASICJTAGTAP` owns the TAP FSM, the active instruction and the TDO
  output register.  It owns the falling-edge TCK domain always, and the
  rising-edge TCK domain when ``own_jtag_domain=True``.  When nested under a
  PHY, ``own_jtag_domain=False`` makes it share the PHY's rising-edge domain.
* :class:`ASICJTAGEndpoint` is a primitive-compatible view of one data
  register.  ``JTAGPHY`` sees the same ``tck/tdi/tdo/reset/capture/shift``
  signals it would see from an FPGA BSCAN primitive.
* :func:`add_asic_jtagbone` is the LiteX side: ``JTAGPHY`` + ``UARTBone`` on
  the system bus.  It is opt-in; the TAP works before any SoC firmware exists.

The TAP FSM runs on the rising edge of TCK.  IR/DR shift and capture happen on
the rising edge; the active instruction latch and the TDO output register
happen on the falling edge.  That gives the tester a full half-cycle to sample
TDO.  The negative-edge domain is a real clock domain (``cd_jtag_neg``), not a
combinational inverter; it must be constrained and clock-tree balanced in the
physical flow.

Only the IEEE state behaviour that this project can prove is implemented here.
EXTEST/SAMPLE/PRELOAD still need a pad-level boundary-scan register and BSDL,
which the Difetto flow does not yet provide; they select the bypass path rather
than pretending a boundary test exists.
"""

from migen import (Case, Cat, ClockDomain, ClockDomainsRenamer, ClockSignal,
                   Constant, If, Module, Mux, Signal)
from migen.genlib.resetsync import AsyncResetSynchronizer

from litex.soc.cores.jtag import JTAGTAPFSM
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
IR_DTMCS = 0x10
IR_DMI = 0x11
IR_BYPASS = 0x1f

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
    TAP latches ``instruction`` from it on the falling edge in Update-IR.
    """

    def __init__(self, width=IR_WIDTH, reset_value=IR_IDCODE):
        if width < 2:
            raise ValueError("IR must be at least two bits wide")
        self.width = width
        self.reset_value = reset_value
        self.capture = Signal()
        self.shift = Signal()
        self.update = Signal()
        self.tdi = Signal()
        self.reset = Signal()
        self.tdo = Signal()
        self.shift_reg = Signal(width, reset=reset_value)
        self.instruction = Signal(width, reset=reset_value)

        self.comb += self.tdo.eq(self.shift_reg[0])
        self.sync += [
            # Test-Logic-Reset selects IDCODE.  Capture-IR is a separate
            # state and loads the required 01 pattern in the low two bits.
            If(self.reset,
               self.shift_reg.eq(reset_value),
               self.instruction.eq(reset_value),
               ).Elif(self.capture,
                     self.shift_reg.eq(Cat(Constant(1, 2),
                                          Constant(0, width - 2))),
                     ).Elif(self.shift,
                           self.shift_reg.eq(Cat(self.shift_reg[1:], self.tdi)),
                           ).Elif(self.update,
                                 self.instruction.eq(self.shift_reg),
                                 ),
        ]


class ASICJTAGEndpoint(Module):
    """One DR exposed through the interface ``JTAGPHY`` expects.

    ``tdo`` is an input to the TAP (driven by ``JTAGPHY``), not the chip's TDO
    pad.  The TAP selects it when the active instruction equals ``opcode`` and
    registers it on the falling TCK edge.

    ``sel`` is exposed so a caller that understands multiple user chains can
    tell whether this endpoint is selected; ``JTAGPHY`` also uses it when
    present.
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


class ASICJTAGTAP(Module):
    """A 5-bit IEEE 1149.1 TAP on plain ASIC pins.

    Pads are a record with ``tck``, ``tms``, ``tdi``, ``trst_n``, ``tdo`` and
    ``tdo_oe``.  ``trst_n`` is optional; if absent the TAP relies on TCK
    clocks and Test-Logic-Reset.  The TDO output and output-enable are
    registered on the falling TCK edge.  They are explicit pads, not a
    ``Tristate`` special, because the IHP pad provider exposes the enable
    separately.
    """

    def __init__(self, pads, ir_width=IR_WIDTH, idcode=DEFAULT_IDCODE,
                 boundary_register=None, test_control=None, mbist_status=None,
                 scan_config=None, own_jtag_domain=True, status_word=None):
        if idcode & 1 == 0:
            raise ValueError("IDCODE bit 0 must be 1 (IEEE 1149.1)")
        if ir_width < 5:
            raise ValueError("IR width must be at least five for this map")
        self.pads = pads
        self.ir_width = ir_width
        self.idcode_value = idcode
        self.endpoints = {}
        self.tck = pads.tck
        self.tms = pads.tms
        self.tdi = pads.tdi
        self.trst_n = getattr(pads, "trst_n", Constant(1))
        self.tdo = pads.tdo
        self.tdo_oe = getattr(pads, "tdo_oe", Signal(name="tap_tdo_oe"))
        if not hasattr(pads, "tdo_oe"):
            self.comb += self.tdo_oe.eq(0)

        # TCK and its falling-edge companion.  These are two real clock
        # domains; do not collapse this into a combinational inverter.
        #
        # ``own_jtag_domain=False`` is used when this TAP is nested under
        # LiteX's JTAGPHY: the PHY already owns the rising-edge TCK domain, and
        # letting the TAP create a second same-source domain is exactly the
        # clock-tree/STA defect this split avoids.  The TAP still owns its
        # negedge domain; its rising-edge logic resolves against the PHY domain.
        self.own_jtag_domain = own_jtag_domain
        self.clock_domains.cd_jtag_neg = ClockDomain("jtag_neg")
        self.comb += ClockSignal("jtag_neg").eq(~self.tck)
        if own_jtag_domain:
            self.clock_domains.cd_jtag = ClockDomain("jtag")
            self.comb += ClockSignal("jtag").eq(self.tck)
            self.specials += AsyncResetSynchronizer(
                self.cd_jtag, ~self.trst_n)
        self.specials += AsyncResetSynchronizer(
            self.cd_jtag_neg, ~self.trst_n)

        # TAP state machine.  It is reused, not reimplemented.
        self.submodules.tap = ClockDomainsRenamer("jtag")(JTAGTAPFSM(self.tms))

        # IR shift/capture on the rising edge; active instruction is latched
        # on the falling edge in Update-IR so a Shift-IR value never selects a
        # DR or test mode before it is committed.
        self.submodules.ir = ClockDomainsRenamer("jtag")(
            TapInstructionRegister(ir_width))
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

        # IDCODE and BYPASS are required DRs.  The other register objects are
        # placeholders for the instruction map; only the ones explicitly wired
        # by the SoC have protocol meaning.
        def dr(width, capture_value=None):
            return ClockDomainsRenamer("jtag")(
                JtagDataRegister(width, capture_value=capture_value))

        self.submodules.idcode = dr(32, Constant(idcode))
        self.submodules.bypass = dr(1, Constant(0))
        self.submodules.test_control = dr(32)
        self.submodules.mbist_control = dr(32)
        self.submodules.mbist_status = dr(32)
        self.submodules.analog_test = dr(16)
        self.submodules.scan_config = dr(16)
        self.boundary = (boundary_register
                         if boundary_register is not None
                         else self.bypass)
        if boundary_register is not None:
            self.submodules.boundary = boundary_register

        # The status word is supplied by the SoC's status CDC in the TCK
        # domain.  A standalone TAP has no policy layer to ask, so it presents
        # zero until one is wired.
        if status_word is None:
            self.comb += self.mbist_status.capture_value.eq(0)
        else:
            self.comb += self.mbist_status.capture_value.eq(status_word)

        # Only the selected DR may capture, shift or update.  Driving all
        # registers from the global TAP strokes would make a scan of IDCODE
        # silently overwrite the bypass/control registers and would give an
        # unselected endpoint side effects, which the TAP contract forbids.
        self.dr_selects = {}
        other_select = Signal(name="tap_other_dr_select")

        def add_select(code, register):
            select = Signal(name=f"tap_dr_select_{code}")
            self.dr_selects[code] = select
            self.comb += [
                select.eq(active_ir == code),
                register.tdi.eq(self.tdi),
                register.capture.eq(self.tap.CAPTURE_DR & select),
                register.shift.eq(self.tap.SHIFT_DR & select),
                register.update.eq(self.tap.UPDATE_DR & select),
            ]

        add_select(IR_IDCODE, self.idcode)
        add_select(IR_TEST_CONTROL, self.test_control)
        add_select(IR_MBIST_CONTROL, self.mbist_control)
        add_select(IR_MBIST_STATUS, self.mbist_status)
        add_select(IR_ANALOG_TEST, self.analog_test)
        add_select(IR_SCAN_CONFIG, self.scan_config)
        if boundary_register is not None:
            add_select(IR_EXTEST, self.boundary)
            add_select(IR_SAMPLE_PRELOAD, self.boundary)

        # BYPASS is the default for IR_BYPASS, unimplemented instructions and
        # the optional boundary opcodes when no boundary register was supplied.
        # An endpoint installed later overrides this when its own select is
        # active.
        self.bypass_select = bypass_select = Signal(name="tap_bypass_select")
        base_selects = [self.dr_selects[code] for code in
                        (IR_IDCODE, IR_TEST_CONTROL, IR_MBIST_CONTROL,
                         IR_MBIST_STATUS, IR_ANALOG_TEST, IR_SCAN_CONFIG)]
        if boundary_register is not None:
            base_selects += [self.dr_selects[IR_EXTEST],
                             self.dr_selects[IR_SAMPLE_PRELOAD]]
        other_expr = base_selects[0]
        for select in base_selects[1:]:
            other_expr = other_expr | select
        self.comb += [
            other_select.eq(other_expr),
            bypass_select.eq((active_ir == IR_BYPASS) | ~other_select),
            self.bypass.tdi.eq(self.tdi),
            self.bypass.capture.eq(self.tap.CAPTURE_DR & bypass_select),
            self.bypass.shift.eq(self.tap.SHIFT_DR & bypass_select),
            self.bypass.update.eq(self.tap.UPDATE_DR & bypass_select),
        ]

        # TDO selection for the built-in DRs.  Unknown and unimplemented
        # instructions take the BYPASS path.  EXTEST/SAMPLE are included here
        # only if a real boundary register was supplied; otherwise the default
        # below selects BYPASS.
        self.dr_tdo = dr_tdo = Signal()
        self.comb += Case(active_ir, {
            IR_IDCODE: dr_tdo.eq(self.idcode.tdo),
            IR_BYPASS: dr_tdo.eq(self.bypass.tdo),
            IR_TEST_CONTROL: dr_tdo.eq(self.test_control.tdo),
            IR_MBIST_CONTROL: dr_tdo.eq(self.mbist_control.tdo),
            IR_MBIST_STATUS: dr_tdo.eq(self.mbist_status.tdo),
            IR_ANALOG_TEST: dr_tdo.eq(self.analog_test.tdo),
            IR_SCAN_CONFIG: dr_tdo.eq(self.scan_config.tdo),
            IR_EXTEST: dr_tdo.eq(self.boundary.tdo),
            IR_SAMPLE_PRELOAD: dr_tdo.eq(self.boundary.tdo),
            "default": dr_tdo.eq(self.bypass.tdo),
        })

        # TDO and its output enable are registered on the falling edge.  The
        # last Shift bit is therefore stable before the tester's next rising
        # edge; OE drops only after the Shift state has ended.
        tdo_next = Signal()
        tdo_oe_next = Signal()
        tdo_reg = Signal()
        tdo_oe_reg = Signal()
        self.comb += [
            tdo_next.eq(Mux(self.tap.SHIFT_IR, self.ir.tdo,
                             Mux(self.tap.SHIFT_DR, dr_tdo, 0))),
            tdo_oe_next.eq(self.tap.SHIFT_IR | self.tap.SHIFT_DR),
        ]
        self.sync.jtag_neg += [
            tdo_reg.eq(tdo_next),
            tdo_oe_reg.eq(tdo_oe_next),
        ]
        self.comb += [
            self.tdo.eq(tdo_reg),
            self.tdo_oe.eq(tdo_oe_reg),
        ]

    def add_endpoint(self, opcode, name="jtag_endpoint"):
        """Expose one DR through the ``JTAGPHY``/BSCAN-shaped interface.

        The returned endpoint is a view, not another TAP.  Its ``tdo`` must be
        driven by the stream PHY; this method only selects it when the active
        IR equals ``opcode``.
        """

        if opcode in self.endpoints:
            raise ValueError(f"JTAG endpoint opcode {opcode:#04x} already exists")
        sel = Signal(name=f"tap_endpoint_sel_{opcode}")
        self.comb += sel.eq(self.active_ir == opcode)
        endpoint = ASICJTAGEndpoint(
            opcode=opcode,
            tck=self.tck,
            tdi=self.tdi,
            reset=self.tap.TEST_LOGIC_RESET,
            capture=self.tap.CAPTURE_DR,
            shift=self.tap.SHIFT_DR,
            update=self.tap.UPDATE_DR,
            sel=sel,
        )
        self.submodules += endpoint
        self.endpoints[opcode] = endpoint
        # A later assignment has priority in Migen comb statements; the
        # endpoint's active select is one-hot, so this remains deterministic
        # even when several endpoints exist.
        self.comb += [
            If(endpoint.sel,
               self.dr_tdo.eq(endpoint.tdo),
               self.bypass_select.eq(0),
               ),
        ]
        return endpoint


def add_asic_jtagbone(soc, tap, opcode=IR_LITEX_STREAM, data_width=8,
                      name="jtagbone", clock_domain="sys"):
    """Attach LiteX ``JTAGPHY`` + ``UARTBone`` to an ASIC TAP endpoint.

    This is the ASIC equivalent of ``SoC.add_jtagbone()``.  It does not select
    an FPGA device or inspect ``platform.jtag_support``; the TAP is supplied by
    the caller.  The endpoint opcode must be unique.

    The TAP must have been created with ``own_jtag_domain=False``.  It is nested
    under the PHY so both share the PHY's single rising-edge ``jtag`` clock
    domain; the TAP still owns its falling-edge domain.  Nesting is why the TAP
    is not added to ``soc.submodules`` separately.
    """

    from litex.soc.cores.jtag import JTAGPHY
    from litex.soc.cores.uart import UARTBone

    if getattr(tap, "own_jtag_domain", True):
        raise ValueError(
            "add_asic_jtagbone needs ASICJTAGTAP(..., own_jtag_domain=False) "
            "so the TAP and PHY share one TCK clock domain")

    endpoint = tap.add_endpoint(opcode, name=f"{name}_endpoint")
    phy = JTAGPHY(jtag=endpoint, data_width=data_width,
                  clock_domain=clock_domain)
    # The TAP is a child of the PHY: its rising-edge logic then resolves to
    # the PHY's local jtag domain instead of creating a sibling domain with
    # the same TCK source.  The TAP's negedge domain remains local to it.
    phy.submodules.tap = tap
    # UARTBone owns the PHY as its ``phy`` submodule; do not also add the PHY
    # at the SoC level, or the same fragment would be elaborated twice.
    bone = UARTBone(phy=phy, clk_freq=soc.sys_clk_freq,
                    address_width=soc.bus.address_width)
    soc.submodules.jtagbone = bone
    # Keep the handles available without LiteXModule's __setattr__ adding
    # another submodule with the same object.
    object.__setattr__(soc, "jtag_tap", tap)
    object.__setattr__(soc, "jtag_phy", phy)
    soc.bus.add_master(name, bone.wishbone)
    return phy, bone
