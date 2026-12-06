import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path

import pytest

from litex_tapeout.flow import sdc_bindings


NETLIST = textwrap.dedent("""
    module core (
        sys_clk,
        jtag_tck
    );
      input sys_clk;
      input jtag_tck;
      wire jtag_neg_clk;
      wire kept_net;
      assign jtag_neg_clk = (~jtag_tck);
      sg13cmos5l_dfrbpq_1 flop_0 (
        .CLK(sys_clk),
        .Q(kept_net)
      );
    endmodule
""")


def _write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_a_resolvable_sdc_reports_no_problems(tmp_path):
    netlist = _write(tmp_path, "core.v", NETLIST)
    sdc = _write(tmp_path, "core.sdc", """
        create_clock -name sys -period 20 [get_ports {sys_clk}]
        create_clock -name tck -period 100 [get_ports {jtag_tck}]
        create_generated_clock -name jtag_neg -source [get_ports {jtag_tck}] \\
            -invert -divide_by 1 [get_nets {jtag_neg_clk}]
        set_max_delay -ignore_clock_latency 2 -from [get_clocks {sys}] -to [get_clocks {tck}]
    """)
    result = sdc_bindings.sdc_object_bindings(sdc, netlist, module="core")
    assert result["problems"] == []
    assert result["checked"]["nets"] == ["jtag_neg_clk"]
    assert result["checked"]["clocks"] == ["sys", "tck"]


def test_a_generated_clock_on_a_renamed_net_is_reported(tmp_path):
    """This is the failure the inverted-TCK constraint actually had: synthesis
    renamed the inverter output and the constraint bound to nothing."""

    netlist = _write(tmp_path, "core.v", NETLIST.replace("jtag_neg_clk", "_00012_"))
    sdc = _write(tmp_path, "core.sdc", """
        create_clock -name tck -period 100 [get_ports {jtag_tck}]
        create_generated_clock -name jtag_neg -source [get_ports {jtag_tck}] \\
            -invert -divide_by 1 [get_nets {jtag_neg_clk}]
    """)
    result = sdc_bindings.sdc_object_bindings(sdc, netlist, module="core")
    assert len(result["problems"]) == 1
    assert "binds to nothing" in result["problems"][0]


def test_a_missing_port_is_reported(tmp_path):
    netlist = _write(tmp_path, "core.v", NETLIST)
    sdc = _write(tmp_path, "core.sdc",
                 "create_clock -name bist -period 40 [get_ports {bist_clk}]")
    result = sdc_bindings.sdc_object_bindings(sdc, netlist, module="core")
    assert any("bist_clk" in problem for problem in result["problems"])


def test_a_clock_the_sdc_never_creates_is_reported(tmp_path):
    netlist = _write(tmp_path, "core.v", NETLIST)
    sdc = _write(tmp_path, "core.sdc", """
        create_clock -name sys -period 20 [get_ports {sys_clk}]
        set_max_delay -ignore_clock_latency 2 -from [get_clocks {sys}] -to [get_clocks {ghost}]
    """)
    result = sdc_bindings.sdc_object_bindings(sdc, netlist, module="core")
    assert any("ghost" in problem for problem in result["problems"])


def test_a_pin_on_a_missing_instance_is_reported(tmp_path):
    netlist = _write(tmp_path, "core.v", NETLIST)
    sdc = _write(tmp_path, "core.sdc",
                 "create_clock -name sys -period 20 [get_pins clk_pad/p2c]")
    result = sdc_bindings.sdc_object_bindings(sdc, netlist, module="core")
    assert any("clk_pad" in problem for problem in result["problems"])


def test_a_pin_on_an_existing_instance_is_accepted(tmp_path):
    netlist = _write(tmp_path, "core.v", NETLIST)
    sdc = _write(tmp_path, "core.sdc",
                 "create_clock -name sys -period 20 [get_pins flop_0/CLK]")
    result = sdc_bindings.sdc_object_bindings(sdc, netlist, module="core")
    assert result["problems"] == []


def test_a_missing_module_is_reported(tmp_path):
    netlist = _write(tmp_path, "core.v", NETLIST)
    sdc = _write(tmp_path, "core.sdc",
                 "create_clock -name sys -period 20 [get_ports {sys_clk}]")
    result = sdc_bindings.sdc_object_bindings(sdc, netlist, module="absent")
    assert result["problems"]
    assert "absent" in result["problems"][0]


def test_the_checked_in_core_and_chip_sdc_bind_to_their_own_netlists():
    """The generated chip SDC must resolve against a netlist built from the
    generated wrapper and the real IO library."""

    import shutil
    import subprocess
    import tempfile

    root = Path(__file__).resolve().parents[1]
    chip = root / "flow/ihp130/vexriscv_chip"
    try:
        from litex_tapeout.pdk import DEFAULT_PROCESS, resolve
        pdk = resolve(DEFAULT_PROCESS).pdk_dir
    except Exception as error:  # pragma: no cover - environment dependent
        pytest.skip(f"the PDK is not resolvable: {error}")
    io = pdk / "libs.ref/sg13cmos5l_io/verilog/sg13cmos5l_io.v"
    if not io.is_file():
        pytest.skip("the IO pad library is not installed")
    yosys = shutil.which("yosys")
    if yosys is None:
        pytest.skip("yosys is not installed")

    stub_core = textwrap.dedent("""
        module vexriscv (
            input wire sys_clk, input wire sys_rst, input wire test_mode,
            input wire test_reset, input wire bist_clk,
            input wire serial_rx, output wire serial_tx,
            input wire serial_loader_rx, output wire serial_loader_tx,
            input wire scan_clk, input wire scan_enable, input wire scan_capture,
            input wire scan_in, output wire scan_out,
            input wire jtag_tck, input wire jtag_tms, input wire jtag_tdi,
            input wire jtag_trst_n, input wire mbist_start,
            output wire jtag_tdo_oe, output wire jtag_tdo
        );
        endmodule
    """)
    with tempfile.TemporaryDirectory() as tmp:
        core = _write(Path(tmp), "core.v", stub_core)
        out = Path(tmp) / "chip.v"
        script = (f"read_verilog -lib {io}; "
                  f"read_verilog {chip / 'chip_top.v'} {core}; "
                  f"hierarchy -top chip_top -check; "
                  f"write_verilog -noattr {out}")
        result = subprocess.run([yosys, "-q", "-p", script], text=True,
                                capture_output=True, check=False)
        assert result.returncode == 0, result.stdout + result.stderr
        bindings = sdc_bindings.sdc_object_bindings(
            chip / "chip_top.sdc", out, module="chip_top")
    assert bindings["problems"] == []


#: Constructs that ``read_sdc`` rejects outright.  An unknown keyword or command
#: is not a warning in OpenSTA: it aborts the read, the step fails with an
#: "unexpected error", and LibreLane quits the whole run.
UNSUPPORTED_BY_OPENSTA = ("-datapath_only", "set_bus_skew")


def _generated_sdc_files():
    root = Path(__file__).resolve().parents[1]
    return [root / "flow/ihp130/vexriscv_chip/chip_top.sdc"]


def test_the_checked_in_sdc_uses_no_construct_opensta_rejects():
    for path in _generated_sdc_files():
        # Comments may name the rejected construct to explain why it is absent;
        # only what ``read_sdc`` would actually execute matters.
        code = "\n".join(line for line in path.read_text(encoding="utf-8").splitlines()
                         if not line.lstrip().startswith("#"))
        for construct in UNSUPPORTED_BY_OPENSTA:
            assert construct not in code, (
                f"{path.name} emits {construct!r}, which OpenSTA rejects; "
                "use -ignore_clock_latency or record the budget as a comment")


def test_opensta_really_lacks_the_constructs_the_sdc_avoids():
    """Guard the guard: the reason those constructs are banned is a tool fact.

    ``help`` needs no design, so this checks the tool's own command table.  If a
    future OpenSTA grows ``set_bus_skew``, the bus-skew budget in
    ``ASICToolchain`` can become a real constraint again instead of a comment.
    """
    sta = shutil.which("sta")
    if sta is None:
        pytest.skip("OpenSTA is not installed")
    result = subprocess.run(
        [sta, "-no_init", "-exit"],
        input="help set_max_delay\nhelp set_bus_skew\n",
        text=True, capture_output=True, check=False)
    output = result.stdout + result.stderr
    assert "-ignore_clock_latency" in output, output
    assert "-datapath_only" not in output, output
    assert "no commands match 'set_bus_skew'" in output, output
