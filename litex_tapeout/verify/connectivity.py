#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

from litex_tapeout.ip.views.spice import model_counts, subckt, tracked_devices


def connectivity_errors(contract, schematic, pex):
    errors = []
    canonical = list(contract["pins"])
    views = contract.get("views", {})
    for name, view in views.items():
        missing = [pin for pin in canonical if pin not in view.get("pins", canonical)]
        if missing and name in {"schematic", "pex", "verilog"}:
            errors.append(f"IP-004: {name} view is missing canonical pins {missing}")
    schematic_view = views.get("schematic", {})
    if schematic_view.get("normalize_flat_top"):
        if subckt(schematic, schematic_view["cell"]) is not None:
            errors.append(f"IP-005: {schematic_view['cell']} is a real subcircuit; the flat-top flag is wrong")
    pex_view = views.get("pex", {})
    if pex_view:
        parsed = subckt(pex, pex_view["cell"])
        if parsed is None:
            errors.append(f"IP-003: PEX has no subcircuit {pex_view['cell']}")
        elif [pin.lower() for pin in parsed["pins"]] != [pin.lower() for pin in pex_view["pins"]]:
            errors.append(
                f"IP-005: PEX pins are {parsed['pins']}, not the mapped order {pex_view['pins']}"
            )
    schematic_devices = tracked_devices(model_counts(schematic))
    pex_devices = tracked_devices(model_counts(pex))
    for name, count in schematic_devices.items():
        if pex_devices.get(name, 0) != count:
            errors.append(
                f"PEX-001: schematic has {count} {name}, PEX has {pex_devices.get(name, 0)}"
            )
    return errors
