"""The scan/ATPG chain: order, and measurements read from real artefacts.

The failure this file guards against is a chain that runs to completion and
proves nothing.  Run ``scan_replace`` on a netlist that has not been technology
mapped and it replaces zero cells without a word; ``sdff_cut`` then writes a
"cutaway" netlist that still contains the flops.  So the tests check the stage
order in the generated script, and that ``measure()`` reports zero replacements
and leftover sequential cells as facts rather than as silence.
"""

from litex_tapeout.flow import dft, scan_chain

MAPPED = """\
module top(clk, d, q);
  input clk; input d; output q;
  wire n1;
  sg13cmos5l_dfrbpq_1 _0_ (.CLK(clk), .D(n1), .Q(q), .RESET_B(1'h1));
  sg13cmos5l_dfrbpq_1 _1_ (.CLK(clk), .D(d), .Q(n1), .RESET_B(1'h1));
  sg13cmos5l_and2_1 _2_ (.A(d), .B(q), .Y(n2));
  \\$dffe  #(.WIDTH(1)) _3_ (.CLK(clk), .D(n2), .Q(n3), .EN(1'h1));
endmodule
"""

SCANNED = """\
module top(clk, d, q);
  sg13cmos5l_sdfrbpq_1 _0_ (.CLK(clk), .D(n1), .Q(q), .RESET_B(1'h1),
                           .SCD(1'h0), .SCE(1'h0));
  sg13cmos5l_sdfrbpq_1 _1_ (.CLK(clk), .D(d), .Q(n1), .RESET_B(1'h1),
                           .SCD(1'h0), .SCE(1'h0));
endmodule
"""

CUTAWAY = """\
module top(d, q, _00001_, _00002_, u_ram_A_DOUT);
  input d;
  input _00001_;
  input [31:0] u_ram_A_DOUT;
  output q;
  output _00002_;
  sg13cmos5l_and2_1 _2_ (.A(d), .B(q), .Y(n2));
endmodule
"""


def _write(directory, **files):
    for key, text in files.items():
        (directory / scan_chain.ARTIFACTS[key]).write_text(text, encoding="utf-8")
    return directory


# -- the script ---------------------------------------------------------------

STANDIN = dict(liberty="/pdk/cells.lib", mapping="/tmp/scan_mapping.json",
               sources=["soc.v"])


def test_the_stages_are_ordered_by_their_dependency():
    script = scan_chain.chain_script("soc.v", "/pdk/cells.lib",
                                     "/tmp/scan_mapping.json", "/tmp/dft")
    map_at = script.index("synth -top")
    scan_at = script.index("scan_replace -json_mapping")
    cut_at = script.index("sdff_cut -json_mapping")
    # scan_replace matches cell type names, so mapping must come first, and a
    # flop that is not yet scannable cannot be cut
    assert map_at < scan_at < cut_at
    assert script.index("write_verilog") < scan_at


def test_mapping_names_both_liberty_passes():
    """``synth`` alone leaves both halves unmapped: no gates, no flop cells."""

    script = scan_chain.chain_script("soc.v", "/pdk/cells.lib", "/tmp/m.json",
                                     "/tmp/dft")
    assert "abc -liberty /pdk/cells.lib" in script
    assert "dfflibmap -liberty /pdk/cells.lib" in script
    # and the enable-flop muxes dfflibmap introduces are mapped too, after it
    assert script.index("dfflibmap -liberty") < script.rindex("abc -liberty")


def test_every_macro_of_the_soc_is_named_on_the_cut_command():
    script = scan_chain.chain_script("soc.v", "/pdk/cells.lib", "/tmp/m.json",
                                     "/tmp/dft", macros=("u_ram", "u_rom"))
    cut = [line for line in script.splitlines() if line.startswith("sdff_cut")][0]
    assert "-macro u_ram" in cut and "-macro u_rom" in cut
    # accepted and ignored by the pass, but they must still be passed
    assert "-test_mode test_mode" in cut and "-clock sys_clk" in cut


def test_the_command_writes_the_artefacts_measure_reads():
    cmd = scan_chain.command("/tmp/dft", **STANDIN)
    for key in ("mapped", "scanned", "cutaway", "bench", "test_vectors"):
        assert str(scan_chain.ARTIFACTS[key]) in cmd
    assert "nl2bench" in cmd and "quaigh atpg" in cmd
    # the plugin cannot be found by name; the shell exports its path
    assert 'yosys -m "$DIFETTO_PLUGIN"' in cmd


# -- the measurements ---------------------------------------------------------

def test_a_flop_that_was_not_replaced_is_visible(tmp_path):
    _write(tmp_path, mapped=MAPPED, scanned=SCANNED.replace("sdfrbpq", "dfrbpq"))
    measured = scan_chain.measure(tmp_path)
    assert measured["mapped_flops"] == 2
    assert measured["scan_flops"] == 0


def test_replaced_flops_are_counted(tmp_path):
    _write(tmp_path, mapped=MAPPED, scanned=SCANNED)
    measured = scan_chain.measure(tmp_path)
    assert measured["scan_flops"] == 2
    # and the unmapped flop of the mapped netlist is reported, not swallowed
    assert measured["mapped_flops_unmapped"] == 1


def test_a_cutaway_netlist_with_flops_left_is_not_combinational(tmp_path):
    _write(tmp_path, cutaway=CUTAWAY)
    measured = scan_chain.measure(tmp_path)
    assert measured["cutaway_inputs"] == 3
    assert measured["cutaway_outputs"] == 2
    assert measured["cutaway_sequential_cells"] == 0
    assert scan_chain.sequential_cells(CUTAWAY) == {}

    with_flop = CUTAWAY.replace(
        "  sg13cmos5l_and2_1",
        "  sg13cmos5l_sdfrbpq_1 _9_ (.CLK(clk));\n  sg13cmos5l_and2_1")
    assert scan_chain.sequential_cells(with_flop) == {"sg13cmos5l_sdfrbpq_1": 1}


def test_nothing_measured_means_nothing_reported(tmp_path):
    measured = scan_chain.measure(tmp_path)
    for key in ("mapped_flops", "scan_flops", "cutaway_inputs", "atpg_fault_coverage",
                "test_vectors", "cutaway_sequential_cells"):
        assert measured[key] is None
    assert not any(measured["artifacts"].values())


def test_coverage_is_read_from_the_atpg_log_only(tmp_path):
    assert scan_chain.atpg_coverage(None) is None
    assert scan_chain.atpg_coverage("atpg: no faults") is None
    (tmp_path / scan_chain.ARTIFACTS["atpg_log"]).write_text(
        "info: 1412 faults\ncollapsed to 812\n62.5% coverage (508/812)\n",
        encoding="utf-8")
    assert scan_chain.measure(tmp_path)["atpg_fault_coverage"] == 62.5


def test_the_reported_coverage_is_the_final_one(tmp_path):
    """quaigh prints a random-pattern milestone before the compressed result."""

    (tmp_path / scan_chain.ARTIFACTS["atpg_log"]).write_text(
        "Generated 384 random patterns, detecting 41864/47998 faults "
        "(87.22% coverage)\n"
        "Kept 1882 patterns, detecting 47641/47998 faults (99.26% coverage)\n",
        encoding="utf-8")
    assert scan_chain.measure(tmp_path)["atpg_fault_coverage"] == 99.26


def test_the_mapping_is_the_generated_one(tmp_path):
    """The chain must use a mapping validated against the library, not a guess."""

    mapping = dft.scan_mapping(
        {"sg13cmos5l_dfrbpq_1", "sg13cmos5l_sdfrbpq_1", "sg13cmos5l_and2_1"},
        "sg13cmos5l_stdcell")
    path = mapping.write(tmp_path / "scan_mapping.json")
    script = scan_chain.chain_script("soc.v", "/pdk/cells.lib", path, tmp_path)
    assert f"-json_mapping {path}" in script
    assert "sg13cmos5l_dfrbpq_1" in path.read_text(encoding="utf-8")


def test_a_dump_can_be_read_back(tmp_path):
    measurement = scan_chain.measure(tmp_path)
    path = scan_chain.dump(measurement, tmp_path / "measurement.json")
    import json

    assert json.loads(path.read_text(encoding="utf-8"))["scan_flops"] is None
