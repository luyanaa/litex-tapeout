#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

from litex_tapeout.ip.macro import MacroDefinition
from litex_tapeout.ip.views.spice import model_counts, subckt, tracked_devices


def connectivity_errors(macro, schematic, pex):
    """Measure electrical interfaces and device inventory across SPICE views."""
    if not isinstance(macro, MacroDefinition):
        raise TypeError("connectivity_errors requires a MacroDefinition")
    errors = []
    canonical = [pin.name for pin in macro.pins]

    for view_name in ("schematic_spice", "pex_spice", "cdl", "verilog_blackbox"):
        interface = macro.view_interfaces.get(view_name)
        if interface is None:
            continue
        names = interface.get("pins", ())
        missing = [pin for pin in canonical if pin not in names]
        if missing:
            errors.append(f"IP-004: {view_name} interface is missing canonical pins {missing}")

    schematic_interface = macro.view_interfaces.get("schematic_spice", {})
    if schematic_interface.get("normalize_flat_top"):
        if schematic is not None and subckt(schematic, schematic_interface["cell"]) is not None:
            errors.append(
                f"IP-005: {schematic_interface['cell']} is a real subcircuit; "
                "the flat-top flag is wrong"
            )
    elif schematic_interface:
        _check_subckt_interface(errors, "schematic_spice", schematic, schematic_interface)
    elif "schematic_spice" in macro.views:
        errors.append("IP-004: schematic_spice has no declared view interface")

    pex_interface = macro.view_interfaces.get("pex_spice")
    if pex_interface:
        _check_subckt_interface(errors, "pex_spice", pex, pex_interface)
    elif "pex_spice" in macro.views:
        errors.append("IP-004: pex_spice has no declared view interface")

    if schematic is not None and pex is not None:
        schematic_devices = _normalized_counts(tracked_devices(model_counts(schematic)))
        pex_devices = _normalized_counts(tracked_devices(model_counts(pex)))
        for normalized_name in sorted(schematic_devices.keys() | pex_devices.keys()):
            schematic_count = schematic_devices.get(normalized_name, (normalized_name, 0))[1]
            pex_count = pex_devices.get(normalized_name, (normalized_name, 0))[1]
            if schematic_count != pex_count:
                name = schematic_devices[normalized_name][0] if normalized_name in schematic_devices else pex_devices[normalized_name][0]
                errors.append(
                    f"PEX-001: schematic has {schematic_count} {name}, PEX has {pex_count}"
                )
        _check_recorded_pex_evidence(errors, macro, schematic_devices, pex_devices)
    return errors


def _check_subckt_interface(errors, view_name, text, interface):
    if text is None:
        return
    cell = interface["cell"]
    expected = interface["pins"]
    parsed = subckt(text, cell)
    if parsed is None:
        errors.append(f"IP-003: {view_name} has no subcircuit {cell}")
    elif [pin.lower() for pin in parsed["pins"]] != [pin.lower() for pin in expected]:
        errors.append(f"IP-005: {view_name} pins are {parsed['pins']}, not the mapped order {expected}")


def _normalized_counts(counts):
    result = {}
    for name, count in counts.items():
        key = name.lower()
        spelling, previous = result.get(key, (name, 0))
        result[key] = (spelling, previous + count)
    return result


def _check_recorded_pex_evidence(errors, macro, schematic_devices, pex_devices):
    records = [
        record for record in macro.evidence
        if record.scope == "device_pex" or record.id == "PEX-001"
    ]
    for record in records:
        expected = record.expected.get("device_counts", {})
        observed = record.observed.get("device_counts", {})
        for name, count in expected.items():
            measured = schematic_devices.get(name.lower(), (name, 0))[1]
            if measured != count:
                errors.append(f"EVD-002: {record.id} expected device inventory disagrees with schematic SPICE")
                break
        for name, count in observed.items():
            measured = pex_devices.get(name.lower(), (name, 0))[1]
            if measured != count:
                errors.append(f"EVD-002: {record.id} observed device inventory disagrees with PEX SPICE")
                break
        measured_failure = (
            {name: count for name, (_, count) in schematic_devices.items()}
            != {name: count for name, (_, count) in pex_devices.items()}
        )
        if record.status == "failed" and not measured_failure:
            errors.append(f"EVD-002: {record.id} records a failure but measured device inventories match")
        if record.status in {"measured", "passed"} and measured_failure:
            errors.append(f"EVD-002: {record.id} claims success but measured device inventories differ")
