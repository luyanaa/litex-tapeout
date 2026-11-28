#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
MACRO = ROOT / "deps/sg13cmos5l-bandgap"
CONTRACT = json.loads((ROOT / "flow/analog/sg13cmos5l-bandgap.json").read_text(encoding="utf-8"))


def write_wrappers(output):
    output.mkdir(parents=True, exist_ok=True)
    _require_sources()
    pins = CONTRACT["pins"]
    (output / "bandgap_blackbox.v").write_text(_verilog(pins), encoding="utf-8")
    (output / "bandgap_analog_tb.spice").write_text(_spice(pins), encoding="utf-8")
    return output


def _require_sources():
    for key in ("schematic_spice", "pex_spice", "gds"):
        path = MACRO / CONTRACT[key]
        if not path.is_file():
            raise FileNotFoundError(path)


def _verilog(pins):
    ports = ", ".join(pins)
    body = "\n".join(f"  input {pin};" if pin != "vref" else f"  output {pin};" for pin in pins)
    return f"module bandgap_top({ports});\n{body}\nendmodule\n"


def _spice(pins):
    joined = " ".join(pins)
    return "\n".join([
        "* Schematic and PEX testbenches share this pin order.",
        f".include {MACRO / CONTRACT['schematic_spice']}",
        f"Xschematic {joined} bandgap_top",
        f".include {MACRO / CONTRACT['pex_spice']}",
        f"Xpex {joined} sg13cmos5l_bandgap_top",
        ".end",
        "",
    ])
