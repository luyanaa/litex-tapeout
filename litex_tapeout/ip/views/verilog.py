#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause


def emit_blackbox(cell, pins, pin_class=None):
    pin_class = {} if pin_class is None else pin_class
    ports = []
    for pin in pins:
        kind = pin_class.get(pin)
        if kind == "vref":
            direction = "output"
        elif kind in {"power", "ground"}:
            direction = "inout"
        else:
            direction = "input" if pin != "vref" else "output"
        ports.append(f"  {direction} {pin}")
    body = ";\n".join(ports) + ";"
    return f"module {cell}({', '.join(pins)});\n{body}\nendmodule\n"
