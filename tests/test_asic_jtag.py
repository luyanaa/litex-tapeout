"""Protocol tests for the ASIC JTAG TAP backend.

The TAP is assembled from the LiteX state machine but the IR/DR semantics are
new.  These tests assert the two properties that are easy to get wrong and
expensive to discover on silicon:

* Capture-IR loads ``...01`` while the active instruction stays unchanged.
* Shifting an IR value does not select a DR until Update-IR commits it.

The TAP-level falling-edge and TCK-domain behaviour is checked at elaboration
time; a full pad-level testbench belongs with the silicon test plan.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from migen import ClockDomain, ClockSignal, Module, Record  # noqa: E402
from migen.sim import run_simulation  # noqa: E402
from litex.gen.fhdl import verilog  # noqa: E402

from litex_tapeout.build.asic import asic_special_overrides  # noqa: E402
from litex_tapeout.ip.asic_jtag import (  # noqa: E402
    ASICJTAGTAP,
    DEFAULT_IDCODE,
    IR_BYPASS,
    IR_IDCODE,
    IR_LITEX_STREAM,
    TapInstructionRegister,
    make_idcode,
)


def test_idcode_layout_and_default_is_not_a_vendor_id():
    value = make_idcode(part_number=0x1234, manufacturer=0x456, version=0xa)
    assert value & 1 == 1
    assert (value >> 28) == 0xa
    assert ((value >> 12) & 0xffff) == 0x1234
    assert ((value >> 1) & 0x7ff) == 0x456
    assert DEFAULT_IDCODE & 1 == 1
    # The default deliberately has zero manufacturer/part fields: it is a
    # bring-up ID, not an IHP or other vendor JEDEC identifier.
    assert DEFAULT_IDCODE == 1


def test_ir_capture_is_01_and_shift_does_not_change_active_instruction():
    dut = TapInstructionRegister(width=5, reset_value=IR_BYPASS)

    def bench():
        yield dut.reset.eq(1)
        yield
        yield dut.reset.eq(0)
        yield
        assert (yield dut.instruction) == IR_BYPASS
        assert (yield dut.shift_reg) == IR_BYPASS

        # Capture-IR must load 01 in the two least-significant positions.
        yield dut.capture.eq(1)
        yield
        yield
        yield dut.capture.eq(0)
        yield
        assert (yield dut.shift_reg) & 0x3 == 0x1
        assert (yield dut.instruction) == IR_BYPASS

        # Shift a different value through the shift register.  The active
        # instruction must not move until update is asserted.
        yield dut.shift.eq(1)
        for bit in (1, 0, 1):
            yield dut.tdi.eq(bit)
            yield
        yield dut.shift.eq(0)
        assert (yield dut.instruction) == IR_BYPASS
        assert (yield dut.shift_reg) != IR_BYPASS

        # Update-IR is the only commit point.
        yield dut.update.eq(1)
        yield
        yield
        yield dut.update.eq(0)
        yield
        assert (yield dut.instruction) == (yield dut.shift_reg)

    run_simulation(dut, bench())


def test_tap_elaborates_with_a_real_tck_and_falling_edge_domain():
    pads = Record([
        ("tck", 1), ("tms", 1), ("tdi", 1), ("trst_n", 1),
        ("tdo", 1), ("tdo_oe", 1),
    ])
    tap = ASICJTAGTAP(pads, idcode=make_idcode(part_number=0x42,
                                               manufacturer=0x7ff,
                                               version=0x1))
    endpoint = tap.add_endpoint(IR_LITEX_STREAM)
    assert endpoint.tck is pads.tck
    assert endpoint.tdi is pads.tdi
    assert endpoint.tdo is not pads.tdo  # endpoint TDO is JTAGPHY -> TAP

    out = verilog.convert(
        tap,
        ios={pads.tck, pads.tms, pads.tdi, pads.trst_n, pads.tdo, pads.tdo_oe},
        special_overrides=asic_special_overrides,
        name="tap_probe",
    )
    source = out.main_source
    assert "jtag_clk" in source
    assert "jtag_neg_clk" in source
    # The negative-edge output register and the asynchronous reset lowering
    # must both survive elaboration.
    assert "tdo_reg" in source
    assert "litex_tapeout_reset_sync" in source
    # Endpoint selection is by active IR, not by IR shift-register contents.
    assert "active_ir" in source
    # DR strokes must be qualified per register; a global shift would make an
    # unselected DR change during another DR's scan.
    assert "tap_dr_select_1" in source
    assert "tap_bypass_select" in source
    assert endpoint.opcode == IR_LITEX_STREAM
    assert IR_IDCODE == 1


def test_a_nested_tap_shares_the_parent_tck_domain():
    """The TAP must not create a second rising-edge TCK domain when nested.

    ``add_asic_jtagbone`` relies on this: the PHY owns the only jtag clock,
    and the TAP's rising-edge logic resolves against it.  The negedge domain
    stays local to the TAP.
    """

    pads = Record([
        ("tck", 1), ("tms", 1), ("tdi", 1), ("trst_n", 1),
        ("tdo", 1), ("tdo_oe", 1),
    ])

    class Shared(Module):
        def __init__(self):
            self.clock_domains.cd_jtag = ClockDomain()
            self.comb += ClockSignal("jtag").eq(pads.tck)
            self.submodules.tap = ASICJTAGTAP(
                pads, own_jtag_domain=False)

    dut = Shared()
    dut.tap.add_endpoint(IR_LITEX_STREAM)
    out = verilog.convert(
        dut,
        ios={pads.tck, pads.tms, pads.tdi, pads.trst_n, pads.tdo, pads.tdo_oe},
        special_overrides=asic_special_overrides,
        name="shared_tap",
    )
    source = out.main_source
    assert source.count("assign jtag_clk = ") == 1
    assert "tap_jtag_clk" not in source
    assert "jtag_neg_clk" in source
