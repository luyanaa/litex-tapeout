"""Prove ROM image equality: firmware == RTL == netlist.

The chain is:

1. ``ROM_firmware`` — the words of the image (``.init`` file or a word list).
2. ``ROM_RTL`` — the ``case`` lookup that ``litex_tapeout.build.rom_lowering``
   put into the design Verilog.  ``check_rtl`` extracts that function *from
   the design text* (so it checks what is actually emitted, not a
   re-derivation) and simulates every address with Icarus Verilog.
3. ``ROM_netlist`` — the same function after Yosys synthesis.  ``check_netlist``
   synthesizes it and proves, with a single ``sat`` call over all free address
   inputs, that the gate-level output equals the image for every address.

Both checks are exhaustive over the address space, and both fail loudly on a
single wrong word, so a truncated or partially dropped image cannot pass.
"""

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from litex_tapeout.build.rom_lowering import (
    address_width,
    emit_case_function,
    lower_memory_init,
    parse_init_words,
)


_FUNCTION = re.compile(
    r"function\s*\[\s*(\d+)\s*:\s*0\s*\]\s*([A-Za-z_][A-Za-z0-9_]*_rom_read)\s*;(.*?)endfunction",
    re.S)
_CASE_ITEM = re.compile(r"(\d+)'d(\d+)\s*:\s*(\w+)\s*=\s*(\d+)'h([0-9a-fA-F]+)\s*;")


def extract_roms(verilog):
    """Return ``{name: (width, function_text)}`` for every lowered ROM."""
    roms = {}
    for match in _FUNCTION.finditer(verilog):
        width = int(match.group(1)) + 1
        function = match.group(2)
        name = function[: -len("_rom_read")]
        roms[name] = (width, f"function [{width - 1}:0] {function};\n{match.group(3)}endfunction")
    return roms


def function_words(function_text, width):
    """Read the word image out of a lowered ROM function."""
    words = {}
    for match in _CASE_ITEM.finditer(function_text):
        words[int(match.group(2))] = int(match.group(5), 16)
    return words


def _run(command, **kwargs):
    result = subprocess.run(command, text=True, capture_output=True, check=False, **kwargs)
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(map(str, command))} failed:\n"
                           f"{result.stdout[-2000:]}\n{result.stderr[-2000:]}")
    return result


def _require(tool):
    if shutil.which(tool) is None:
        raise RuntimeError(f"{tool} is required for ROM verification")


_TOP = """`timescale 1ns/1ps
module rom_under_test (
\tinput  wire [{adr_w}:0] a,
\toutput wire [{width_minus}:0] q
);
{function}
\tassign q = {name}_rom_read(a);
endmodule
"""

_CHECK = """`timescale 1ns/1ps
module rom_check (
\tinput  wire [{adr_w}:0] a,
\toutput wire ok
);
\twire [{width_minus}:0] q;
\trom_under_test uut (.a(a), .q(q));
{expected}
\tassign ok = (q == expected_read(a));
endmodule
"""

_TB = """`timescale 1ns/1ps
module rom_tb;
{function}
\treg [{adr_w}:0] a;
\twire [{width_minus}:0] q = {name}_rom_read(a);
\tinteger i;
\tinitial begin
\t\tfor (i = 0; i < {depth}; i = i + 1) begin
\t\t\ta = i;
\t\t\t#1;
\t\t\t$display("%0d %0h", i, q);
\t\tend
\t\t$finish;
\tend
endmodule
"""


def check_rtl(verilog, name, words, width=None):
    """Simulate every address of the *emitted* ROM logic. Returns {adr: word}."""
    _require("iverilog")
    roms = extract_roms(verilog)
    if name not in roms:
        raise ValueError(f"{name}: no lowered ROM function in this Verilog")
    rom_width, function = roms[name]
    width = rom_width if width is None else width
    depth = len(words)
    adr_w = address_width(depth)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "rom.v").write_text(
            _TB.format(function=function, name=name, adr_w=adr_w - 1,
                       width_minus=width - 1, depth=depth), encoding="utf-8")
        _run(["iverilog", "-g2012", "-o", str(tmp / "rom.vvp"), str(tmp / "rom.v")])
        result = _run(["vvp", str(tmp / "rom.vvp")])
    observed = {}
    for line in result.stdout.splitlines():
        match = re.match(r"^(\d+)\s+([0-9a-fA-F]+)$", line.strip())
        if match is None:
            continue
        observed[int(match.group(1))] = int(match.group(2), 16)
    return observed


def check_netlist(verilog, name, words, width=None):
    """Synthesize the emitted ROM and prove netlist == image for all addresses."""
    _require("yosys")
    roms = extract_roms(verilog)
    if name not in roms:
        raise ValueError(f"{name}: no lowered ROM function in this Verilog")
    rom_width, function = roms[name]
    width = rom_width if width is None else width
    depth = len(words)
    adr_w = address_width(depth)
    expected = emit_case_function("expected", width, depth, words)
    expected_function = "\n".join(line for line in expected.splitlines()
                                  if not line.startswith("//"))
    expected_function = expected_function.replace("expected_rom_read", "expected_read")
    expected_block = "\n".join("\t" + line for line in expected_function.splitlines())
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "rom_under_test.v").write_text(
            _TOP.format(function=function, name=name, adr_w=adr_w - 1,
                        width_minus=width - 1), encoding="utf-8")
        (tmp / "rom_check.v").write_text(
            _CHECK.format(expected=expected_block, adr_w=adr_w - 1,
                          width_minus=width - 1), encoding="utf-8")
        script = "; ".join([
            f"read_verilog {tmp / 'rom_under_test.v'}",
            f"read_verilog {tmp / 'rom_check.v'}",
            "synth -top rom_check -flatten",
            "memory_map",
            "opt_clean",
            "sat -verify -prove ok 1",
        ])
        result = _run(["yosys", "-p", script])
    output = result.stdout + result.stderr
    if "SAT proof finished - no model found" not in output:
        raise RuntimeError(f"{name}: ROM_netlist != ROM_firmware; SAT found a "
                           f"counterexample:\n{output[-2000:]}")


def verify_rom(verilog, name, words, width=None):
    """Run both checks and return a report dict."""
    if not words:
        raise ValueError("empty ROM image")
    observed = check_rtl(verilog, name, words, width=width)
    if len(observed) != len(words):
        raise RuntimeError(f"{name}: RTL exposes {len(observed)} of {len(words)} addresses")
    mismatched = [(adr, observed.get(adr), word) for adr, word in enumerate(words)
                  if observed.get(adr) != word]
    if mismatched:
        adr, got, want = mismatched[0]
        raise RuntimeError(f"{name}: ROM_RTL != ROM_firmware at {adr}: "
                           f"{got} != {want} ({len(mismatched)} mismatches)")
    check_netlist(verilog, name, words, width=width)
    return {
        "name": name,
        "width": width,
        "depth": len(words),
        "addresses": len(observed),
        "rtl_matches_image": True,
        "netlist_matches_image": True,
    }
