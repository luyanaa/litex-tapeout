#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

from pathlib import Path


def liberty_class(pins, timing_paths):
    if timing_paths or any(pin.electrical_type == "digital" for pin in pins):
        return "boundary_timing"
    return "interface_only"


def emit_liberty(cell, pins: tuple, geometry, provided=None, timing_paths=False):
    if provided:
        return Path(provided).read_text(encoding="utf-8")
    kind = liberty_class(pins, timing_paths)
    area = 1.0 if geometry is None else geometry["width"] * geometry["height"]
    lines = [
        f"library({kind}) {{",
        "  /* liberty_class: " + kind + "; not timing signoff evidence */"
        if kind == "interface_only" else f"  /* liberty_class: {kind} */",
        "  delay_model : table_lookup;",
        '  time_unit : "1ns";',
        '  voltage_unit : "1V";',
        "  /* Parser conventions only; no characterized timing arcs. */",
        "  input_threshold_pct_rise : 50;",
        "  input_threshold_pct_fall : 50;",
        "  output_threshold_pct_rise : 50;",
        "  output_threshold_pct_fall : 50;",
        "  slew_lower_threshold_pct_rise : 20;",
        "  slew_lower_threshold_pct_fall : 20;",
        "  slew_upper_threshold_pct_rise : 80;",
        "  slew_upper_threshold_pct_fall : 80;",
        f"  cell({cell}) {{",
        f"    area : {area:.3f};",
    ]
    for pin in pins:
        name = pin.view_names.get("liberty", pin.name)
        if pin.electrical_type == "supply":
            lines.extend([
                f"    pg_pin({name}) {{",
                "      pg_type : primary_power;",
                f"      voltage_name : {pin.supply_domain.upper()}_VDD;",
                "    }",
            ])
        elif pin.electrical_type == "ground":
            lines.extend([
                f"    pg_pin({name}) {{",
                "      pg_type : primary_ground;",
                f"      voltage_name : {pin.supply_domain.upper()}_VSS;",
                "    }",
            ])
        else:
            lines.extend([
                f"    pin({name}) {{",
                f"      direction : {pin.direction};",
            ])
            if pin.electrical_type == "analog":
                lines.append("      is_analog : true;")
            if pin.role or pin.policies:
                policies = ",".join(sorted(pin.policies))
                lines.append(f"      /* role: {pin.role}; policies: {policies} */")
            lines.append("    }")
    lines.extend(["  }", "}", ""])
    return "\n".join(lines)
