"""The scan/ATPG chain: step order, and measurements read from real artefacts.

The failure this file guards against is a chain that runs to completion and
proves nothing.  Two measured examples, both silent in the tools:

* run ``scan_replace`` on a netlist that has not been technology mapped and it
  replaces zero cells without a word, then ``sdff_cut`` writes a "cutaway" that
  still contains the flops;
* write a chain file that omits a flop and every consumer of it is happy -- the
  flop is simply never shifted, and nothing downstream can tell.

So the tests check the step order in the generated commands, and that
``measure()``/``chain_report()`` report zero replacements, leftover sequential
cells and incomplete chains as facts rather than as silence.
"""

import json

from litex_tapeout.flow import dft, scan_chain

MAPPED = """\
module top(clk, d, q);
  input clk;
  input d;
  output q;
  wire n1;
  sg13cmos5l_dfrbpq_1 _0_ (.CLK(clk), .D(n1), .Q(q), .RESET_B(1'h1));
  sg13cmos5l_dfrbpq_1 _1_ (.CLK(clk), .D(d), .Q(n1), .RESET_B(1'h1));
  sg13cmos5l_and2_1 _2_ (.A(d), .B(q), .Y(n2));
  \\$dffe  #(.WIDTH(1)) _3_ (.CLK(clk), .D(n2), .Q(n3), .EN(1'h1));
endmodule
"""

SCANNED = """\
module top(scan_in, scan_out, scan_enable, clk, d, q);
  input scan_in;
  output scan_out;
  input scan_enable;
  input clk;
  input d;
  output q;
  sg13cmos5l_sdfrbpq_1 _0_ (.CLK(clk), .D(n1), .Q(q), .RESET_B(1'h1),
                           .SCD(scan_in), .SCE(scan_enable));
  sg13cmos5l_sdfrbpq_1 _1_ (.CLK(clk), .D(d), .Q(n1), .RESET_B(1'h1),
                           .SCD(q), .SCE(scan_enable));
endmodule
"""

NO_PORTS = """\
module top(clk, d, q);
  input clk;
  input d;
  output q;
  sg13cmos5l_sdfrbpq_1 _0_ (.CLK(clk), .D(d), .Q(q), .RESET_B(1'h1));
endmodule
"""

CHAIN_YML = """\
- name: chain_0
  partitions:
  - name: default
    scan_lists:
    - insts:
      - _0_
      - _1_
"""

CHAINED = """\
module top(scan_in, scan_out, scan_enable, clk, d, q);
  input scan_in;
  output scan_out;
  input scan_enable;
  input clk;
  input d;
  output q;
  sg13cmos5l_sdfrbpq_1 _0_ (
    .CLK(clk),
    .D(n1),
    .Q(q),
    .RESET_B(1'h1),
    .SCD(scan_in),
    .SCE(scan_enable)
  );
  sg13cmos5l_sdfrbpq_1 _1_ (
    .CLK(clk),
    .D(d),
    .Q(n1),
    .RESET_B(1'h1),
    .SCD(q),
    .SCE(scan_enable)
  );
  assign scan_out = n1;
endmodule
"""

# A boundary-scan netlist before the stitch step: `boundary_scan` leaves the
# `_difetto_ibsr` module definition in the file, so the store flop is named
# `\rising.bits[0]._store_` *inside a definition*.  The chain names the
# flattened instance, `din.ibsr.rising.bits[0]._store_`.  Comparing the two
# name spaces directly reports a complete chain as incomplete.
HIERARCHICAL_SCANNED = r"""\
module ibsr_module (CLK, TEST, D, Q);
  input CLK;
  input TEST;
  input [0:0] D;
  output [0:0] Q;
  sg13cmos5l_sdfrbpq_1 \rising.bits[0]._store_ (
    .CLK(CLK),
    .D(D),
    .Q(Q),
    .RESET_B(1'h1)
  );
endmodule

module top (clk, din, dout, scan_in, scan_out, scan_enable);
  input clk;
  input din;
  output dout;
  input scan_in;
  output scan_out;
  input scan_enable;
  sg13cmos5l_sdfrbpq_1 _0_ (
    .CLK(clk),
    .D(din),
    .Q(dout),
    .RESET_B(1'h1),
    .SCD(scan_in),
    .SCE(scan_enable)
  );
  ibsr_module \din.ibsr  (
    .CLK(clk),
    .TEST(1'h0),
    .D(din),
    .Q(resolved)
  );
endmodule
"""

HIERARCHICAL_CHAIN_YML = """\
- name: chain_0
  partitions:
  - name: default
    scan_lists:
    - insts:
      - _0_
      - din.ibsr.rising.bits[0]._store_
"""

HIERARCHICAL_CHAINED = r"""\
module top (clk, din, dout, scan_in, scan_out, scan_enable);
  input clk;
  input din;
  output dout;
  input scan_in;
  output scan_out;
  input scan_enable;
  sg13cmos5l_sdfrbpq_1 _0_ (
    .CLK(clk),
    .D(din),
    .Q(dout),
    .RESET_B(1'h1),
    .SCD(scan_in),
    .SCE(scan_enable)
  );
  sg13cmos5l_sdfrbpq_1 \din.ibsr.rising.bits[0]._store_ (
    .CLK(clk),
    .D(din),
    .Q(n2),
    .RESET_B(1'h1),
    .SCD(dout),
    .SCE(scan_enable)
  );
  assign scan_out = n2;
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


# -- the steps ----------------------------------------------------------------

def test_the_stages_are_ordered_by_their_dependency():
    script = scan_chain.chain_script("soc.v", "/pdk/cells.lib",
                                     "/tmp/scan_mapping.json", "/tmp/dft")
    map_at = script.index("synth -top")
    ports_at = script.index("# --- ports")
    scan_at = script.index("scan_replace -json_mapping")
    stitch_at = script.index("# --- stitch")
    cut_at = script.index("sdff_cut -json_mapping")
    # mapping before scan (name substitution), ports before stitching (a chain
    # has to enter and leave somewhere), and the cut last
    assert map_at < ports_at < scan_at < stitch_at < cut_at


def test_the_netlist_boundaries_between_the_yosys_calls():
    parts = scan_chain.scripts("soc.v", "/pdk/cells.lib", "/tmp/m.json", "/tmp/dft")
    # synthesis reads the RTL and writes the mapped netlist
    assert "synth -top" in parts["map"]
    assert scan_chain.ARTIFACTS["mapped"] in parts["map"]
    # the scan pass reads what the port step wrote, not the mapped netlist
    assert scan_chain.ARTIFACTS["ported"] in parts["scan"]
    assert "scan_replace -json_mapping" in parts["scan"]
    # the cut reads the *chained* netlist and names both macros: `sdff_cut`
    # gives every flop it cuts a `.q`/`.d` port, and a clock the boundary-scan
    # registers live in a `keep_hierarchy` module leaves them as wires with no
    # port at all (16 ports instead of 8, measured on the small design)
    assert scan_chain.ARTIFACTS["chained"] in parts["cut"]
    assert "-macro u_ram" in parts["cut"] and "-macro u_rom" in parts["cut"]
    # and no step tries to do two things at once
    assert "sdff_cut" not in parts["scan"] and "scan_replace" not in parts["cut"]


def test_the_macro_models_are_read_in_every_phase():
    """A written netlist does not carry the macro's definition with it."""

    parts = scan_chain.scripts("soc.v", "/pdk/cells.lib", "/tmp/m.json", "/tmp/dft",
                               definitions=["sram_bb.v"])
    for name in ("map", "scan", "cut"):
        assert parts[name].startswith("read_verilog sram_bb.v"), name


def test_mapping_names_both_liberty_passes():
    """``synth`` alone leaves both halves unmapped: no gates, no flop cells."""

    parts = scan_chain.scripts("soc.v", "/pdk/cells.lib", "/tmp/m.json", "/tmp/dft")
    assert "abc -liberty /pdk/cells.lib" in parts["map"]
    assert "dfflibmap -liberty /pdk/cells.lib" in parts["map"]
    # and the enable-flop muxes dfflibmap introduces are mapped too, after it
    assert parts["map"].index("dfflibmap -liberty") < parts["map"].rindex(
        "abc -liberty")


def test_the_command_runs_every_step_and_writes_what_measure_reads(tmp_path):
    mapping = dft.ScanMapping(library="sg13cmos5l_stdcell",
                              mapping={"sg13cmos5l_dfrbpq_1":
                                       "sg13cmos5l_sdfrbpq_1"},
                              non_scannable=[], missing_scan_cells=[])
    cmd = scan_chain.command(
        "/tmp/dft", liberty="/pdk/cells.lib", sources=["soc.v"],
        mapping=mapping.write(tmp_path / "scan_mapping.json"))
    for key in ("mapped", "ported", "scanned", "chained", "chain_yml",
                "chain_report", "cutaway", "bench", "test_vectors"):
        assert str(scan_chain.ARTIFACTS[key]) in cmd
    # a chain that stops at the first failure, without fighting the heredocs
    assert cmd.startswith("set -e\n")
    # the plugin cannot be found by name; the shell exports its path
    assert 'yosys -m "$DIFETTO_PLUGIN"' in cmd
    order = [cmd.index(name) for name in ("ports.py", "scan.ys", "stitch.py",
                                          "nl2bench", "quaigh atpg")]
    assert order == sorted(order)


def test_the_two_python_steps_are_generated_not_checked_in():
    """Both are written into the run directory, so nothing drifts."""

    for programme in (scan_chain.port_programme(), scan_chain.stitch_programme()):
        assert "pyosys" in programme
        # `plugin -i difetto` resolves under the datadir compiled into yosys,
        # which cannot see the merged prefix this repository uses
        assert "plugin" not in programme.split('"""')[2]
    assert "add -{direction}" in scan_chain.port_programme()
    assert "setPort" in scan_chain.stitch_programme()


def test_the_chain_config_is_taken_from_the_mapping_file(tmp_path):
    mapping = dft.ScanMapping(library="sg13cmos5l_stdcell",
                              mapping={"sg13cmos5l_dfrbpq_1":
                                       "sg13cmos5l_sdfrbpq_1"},
                              non_scannable=[], missing_scan_cells=[])
    path = mapping.write(tmp_path / "scan_mapping.json")
    config = scan_chain.chain_config(path, top="vexriscv")
    assert config["top"] == "vexriscv"
    assert config["scan_cell_types"] == ["sg13cmos5l_sdfrbpq_1"]
    # pin names come from the mapping's `vars`, not from a constant here
    assert config["scan_pin_in"] == "SCD" and config["scan_pin_en"] == "SCE"
    assert set(config["scan_ports"]) == {"scan_in", "scan_out", "scan_enable"}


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


def test_the_chain_ports_are_read_from_the_netlist(tmp_path):
    _write(tmp_path, scanned=SCANNED)
    assert scan_chain.measure(tmp_path)["scan_ports"] == {
        "scan_enable": "input", "scan_in": "input", "scan_out": "output"}

    # a LiteX SoC keeps a requested input and drops an undriven output: a chain
    # with nowhere to leave is a gap, not a pass
    _write(tmp_path, scanned=NO_PORTS)
    assert scan_chain.measure(tmp_path)["scan_ports"] == {
        "scan_enable": None, "scan_in": None, "scan_out": None}


def test_a_cutaway_port_named_after_a_flop_is_counted(tmp_path):
    """``sdff_cut`` names its ports after the cell it cut: ``\\_1_.q``."""

    cutaway = CUTAWAY.replace(
        "  output _00002_;",
        "  output _00002_;\n  input \\_1_.d ;\n  output \\_1_.q ;")
    _write(tmp_path, cutaway=cutaway)
    measured = scan_chain.measure(tmp_path)
    assert measured["cutaway_inputs"] == 4
    assert measured["cutaway_outputs"] == 3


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
                "test_vectors", "cutaway_sequential_cells", "scan_chains",
                "scan_chain_flops", "scan_chain_complete", "scan_ports"):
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


# -- the chain file -----------------------------------------------------------

def test_the_chain_file_is_read_in_both_styles():
    assert scan_chain.chains(CHAIN_YML) == [["_0_", "_1_"]]
    flow = "- name: chain_0\n  partitions:\n  - name: default\n    scan_lists:\n" \
           "    - insts: [_7_, _8_]\n"
    assert scan_chain.chains(flow) == [["_7_", "_8_"]]
    assert scan_chain.chains("") == []


def test_a_complete_chain_says_so(tmp_path):
    _write(tmp_path, scanned=SCANNED, chain_yml=CHAIN_YML, chained=CHAINED)
    measured = scan_chain.measure(tmp_path)
    assert measured["scan_chains"] == 1
    assert measured["scan_chain_flops"] == 2
    assert measured["scan_chain_complete"] is True
    assert measured["scan_chain_connected"] is True


def test_a_chain_that_was_not_wired_is_not_a_pass(tmp_path):
    """The chain file can be perfect while the netlist is not wired at all."""

    # the scanned netlist chains correctly but ends on `q` instead of the sink
    _write(tmp_path, scanned=SCANNED, chain_yml=CHAIN_YML, chained=SCANNED)
    measured = scan_chain.measure(tmp_path)
    assert measured["scan_chain_complete"] is True
    assert measured["scan_chain_connected"] is False

    # a chain whose second cell takes a constant instead of the previous Q
    broken = CHAINED.replace(".SCD(q)", ".SCD(1'h0)")
    _write(tmp_path, chained=broken)
    assert scan_chain.measure(tmp_path)["scan_chain_connected"] is False


def test_an_unwired_scan_cell_on_a_short_chain():
    """One cell is a chain too: head, enable and sink still have to line up."""

    single = CHAIN_YML.replace("      - _1_\n", "")
    wiring = scan_chain.chain_connectivity(SCANNED, single)
    assert wiring["cells"] == 1
    assert wiring["head"] == "scan_in"
    # its Q goes to q, not to scan_out, so the sink is not reached
    assert wiring["sink"] is False


def test_a_flop_missing_from_the_chain_is_not_a_pass(tmp_path):
    _write(tmp_path, scanned=SCANNED,
           chain_yml=CHAIN_YML.replace("      - _1_\n", ""))
    measured = scan_chain.measure(tmp_path)
    assert measured["scan_chain_complete"] is False
    assert measured["scan_chain_missing"] == 1
    assert measured["scan_chain_flops"] == 1


def test_a_hierarchical_netlist_is_compared_by_its_flattened_names(tmp_path):
    """A boundary-scan module definition is not the instance the chain names."""

    _write(tmp_path, scanned=HIERARCHICAL_SCANNED,
           chain_yml=HIERARCHICAL_CHAIN_YML, chained=HIERARCHICAL_CHAINED)
    measured = scan_chain.measure(tmp_path)
    # the scanned file names the definition's `\rising.bits[0]._store_`; the
    # chain names the flattened `din.ibsr.rising.bits[0]._store_`, and both the
    # membership check and the flop count must use the flattened name
    assert measured["scan_flops"] == 2
    assert measured["scan_chain_flops"] == 2
    assert measured["scan_chain_complete"] is True
    assert measured["scan_chain_connected"] is True


def test_a_flop_missing_from_a_hierarchical_chain_is_still_caught(tmp_path):
    """The negative control for the flattened-name comparison."""

    missing = HIERARCHICAL_CHAIN_YML.replace(
        "      - din.ibsr.rising.bits[0]._store_\n", "")
    _write(tmp_path, scanned=HIERARCHICAL_SCANNED, chain_yml=missing,
           chained=HIERARCHICAL_CHAINED)
    measured = scan_chain.measure(tmp_path)
    assert measured["scan_chain_complete"] is False
    assert measured["scan_chain_missing"] == 1
    assert measured["scan_chain_flops"] == 1


def test_a_duplicate_or_stale_chain_entry_is_not_a_pass():
    duplicated = CHAIN_YML.replace("      - _1_\n", "      - _0_\n")
    report = scan_chain.chain_report(SCANNED, duplicated)
    assert report.duplicates == ("_0_",)
    assert report.missing == ("_1_",)
    assert not report.complete

    stale = CHAIN_YML + "      - _9_\n"
    assert scan_chain.chain_report(SCANNED, stale).unknown == ("_9_",)


def test_a_chain_that_is_not_checked_is_reported_as_unknown():
    report = scan_chain.chain_report(SCANNED, CHAIN_YML)
    # no chained netlist to look at, so connectivity is unknown -- not "fine"
    assert report.connected is None
    report = scan_chain.chain_report(
        SCANNED, CHAIN_YML, CHAINED.replace(".SCD(scan_in)", ".SCD(1'h0)"))
    assert report.connected is False


def test_a_dump_can_be_read_back(tmp_path):
    measurement = scan_chain.measure(tmp_path)
    path = scan_chain.dump(measurement, tmp_path / "measurement.json")
    assert json.loads(path.read_text(encoding="utf-8"))["scan_flops"] is None
