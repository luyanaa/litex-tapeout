#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

from pathlib import Path


ANALOG = {"vref", "analog_io", "differential", "phy", "power", "ground"}


def liberty_class(pin_class, timing_paths):
    if timing_paths:
        return "boundary_timing"
    if pin_class and any(kind not in ANALOG for kind in pin_class.values()):
        return "boundary_timing"
    return "interface_only"


def emit_liberty(cell, pins, geometry, provided=None, pin_class=None, timing_paths=False):
    if provided:
        return Path(provided).read_text(encoding="utf-8")
    pin_class = {} if pin_class is None else pin_class
    kind = liberty_class(pin_class, timing_paths)
    area = 1.0 if geometry is None else geometry["width"] * geometry["height"]
    lines = [
        f"library({kind}) {{",
        "  /* liberty_class: " + kind + "; not timing signoff evidence */" if kind == "interface_only"
        else f"  /* liberty_class: {kind} */",
        "  delay_model : table_lookup;",
        '  time_unit : "1ns";',
        '  voltage_unit : "1V";',
        f"  cell({cell}) {{",
        f"    area : {area:.3f};",
    ]
    for pin in pins:
        pin_kind = pin_class.get(pin)
        if pin_kind == "power":
            lines.extend([
                f"    pg_pin({pin}) {{",
                "      pg_type : primary_power;",
                "      voltage_name : VDD;",
                "    }",
            ])
        elif pin_kind == "ground":
            lines.extend([
                f"    pg_pin({pin}) {{",
                "      pg_type : primary_ground;",
                "      voltage_name : VSS;",
                "    }",
            ])
        elif pin_kind in ANALOG:
            lines.extend([
                f"    pin({pin}) {{",
                "      direction : output;" if pin_kind == "vref" else "      direction : input;",
                "      is_analog : true;",
                "      /* digital optimization forbidden */",
                "    }",
            ])
        else:
            direction = "output" if pin == "vref" else "input"
            lines.extend([f"    pin({pin}) {{", f"      direction : {direction};", "    }"])
    lines.extend(["  }", "}", ""])
    return "\n".join(lines)
