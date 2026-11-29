#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import re
import subprocess
import tempfile
from pathlib import Path


FPGA_TO_ASIC = {
    "FDRE": "a flip-flop with synchronous reset",
    "FDCE": "a flip-flop with asynchronous reset",
    "BUFG": "a clock-tree buffer",
    "BUFGCE": "an integrated clock gate",
    "IDDR": "an ASIC DDR input",
    "ODDR": "an ASIC DDR output",
    "IOBUF": "a pad cell with output enable",
    "RAMB36E1": "an SRAM macro",
    "RAMB18E1": "an SRAM macro",
    "RAM32X1D": "a flip-flop memory or SRAM macro",
    "BRAM": "an SRAM macro",
    "LUTRAM": "a flip-flop memory or SRAM macro",
}

_INSTANCE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s+(?:#\s*\(.*?\))?\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(", re.S)
_COMMENT = re.compile(r"/\*.*?\*/|//.*?$", re.S | re.M)


def check_memory_plan(manifest, plan):
    """Every memory instance needs one concrete ASIC implementation."""
    errors = []
    for filename, content, words, name in manifest:
        spec = plan.get(name)
        if spec is None:
            errors.append(f"{name}: no ASIC memory implementation")
            continue
        kind = spec.get("kind")
        implementation = spec.get("implementation")
        image_ok = bool(content and content.strip() and words > 0 and spec.get("image") == filename)
        if kind == "rom":
            if implementation not in {"synthesized_rom", "mask_rom"} or not image_ok:
                errors.append(f"{name}: ROM requires a non-empty mask or synthesized image")
        elif kind == "sram":
            if implementation not in {"hard_macro", "registers"}:
                errors.append(f"{name}: SRAM implementation {implementation!r} is not legal")
            if spec.get("initialization") not in {"software", "hardware"}:
                errors.append(f"{name}: SRAM must be initialized by software or hardware")
        elif kind == "cache":
            if spec.get("clear_data") or not spec.get("reset_valid"):
                errors.append(f"{name}: cache resets valid bits and does not clear every data bit")
        elif kind == "fifo":
            if not spec.get("reset_pointers"):
                errors.append(f"{name}: FIFO must reset pointers and status")
        elif kind == "regfile":
            if "initialization" not in spec:
                errors.append(f"{name}: register file needs an architecture-defined initialization")
        elif kind == "microcode":
            if implementation not in {"synthesized_rom", "mask_rom"} or not image_ok:
                errors.append(f"{name}: microcode requires a ROM image")
        else:
            errors.append(f"{name}: unknown memory kind {kind!r}")
    return errors


def check_netlist(verilog, top, waivers=()):
    """Report FPGA primitives and Yosys legality errors without rewriting the source."""
    errors = []
    source = _COMMENT.sub("", verilog)
    waived = set(waivers)
    for match in _INSTANCE.finditer(source):
        primitive, instance = match.group(1), match.group(2)
        if primitive not in FPGA_TO_ASIC or instance in waived:
            continue
        errors.append(f"{primitive} {instance}: use {FPGA_TO_ASIC[primitive]}")
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "design.v"
        path.write_text(verilog, encoding="utf-8")
        result = subprocess.run(
            ["yosys", "-p", f"read_verilog -sv design.v; hierarchy -check -top {top}; proc; check -assert"],
            cwd=directory, text=True, capture_output=True, check=False,
        )
    log = result.stdout + result.stderr
    if "Latch inferred" in log:
        errors.append(f"{top}: inferred latch is not an ASIC register")
    if result.returncode != 0 and "logic loop" in log:
        errors.append(f"{top}: combinational loop")
    elif result.returncode != 0 and not errors:
        tail = next((line for line in reversed(log.splitlines()) if line.strip()), "yosys check failed")
        errors.append(tail)
    return errors
