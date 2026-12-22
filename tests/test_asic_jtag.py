"""Protocol and raw-RTL simulation tests for the ASIC JTAG TAP backend."""

import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from migen import (ClockDomain, ClockDomainsRenamer, ClockSignal, Constant,  # noqa: E402
                   If, Module, Record, Signal)
from migen.sim import run_simulation  # noqa: E402
from litex.gen.fhdl import verilog  # noqa: E402

from litex_tapeout.build.asic import (  # noqa: E402
    ASIC_ATTR_TRANSLATE,
    _RESET_SYNC_MODULE,
    asic_special_overrides,
)
from litex_tapeout.ip.asic_jtag import (  # noqa: E402
    ASICJTAGTAP,
    DEFAULT_IDCODE,
    IR_ANALOG_TEST,
    IR_BYPASS,
    IR_DTMCS,
    IR_DMI,
    IR_EXTEST,
    IR_IDCODE,
    IR_INTERNAL_SCAN,
    IR_LITEX_STREAM,
    IR_MBIST_CONTROL,
    IR_MBIST_STATUS,
    IR_SAMPLE_PRELOAD,
    IR_SCAN_CONFIG,
    IR_TEST_CONTROL,
    IR_TEST_CONTROL_STATUS,
    TapInstructionRegister,
    make_idcode,
)
from litex.soc.cores.jtag import JTAGTAPFSM, JTAGPHY  # noqa: E402
from litex_tapeout.ip.test_access import JtagDataRegister  # noqa: E402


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


def test_transport_status_is_a_read_only_dr():
    pads = Record([
        ("tck", 1), ("tms", 1), ("tdi", 1), ("trst_n", 1),
        ("tdo", 1), ("tdo_oe", 1),
    ])
    status = Signal(32)
    tap = ASICJTAGTAP(pads, transport_status=status)
    entry = tap.dr_registry[IR_TEST_CONTROL_STATUS]
    assert entry["width"] == 32
    assert entry["endpoint"] is tap.test_control_status
    out = verilog.convert(
        tap,
        ios={pads.tck, pads.tms, pads.tdi, pads.trst_n, pads.tdo, pads.tdo_oe},
        special_overrides=asic_special_overrides,
        name="tap_status_probe",
    )
    assert "test_control_status_jtagdataregister" in out.main_source


def test_test_control_capture_dr_returns_zeros():
    """TEST_CONTROL is write-only; Capture-DR must still have a driver.

    The host shifts a command in and Update-DR strobes the transport CDC.  There
    is nothing to read back, so Capture-DR presents zeros.  Leaving the capture
    source undriven is not harmless: TDO shifts out whatever the net resolves to
    and the netlist carries an undriven wire, which LibreLane's
    ``Checker.YosysSynthChecks`` rejects.
    """
    pads = Record([
        ("tck", 1), ("tms", 1), ("tdi", 1), ("trst_n", 1),
        ("tdo", 1), ("tdo_oe", 1),
    ])
    tap = ASICJTAGTAP(pads)
    out = verilog.convert(
        tap,
        ios={pads.tck, pads.tms, pads.tdi, pads.trst_n, pads.tdo, pads.tdo_oe},
        special_overrides=asic_special_overrides,
        name="tap_test_control_probe",
    )
    assert "test_control_jtagdataregister" in out.main_source
    assert ("assign test_control_jtagdataregister = 1'd0;"
            in out.main_source), out.main_source


def test_the_tap_does_not_keep_a_second_instruction_latch():
    """``ASICJTAGTAP`` commits the instruction itself, on the falling edge.

    ``TapInstructionRegister`` therefore runs with ``latch_update=False``: its
    own ``update`` input would have no driver, and an undriven net is a
    synthesis-check error.  The shift register is unchanged -- Capture-IR still
    loads ``...01`` and Update-IR still commits through ``active_ir``.
    """
    pads = Record([
        ("tck", 1), ("tms", 1), ("tdi", 1), ("trst_n", 1),
        ("tdo", 1), ("tdo_oe", 1),
    ])
    tap = ASICJTAGTAP(pads)
    assert tap.ir.latch_update is False
    assert tap.ir.update is None
    assert tap.ir.instruction is None

    # the optional latch still works for a caller that wants it
    latched = TapInstructionRegister(4)
    assert latched.latch_update is True
    assert latched.update is not None
    assert latched.instruction is not None

    out = verilog.convert(
        tap,
        ios={pads.tck, pads.tms, pads.tdi, pads.trst_n, pads.tdo, pads.tdo_oe},
        special_overrides=asic_special_overrides,
        name="tap_ir_probe",
    )
    assert "tapinstructionregister_update" not in out.main_source
    assert "tapinstructionregister_instruction" not in out.main_source


def test_the_jtag_bone_ties_off_the_optional_bus_and_stream_signals():
    """Nothing may be read without a driver on the JTAG bone.

    ``Stream2Wishbone`` issues single classic transfers and never asserts
    ``cti``/``bte``, and the JTAG byte stream is not packet framed, so
    ``first`` is not driven either.  ``tests/test_vexriscv_dft_soc.py`` checks
    the elaborated SoC for the drivers; this test checks the intent at the
    source, because a tie-off added in the wrong place silently does nothing.
    """
    source = (ROOT / "litex_tapeout/ip/asic_jtag.py").read_text(encoding="utf-8")
    for name in ("bone.wishbone.cti.eq(0)", "bone.wishbone.bte.eq(0)",
                 "phy.sink.first.eq(0)", "rx_cdc.sink.first.eq(0)",
                 "rx_cdc.sink.last.eq(0)"):
        assert name in source, name

def test_a_nested_tap_shares_the_parent_tck_domain():
    """The TAP must not create a second rising-edge TCK domain when nested.

    ``add_asic_jtagbone`` no longer uses this direction: the TAP owns the
    domain and the PHY sets ``create_jtag_domain=False``.  This test keeps the
    backward-compatible parent-PHY case covered for standalone use: the parent
    owns the rising-edge domain and the TAP's rising-edge logic resolves
    against it.  The negedge domain stays local to the TAP.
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


def test_jtag_phy_reuses_a_tap_owned_tck_domain():
    pads = Record([
        ("tck", 1), ("tms", 1), ("tdi", 1), ("trst_n", 1),
        ("tdo", 1), ("tdo_oe", 1),
    ])
    tap = ASICJTAGTAP(pads, own_jtag_domain=True)
    endpoint = tap.add_endpoint(IR_LITEX_STREAM)
    phy = JTAGPHY(
        jtag=endpoint, data_width=8, clock_domain="jtag",
        create_jtag_domain=False)
    tap.submodules.phy = phy
    out = verilog.convert(
        tap,
        ios={pads.tck, pads.tms, pads.tdi, pads.trst_n, pads.tdo, pads.tdo_oe},
        special_overrides=asic_special_overrides,
        name="tap_owned_phy",
    )
    source = out.main_source
    assert source.count("assign jtag_clk = ") == 1
    assert "jtag_phy_jtag_clk" not in source
    assert "assign jtag_neg_clk" in source
    assert "litex_tapeout_reset_sync" in source


def _pads_without_optional_output_enable():
    return Record([
        ("tck", 1), ("tms", 1), ("tdi", 1), ("trst_n", 1), ("tdo", 1),
    ])


def _convert_tap(tap, pads, name):
    ios = {pads.tck, pads.tms, pads.tdi, pads.trst_n, pads.tdo}
    if hasattr(pads, "tdo_oe"):
        ios.add(pads.tdo_oe)
    else:
        ios.add(tap.tdo_oe)
    return verilog.convert(
        tap, ios=ios,
        special_overrides=asic_special_overrides,
        name=name,
    ).main_source


def test_dr_router_rejects_builtin_and_reserved_opcodes():
    pads = Record([
        ("tck", 1), ("tms", 1), ("tdi", 1), ("trst_n", 1),
        ("tdo", 1), ("tdo_oe", 1),
    ])
    tap = ASICJTAGTAP(pads)

    for opcode in (IR_IDCODE, IR_TEST_CONTROL, IR_TEST_CONTROL_STATUS,
                   IR_MBIST_STATUS, IR_EXTEST, IR_SAMPLE_PRELOAD, IR_BYPASS,
                   IR_MBIST_CONTROL, IR_ANALOG_TEST, IR_SCAN_CONFIG,
                   IR_INTERNAL_SCAN, IR_DTMCS, IR_DMI):
        with pytest.raises(ValueError):
            tap.add_endpoint(opcode)
    for opcode in (-1, 0x20, 1 << 8):
        with pytest.raises(ValueError):
            tap.add_endpoint(opcode)

    endpoint = tap.add_endpoint(IR_LITEX_STREAM)
    assert endpoint.opcode == IR_LITEX_STREAM
    assert tap.dr_registry[IR_LITEX_STREAM]["endpoint"] is endpoint
    with pytest.raises(ValueError):
        tap.add_endpoint(IR_LITEX_STREAM)


def test_boundary_register_is_registered_once_for_extest_and_sample():
    pads = Record([
        ("tck", 1), ("tms", 1), ("tdi", 1), ("trst_n", 1),
        ("tdo", 1), ("tdo_oe", 1),
    ])
    boundary = ClockDomainsRenamer("jtag")(JtagDataRegister(8))
    tap = ASICJTAGTAP(pads, boundary_register=boundary)

    assert tap.dr_registry[IR_EXTEST]["endpoint"] is boundary
    assert tap.dr_registry[IR_SAMPLE_PRELOAD]["endpoint"] is boundary
    assert tap.dr_registry[IR_EXTEST]["width"] == 8
    assert tap.dr_registry[IR_SAMPLE_PRELOAD]["width"] == 8

    source = _convert_tap(tap, pads, "boundary_probe")
    capture_lines = [line for line in source.splitlines()
                     if "assign jtagdataregister_capture" in line]
    assert len(capture_lines) == 1
    assert "tap_dr_select_0" in capture_lines[0]
    assert "tap_dr_select_4" in capture_lines[0]


def test_public_register_dr_supports_aliases():
    pads = Record([
        ("tck", 1), ("tms", 1), ("tdi", 1), ("trst_n", 1),
        ("tdo", 1), ("tdo_oe", 1),
    ])
    tap = ASICJTAGTAP(pads)
    boundary = ClockDomainsRenamer("jtag")(JtagDataRegister(8))
    binding = tap.register_dr((0x0a, 0x0b), boundary, width=8,
                              name="aliased")
    tap.submodules += boundary

    assert binding["endpoint"] is boundary
    assert binding["width"] == 8
    assert tap.dr_registry[0x0a]["endpoint"] is boundary
    assert tap.dr_registry[0x0b]["endpoint"] is boundary
    assert tap.dr_selects[0x0a] is not tap.dr_selects[0x0b]

    source = _convert_tap(tap, pads, "alias_probe")
    capture_lines = [line for line in source.splitlines()
                     if line.strip().startswith("assign jtagdataregister_capture")]
    assert len(capture_lines) == 1
    assert "tap_dr_select_10" in capture_lines[0]
    assert "tap_dr_select_11" in capture_lines[0]


def test_unimplemented_register_opcodes_resolve_to_bypass():
    pads = Record([
        ("tck", 1), ("tms", 1), ("tdi", 1), ("trst_n", 1),
        ("tdo", 1), ("tdo_oe", 1),
    ])
    tap = ASICJTAGTAP(pads)

    for opcode in (IR_MBIST_CONTROL, IR_ANALOG_TEST, IR_SCAN_CONFIG,
                   IR_INTERNAL_SCAN, IR_DTMCS, IR_DMI):
        assert opcode not in tap.dr_registry
        assert opcode not in tap.dr_selects

    source = _convert_tap(tap, pads, "bypass_probe")
    # BYPASS is the unconditional default; only registered opcodes clear it.
    assert "tap_bypass_select = 1'd1" in source
    assert "tap_dr_tdo = bypass_tdo" in source
    assert "mbist_control_jtagdataregister" not in source
    assert "analog_test_jtagdataregister" not in source
    assert "scan_config_jtagdataregister" not in source


def test_external_endpoints_are_gated_and_dr_select_is_one_hot():
    pads = Record([
        ("tck", 1), ("tms", 1), ("tdi", 1), ("trst_n", 1),
        ("tdo", 1), ("tdo_oe", 1),
    ])
    tap = ASICJTAGTAP(pads)
    endpoint_a = tap.add_endpoint(0x0a, name="endpoint_a")
    endpoint_b = tap.add_endpoint(0x0b, name="endpoint_b")

    assert endpoint_a.capture is not None
    assert endpoint_b.capture is not None
    assert tap.dr_selects[0x0a] is not tap.dr_selects[0x0b]
    assert len(tap.dr_registry) == 6  # IDCODE, TEST_CONTROL, MBIST_STATUS, TEST_CONTROL_STATUS + two

    out = verilog.convert(
        tap, ios={pads.tck, pads.tms, pads.tdi, pads.trst_n, pads.tdo, pads.tdo_oe},
        special_overrides=asic_special_overrides, name="endpoint_probe")
    source = out.main_source
    for endpoint, opcode in ((endpoint_a, 0x0a), (endpoint_b, 0x0b)):
        select = out.ns.get_name(tap.dr_selects[opcode])
        for stroke in ("capture", "shift", "update"):
            target = out.ns.get_name(getattr(endpoint, stroke))
            state = out.ns.get_name(getattr(tap.tap, stroke.upper() + "_DR"))
            assert f"assign {target} = ({state} & {select});" in source

    # The one-hot check covers every registered select and the BYPASS default.
    onehot_lines = [line for line in source.splitlines()
                    if "tap_dr_select_onehot = " in line]
    assert onehot_lines
    final_onehot = onehot_lines[-1]
    for code in tap.dr_selects:
        assert f"tap_dr_select_{code}" in final_onehot
    assert "tap_bypass_select" in final_onehot


@pytest.mark.parametrize("endpoint_count", [1, 2])
def test_endpoint_reset_alias_does_not_create_a_combinatorial_cycle(endpoint_count):
    pads = Record([
        ("tck", 1), ("tms", 1), ("tdi", 1), ("trst_n", 1),
        ("tdo", 1), ("tdo_oe", 1),
    ])
    tap = ASICJTAGTAP(pads)
    for opcode in range(0x0a, 0x0a + endpoint_count):
        endpoint = tap.add_endpoint(opcode)
        assert endpoint.reset is tap.tap.TEST_LOGIC_RESET
        tap.comb += endpoint.tdo.eq(0)
    verilog.convert(
        tap, ios={pads.tck, pads.tms, pads.tdi, pads.trst_n, pads.tdo, pads.tdo_oe},
        special_overrides=asic_special_overrides, comb_cycle_policy="error",
        name="endpoint_reset_probe")


def test_raw_tap_clock_progress_reset_and_endpoint_isolation(tmp_path):
    if not shutil.which("iverilog") or not shutil.which("vvp"):
        pytest.skip("Icarus Verilog is required")
    pads = Record([
        ("tck", 1), ("tms", 1), ("tdi", 1), ("trst_n", 1),
        ("tdo", 1), ("tdo_oe", 1),
    ])

    class Probe(JtagDataRegister):
        def __init__(self, value):
            super().__init__(8, capture_value=Constant(value, 8))
            self.reset = Signal()
            self.captures = Signal(8)
            self.shifts = Signal(8)
            self.updates = Signal(8)
            self.sync += If(self.reset,
                self.captures.eq(0), self.shifts.eq(0), self.updates.eq(0),
            ).Else(
                If(self.capture, self.captures.eq(self.captures + 1)),
                If(self.shift, self.shifts.eq(self.shifts + 1)),
                If(self.update, self.updates.eq(self.updates + 1)),
            )

    tap = ASICJTAGTAP(pads)
    alias = tap.add_endpoint(IR_LITEX_STREAM)
    tap.comb += alias.tdo.eq(0)
    a = ClockDomainsRenamer("jtag")(Probe(0xa5))
    b = ClockDomainsRenamer("jtag")(Probe(0x3c))
    tap.submodules.probe_a = a
    tap.submodules.probe_b = b
    tap.register_dr(0x0a, a)
    tap.register_dr(0x0b, b)
    out = verilog.convert(
        tap, ios={pads.tck, pads.tms, pads.tdi, pads.trst_n, pads.tdo, pads.tdo_oe},
        special_overrides=asic_special_overrides, regs_init=False, name="tap_raw")
    (tmp_path / "tap.v").write_text(out.main_source + _RESET_SYNC_MODULE)
    name = out.ns.get_name
    (tmp_path / "tb.v").write_text(f"""
`timescale 1ns/1ps
module tb;
  reg tck = 0, tms = 1, tdi = 0, trst_n = 0;
  wire tdo, tdo_oe;
  reg [31:0] value;
  tap_raw dut (
    .{name(pads.tck)}(tck), .{name(pads.tms)}(tms),
    .{name(pads.tdi)}(tdi), .{name(pads.trst_n)}(trst_n),
    .{name(pads.tdo)}(tdo), .{name(pads.tdo_oe)}(tdo_oe)
  );
  task step(input mode, input data);
    begin
      tms = mode; tdi = data;
      #5 tck = 1;
      #5 tck = 0;
      #1;
    end
  endtask
  task instruction(input [4:0] opcode);
    reg [4:0] previous_ir;
    integer bit_index;
    begin
      previous_ir = dut.{name(tap.active_ir)};
      step(1, 0); step(1, 0); step(0, 0); step(0, 0);
      if (tdo !== 1'b1) $fatal(1, "Capture-IR bit zero");
      for (bit_index = 0; bit_index < 5; bit_index = bit_index + 1) begin
        if (bit_index == 1 && tdo !== 1'b0) $fatal(1, "Capture-IR bit one");
        step(bit_index == 4, opcode[bit_index]);
        if (dut.{name(tap.active_ir)} !== previous_ir) $fatal(1, "Early IR commit");
      end
      tms = 1;
      #5 tck = 1;
      #1;
      if (dut.{name(tap.active_ir)} !== previous_ir) $fatal(1, "IR committed on rising edge");
      #4 tck = 0;
      #1;
      if (dut.{name(tap.active_ir)} !== opcode) $fatal(1, "Missing falling-edge IR commit");
      step(0, 0);
    end
  endtask
  task data_register(input integer width, input [31:0] data, output [31:0] result);
    integer bit_index;
    begin
      result = 0;
      step(1, 0); step(0, 0); step(0, 0);
      for (bit_index = 0; bit_index < width; bit_index = bit_index + 1) begin
        if (tdo_oe !== 1'b1) $fatal(1, "Missing shift output enable");
        result[bit_index] = tdo;
        step(bit_index == width - 1, data[bit_index]);
      end
      step(1, 0); step(0, 0);
      if (tdo_oe !== 1'b0) $fatal(1, "Output enabled outside shift");
    end
  endtask
  initial begin
    repeat (4) step(1, 0);
    trst_n = 1;
    repeat (6) step(1, 0);
    if (dut.{name(a.reset)} !== 1 || dut.{name(b.reset)} !== 1)
      $fatal(1, "Independent endpoint reset not asserted");
    step(0, 0);
    if (dut.{name(a.reset)} !== 0 || dut.{name(b.reset)} !== 0)
      $fatal(1, "Independent endpoint reset not released");
    data_register(32, 0, value);
    if (value !== 32'h{DEFAULT_IDCODE:08x}) $fatal(1, "IDCODE mismatch");
    instruction(5'h0a);
    data_register(8, 32'h69, value);
    if (value !== 32'ha5 || dut.{name(a.update_value)} !== 8'h69)
      $fatal(1, "Endpoint A payload");
    if (dut.{name(a.captures)} !== 1 || dut.{name(a.shifts)} !== 8 || dut.{name(a.updates)} !== 1)
      $fatal(1, "Endpoint A strokes");
    if (dut.{name(b.captures)} !== 0 || dut.{name(b.shifts)} !== 0 || dut.{name(b.updates)} !== 0)
      $fatal(1, "Endpoint B changed during A scan");
    instruction(5'h0b);
    data_register(8, 32'h96, value);
    if (value !== 32'h3c || dut.{name(b.update_value)} !== 8'h96)
      $fatal(1, "Endpoint B payload");
    if (dut.{name(b.captures)} !== 1 || dut.{name(b.shifts)} !== 8 || dut.{name(b.updates)} !== 1)
      $fatal(1, "Endpoint B strokes");
    if (dut.{name(a.captures)} !== 1 || dut.{name(a.shifts)} !== 8 || dut.{name(a.updates)} !== 1)
      $fatal(1, "Endpoint A changed during B scan");
    instruction(5'h1f);
    data_register(2, 1, value);
    if (value !== 2) $fatal(1, "BYPASS mismatch");
    step(1, 0); step(0, 0); step(0, 0);
    repeat (5) step(1, 0);
    if (dut.{name(a.reset)} !== 1 || dut.{name(b.reset)} !== 1)
      $fatal(1, "Five-TMS recovery");
    step(0, 0);
    step(1, 0); step(0, 0); step(0, 0);
    if (tdo_oe !== 1) $fatal(1, "No active shift before TRST");
    trst_n = 0;
    #1;
    if (tdo !== 0 || tdo_oe !== 0) $fatal(1, "Stopped-clock TRST pad safety");
    repeat (4) step(1, 0);
    trst_n = 1;
    repeat (6) step(1, 0);
    step(0, 0);
    data_register(32, 0, value);
    if (value !== 32'h{DEFAULT_IDCODE:08x}) $fatal(1, "IDCODE after TRST");
    $display("TAP_RAW_PASS");
    $finish;
  end
  initial begin
    #20000;
    $fatal(1, "TAP simulated-time timeout");
  end
endmodule
""")
    result = subprocess.run(
        ["iverilog", "-g2012", "-s", "tb", "-o", "tap.vvp", "tb.v", "tap.v"],
        cwd=tmp_path, text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    result = subprocess.run(
        ["vvp", "-n", "tap.vvp"], cwd=tmp_path,
        text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "TAP_RAW_PASS" in result.stdout


def test_trst_is_required_for_the_first_asic_tap_version():
    pads = Record([
        ("tck", 1), ("tms", 1), ("tdi", 1), ("tdo", 1),
    ])
    with pytest.raises(ValueError, match="trst_n"):
        ASICJTAGTAP(pads)


def test_tdo_oe_is_driven_once_when_the_pad_has_no_output_enable():
    pads = _pads_without_optional_output_enable()
    tap = ASICJTAGTAP(pads)
    tap.add_endpoint(IR_LITEX_STREAM)
    source = _convert_tap(tap, pads, "no_oe_probe")
    assert source.count("assign tap_tdo_oe") == 1


def test_five_tms_high_reaches_test_logic_reset():
    """The FSM contract behind the mandatory TRST decision.

    Five TCK edges with TMS high must reach Test-Logic-Reset.  This does not
    prove arbitrary ASIC power-up state without TRST; it is the state-machine
    half of that proof, while TRST_N stays mandatory in the first revision.
    """

    tms = Signal()
    dut = JTAGTAPFSM(tms)

    def bench():
        yield tms.eq(1)
        for _ in range(5):
            yield
        assert (yield dut.TEST_LOGIC_RESET) == 1

    run_simulation(dut, bench(), clocks={"sys": 10})


def test_the_negedge_tck_net_is_kept_for_the_generated_clock():
    """The SDC constrains the falling-edge domain with
    ``create_generated_clock ... [get_nets {jtag_neg_clk}]``.  Synthesis renames
    the inverter output, and when it did, that constraint bound to nothing and
    the TDO output path was silently unconstrained."""

    pads = Record([
        ("tck", 1), ("tms", 1), ("tdi", 1), ("trst_n", 1),
        ("tdo", 1), ("tdo_oe", 1),
    ])
    tap = ASICJTAGTAP(pads, idcode=make_idcode(part_number=0x42,
                                               manufacturer=0x7ff,
                                               version=0x1))
    out = verilog.convert(
        tap,
        ios={pads.tck, pads.tms, pads.tdi, pads.trst_n, pads.tdo, pads.tdo_oe},
        special_overrides=asic_special_overrides,
        attr_translate=ASIC_ATTR_TRANSLATE,
        name="tap_probe",
    )
    source = out.main_source
    assert re.search(r'\(\*[^)]*keep[^)]*\)[\s\n]*wire\s+jtag_neg_clk;', source), \
        "jtag_neg_clk must carry keep, or the generated clock binds to nothing"


def test_the_litex_jtag_patch_file_stays_in_sync_with_the_submodule():
    """``deps/litex`` is upstream read-only; the ``create_jtag_domain`` patch
    lives in ``patches/litex-jtag-domain.patch`` and the submodule working
    tree carries it uncommitted.  This test pins both ends: the patch file
    must apply cleanly (with ``git apply --check`` in reverse-forward form)
    and the working tree must actually contain the patch, so neither half
    can silently drift or get lost."""

    patch = ROOT / "patches" / "litex-jtag-domain.patch"
    assert patch.is_file(), "patches/litex-jtag-domain.patch is missing"
    litex_dir = ROOT / "deps" / "litex"
    jtag_py = litex_dir / "litex" / "soc" / "cores" / "jtag.py"
    if not jtag_py.is_file():
        pytest.skip("deps/litex submodule is not checked out")
    text = jtag_py.read_text(encoding="utf-8")
    assert "create_jtag_domain" in text, (
        "deps/litex working tree lost the JTAG patch — reapply with "
        "`cd deps/litex && git apply ../../patches/litex-jtag-domain.patch`")
    if shutil.which("git") is None:
        pytest.skip("git is not available")
    # Reverse-check proves the working tree matches the patch content exactly:
    # `git apply --reverse --check` succeeds only if the patch is applied.
    result = subprocess.run(
        ["git", "apply", "--reverse", "--check",
         str(patch.resolve())],
        cwd=litex_dir, capture_output=True, text=True)
    assert result.returncode == 0, (
        "deps/litex working tree drifted from patches/litex-jtag-domain.patch: "
        + result.stderr.strip())
