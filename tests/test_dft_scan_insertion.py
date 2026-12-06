"""Focused mapped-cell and pre-stitch regressions for the Difetto plugin."""

import json
import os
from pathlib import Path
import runpy
import shlex
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
DIFETTO = ROOT / "deps/difetto"
SCAN_SCRIPT = DIFETTO / "librelane_plugin_difetto/scripts/pyosys/scan_replace.py"
CHAIN_SCRIPT = DIFETTO / "librelane_plugin_difetto/scripts/openroad/chain.tcl"
DEFAULT_PDK = Path.home() / (
    ".ciel/ciel/ihp-sg13/versions/"
    "89d42ee6d2fd9b50b86a1aada6fee6673c3e6008/ihp-sg13cmos5l"
)


def test_scan_replace_loads_libraries_before_netlist(tmp_path, monkeypatch):
    calls = []

    class Design:
        def run_pass(self, *args):
            calls.append(args)

    monkeypatch.setitem(sys.modules, "ys_common",
                        SimpleNamespace(ys=SimpleNamespace(Design=Design)))
    monkeypatch.setenv("DIFETTO_PLUGIN", "/tools/custom-difetto.so")
    monkeypatch.setenv("_libs_synth", '"/pdk/standard cells.lib" /pdk/other.lib')
    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "DESIGN_NAME": "top", "DFT_TOP_MODULE": None,
        "DFT_JSON_MAPPING": "mapping.json",
    }))
    script = runpy.run_path(str(SCAN_SCRIPT))
    script["scan_replace"].callback("scan.v", str(config), "mapped.v")
    assert calls[:4] == [
        ("plugin", "-i", "/tools/custom-difetto.so"),
        ("read_liberty", "-lib", "/pdk/standard cells.lib"),
        ("read_liberty", "-lib", "/pdk/other.lib"),
        ("read_verilog", "mapped.v"),
    ]
    assert calls[-1] == ("write_verilog", "scan.v")


def test_scan_replace_marks_excluded_clock_domains(tmp_path, monkeypatch):
    calls = []

    class Design:
        def run_pass(self, *args):
            calls.append(args)

    monkeypatch.setitem(sys.modules, "ys_common",
                        SimpleNamespace(ys=SimpleNamespace(Design=Design)))
    monkeypatch.setenv("DIFETTO_PLUGIN", "/tools/custom-difetto.so")
    monkeypatch.setenv("_libs_synth", "/pdk/standard cells.lib")
    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "DESIGN_NAME": "top", "DFT_TOP_MODULE": None,
        "DFT_JSON_MAPPING": "mapping.json",
        "DFT_SCAN_EXCLUDE_CLOCKS": ["bist_clk", "jtag_tck"],
    }))
    script = runpy.run_path(str(SCAN_SCRIPT))
    script["scan_replace"].callback("scan.v", str(config), "mapped.v")
    assert ("select", "-set", "exclude_clock0", "top/w:bist_clk") in calls
    assert ("select", "-set", "exclude_clock1", "top/w:jtag_tck") in calls
    assert ("setattr", "-set", "no_scan", "1", "@exclude_cells0") in calls
    assert ("setattr", "-set", "no_scan", "1", "@exclude_cells1") in calls


@pytest.fixture(scope="module")
def eda():
    """Use installed tools, or the known LibreLane shell; never install tools."""
    shell = Path(os.environ.get("DFT_TEST_NIX_SHELL", "/opt/librelane"))
    use_nix = shutil.which("nix-shell") and shell.exists()

    def run(tool, *args, cwd=None, env=None, input=None):
        command = [tool, *map(str, args)]
        if use_nix:
            command = ["nix-shell", str(shell), "--run", shlex.join(command)]
        elif not shutil.which(tool):
            pytest.skip(f"{tool} and the LibreLane Nix shell are unavailable")
        result = subprocess.run(command, cwd=cwd, env=env, input=input,
                                text=True, capture_output=True, timeout=240)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout + result.stderr

    return run


@pytest.fixture(scope="module")
def pdk():
    root = Path(os.environ.get("DFT_TEST_PDK", str(DEFAULT_PDK)))
    liberty = root / "libs.ref/sg13cmos5l_stdcell/lib/sg13cmos5l_stdcell_typ_1p20V_25C.lib"
    if not liberty.is_file():
        pytest.skip("IHP sg13cmos5l timing models unavailable (set DFT_TEST_PDK)")
    return root, liberty


@pytest.fixture(scope="module")
def scan_plugin(eda, tmp_path_factory):
    # An override allows demonstrating the failure with the previously built
    # plugin. Normally compile the checkout, without dirtying its source tree.
    if plugin := os.environ.get("DIFETTO_PLUGIN"):
        return Path(plugin)
    build = tmp_path_factory.mktemp("difetto-scan-build")
    source = DIFETTO / "yosys-plugin"
    eda("yosys-config", "--build", build / "difetto.so",
        f"-I{source / 'include'}", source / "src/passes/difetto_pass.cc",
        source / "src/passes/scan_replace.cc", cwd=build)
    return build / "difetto.so"


@pytest.mark.parametrize("flatten", [False, True], ids=["read", "flatten-roundtrip"])
def test_ihp_no_scan_outputs_and_aliases(eda, pdk, scan_plugin, tmp_path, flatten):
    _, liberty = pdk
    source = tmp_path / "mapped.v"
    source.write_text('''
module bank(input clk, rst_n, d,
            output direct_q, alias_q, ordinary_q, input_only_q, cell_q, false_q);
  (* no_scan = 1 *) wire direct_q;
  (* no_scan = 1 *) wire protected_alias;
  (* no_scan = 0 *) wire false_q;
  assign protected_alias = alias_q;
  sg13cmos5l_dfrbpq_1 direct_ff (.CLK(clk), .RESET_B(rst_n), .D(d), .Q(direct_q));
  sg13cmos5l_dfrbpq_1 alias_ff (.CLK(clk), .RESET_B(rst_n), .D(d), .Q(alias_q));
  sg13cmos5l_dfrbpq_1 ordinary_ff (.CLK(clk), .RESET_B(rst_n), .D(d), .Q(ordinary_q));
  sg13cmos5l_dfrbpq_1 input_only_ff (.CLK(clk), .RESET_B(rst_n), .D(direct_q), .Q(input_only_q));
  (* no_scan = 1 *) sg13cmos5l_dfrbpq_1 cell_ff (.CLK(clk), .RESET_B(rst_n), .D(d), .Q(cell_q));
  sg13cmos5l_dfrbpq_1 false_ff (.CLK(clk), .RESET_B(rst_n), .D(d), .Q(false_q));
endmodule
module top(input clk, rst_n, d,
           output direct_q, alias_q, ordinary_q, input_only_q, cell_q, false_q);
  bank u_bank (.clk(clk), .rst_n(rst_n), .d(d), .direct_q(direct_q),
               .alias_q(alias_q), .ordinary_q(ordinary_q), .input_only_q(input_only_q),
               .cell_q(cell_q), .false_q(false_q));
endmodule
''')
    top = "top" if flatten else "bank"
    if flatten:
        flat = tmp_path / "flat.v"
        eda("yosys", "-Q", "-T", "-p", (
            f'read_liberty -lib "{liberty}"; read_verilog "{source}"; '
            f'hierarchy -top top; flatten; write_verilog "{flat}"'
        ))
        source = flat
    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "DESIGN_NAME": top, "DFT_TOP_MODULE": None,
        "DFT_JSON_MAPPING": str(DIFETTO / "tech/sg13cmos5l_stdcell_mapping.json"),
    }))
    output = tmp_path / "scan.v"
    netlist = tmp_path / "scan.json"
    # Run the actual wrapper in Yosys's embedded Python, then inspect its output
    # with a fresh design. No hand-written replacement library is involved.
    runner = tmp_path / "run.py"
    common = Path(os.environ.get("LIBRELANE_ROOT", "/opt/librelane")) / "librelane/scripts/pyosys"
    runner.write_text(f'''
import runpy
import sys
sys.path.insert(0, {str(common)!r})
from ys_common import ys
script = runpy.run_path({str(SCAN_SCRIPT)!r})
script["scan_replace"].callback({str(output)!r}, {str(config)!r}, {str(source)!r})
d = ys.Design()
d.run_pass("read_liberty", "-lib", {str(liberty)!r})
d.run_pass("read_verilog", {str(output)!r})
d.run_pass("hierarchy", "-top", {top!r})
d.run_pass("write_json", {str(netlist)!r})
''')
    env = dict(os.environ, DIFETTO_PLUGIN=str(scan_plugin),
               _libs_synth=shlex.quote(str(liberty)))
    eda("yosys", "-Q", "-T", "-y", runner, env=env)
    module = json.loads(netlist.read_text())["modules"][top]
    cells = module["cells"]
    prefix = "u_bank." if flatten else ""
    for name in ("direct_ff", "alias_ff", "cell_ff"):
        assert cells[prefix + name]["type"] == "sg13cmos5l_dfrbpq_1", name
    for name in ("ordinary_ff", "input_only_ff", "false_ff"):
        assert cells[prefix + name]["type"] == "sg13cmos5l_sdfrbpq_1", name
    protected = module["netnames"][prefix + "protected_alias"]
    assert int(protected["attributes"]["no_scan"], 2) == 1
    assert protected["bits"] == cells[prefix + "alias_ff"]["connections"]["Q"]
