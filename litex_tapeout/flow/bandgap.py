#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

from pathlib import Path

from litex_tapeout.ip.views.verilog import emit_blackbox
from litex_tapeout.ip.macro import load_macro_definition, resolve_view_path
from litex_tapeout.verify.evidence import validate_macro_stage


ROOT = Path(__file__).resolve().parents[2]
CONTRACT_PATH = ROOT / "flow/analog/sg13cmos5l-bandgap.json"
CONTRACT = load_macro_definition(CONTRACT_PATH)


def write_wrappers(output):
    output.mkdir(parents=True, exist_ok=True)
    _require_sources()
    (output / "bandgap_blackbox.v").write_text(
        emit_blackbox(CONTRACT.cell, CONTRACT.pins),
        encoding="utf-8",
    )
    (output / "bandgap_schematic_tb.spice").write_text(_schematic_bench(), encoding="utf-8")
    (output / "bandgap_pex_tb.spice").write_text(_pex_bench(), encoding="utf-8")
    return output


def _require_sources():
    errors = validate_macro_stage(CONTRACT, "integrate")
    if errors:
        raise FileNotFoundError("; ".join(errors))


def _domain_pins(domain):
    pins = {
        pin.electrical_type: pin
        for pin in CONTRACT.pins
        if pin.supply_domain == domain and pin.electrical_type in {"supply", "ground"}
    }
    if set(pins) != {"supply", "ground"}:
        raise ValueError(f"bandgap testbench domain {domain!r} needs a supply and ground pin")
    return pins["supply"], pins["ground"]


def _reference_pin():
    references = [
        pin for pin in CONTRACT.pins
        if pin.electrical_type == "analog" and pin.role == "reference" and pin.direction == "output"
    ]
    if len(references) != 1:
        raise ValueError("bandgap testbench needs exactly one analog reference output")
    return references[0]


def _schematic_bench():
    supply, ground = _domain_pins(CONTRACT.electrical["testbench_domain"])
    reference = _reference_pin()
    voltage = CONTRACT.electrical["vdd"]
    return "\n".join([
        "* Flat schematic deck. The commented .subckt bandgap_top line is not instantiable.",
        f".include {resolve_view_path(CONTRACT, 'schematic_spice')}",
        f"VDD {supply.name} 0 DC {voltage:g}",
        f"VSS {ground.name} 0 DC 0",
        f"RLOAD {reference.name} 0 1e6",
        ".op",
        ".end",
        "",
    ])


def _pex_bench():
    pins = " ".join(CONTRACT.view_interfaces["pex_spice"]["pins"])
    cell = CONTRACT.view_interfaces["pex_spice"]["cell"]
    supply, ground = _domain_pins(CONTRACT.electrical["testbench_domain"])
    reference = _reference_pin()
    voltage = CONTRACT.electrical["vdd"]
    return "\n".join([
        "* Separate PEX bench. Positional order follows the extracted subcircuit, not the canonical list.",
        f".include {resolve_view_path(CONTRACT, 'pex_spice')}",
        f"Xpex {pins} {cell}",
        f"VDD {supply.name} 0 DC {voltage:g}",
        f"VSS {ground.name} 0 DC 0",
        f"RLOAD {reference.name} 0 1e6",
        ".op",
        ".end",
        "",
    ])
