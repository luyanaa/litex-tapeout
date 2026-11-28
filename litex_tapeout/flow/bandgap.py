#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import json
from pathlib import Path

from litex_tapeout.ip.views.verilog import emit_blackbox


ROOT = Path(__file__).resolve().parents[2]
MACRO = ROOT / "deps/sg13cmos5l-bandgap"
CONTRACT = json.loads((ROOT / "flow/analog/sg13cmos5l-bandgap.json").read_text(encoding="utf-8"))


def write_wrappers(output):
    output.mkdir(parents=True, exist_ok=True)
    _require_sources()
    views = CONTRACT["views"]
    (output / "bandgap_blackbox.v").write_text(
        emit_blackbox(views["verilog"]["cell"], views["verilog"]["pins"], CONTRACT["pin_class"]),
        encoding="utf-8",
    )
    (output / "bandgap_schematic_tb.spice").write_text(_schematic_bench(), encoding="utf-8")
    (output / "bandgap_pex_tb.spice").write_text(_pex_bench(), encoding="utf-8")
    return output


def _require_sources():
    for key in ("schematic_spice", "pex_spice", "gds"):
        path = MACRO / CONTRACT[key]
        if not path.is_file():
            raise FileNotFoundError(path)


def _schematic_bench():
    return "\n".join([
        "* Flat schematic deck. The commented .subckt bandgap_top line is not instantiable.",
        f".include {MACRO / CONTRACT['schematic_spice']}",
        "VDD vdd 0 DC 3.3",
        "VSS vss 0 DC 0",
        "RLOAD vref 0 1e6",
        ".op",
        ".end",
        "",
    ])


def _pex_bench():
    pins = " ".join(CONTRACT["views"]["pex"]["pins"])
    cell = CONTRACT["views"]["pex"]["cell"]
    return "\n".join([
        "* Separate PEX bench. Positional order follows the extracted subcircuit, not the canonical list.",
        f".include {MACRO / CONTRACT['pex_spice']}",
        f"Xpex {pins} {cell}",
        "VDD vdd 0 DC 3.3",
        "VSS vss 0 DC 0",
        "RLOAD vref 0 1e6",
        ".op",
        ".end",
        "",
    ])
