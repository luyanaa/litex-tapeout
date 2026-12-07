import pytest

from litex_tapeout.flow.test_access_idle import idle_cutaway


CUT = """\
module top (input wire clk, output wire y);
  wire n1;
  sg13cmos5l_dfrbpq_1 _1_ (
    .CLK(clk),
    .D(y),
    .Q(n1),
    .RESET_B(1'h1)
  );
  sg13cmos5l_and2_1 _2_ (.A(n1), .B(clk), .X(y));
endmodule
"""


def test_ties_non_scan_flop_and_keeps_the_interface():
    transformed, tied = idle_cutaway(CUT)
    assert tied == ["n1"]
    assert "sg13cmos5l_dfrbpq_1" not in transformed
    assert "  assign n1 = 1'b0;" in transformed
    assert "module top (input wire clk, output wire y);" in transformed
    assert "sg13cmos5l_and2_1 _2_" in transformed


def test_rejects_a_cutaway_without_the_expected_cells():
    with pytest.raises(ValueError):
        idle_cutaway(CUT.replace("sg13cmos5l_dfrbpq_1", "sg13cmos5l_sdfrbpq_1"))


def test_rejects_a_q_net_that_is_a_module_port():
    with pytest.raises(ValueError):
        idle_cutaway(CUT.replace("  wire n1;", "  output wire n1;"))


def test_can_tie_a_non_default_cell_type():
    transformed, tied = idle_cutaway(
        CUT.replace("sg13cmos5l_dfrbpq_1", "sg13cmos5l_dfrspq_1"),
        cells=("sg13cmos5l_dfrspq_1",),
        value=1,
    )
    assert tied == ["n1"]
    assert "  assign n1 = 1'b1;" in transformed
