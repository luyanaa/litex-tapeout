#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause


def emit_blackbox(cell, pins: tuple):
    ports = [f"  {pin.direction} {pin.name}" for pin in pins]
    body = ";\n".join(ports) + ";"
    names = ", ".join(pin.name for pin in pins)
    return f"module {cell}({names});\n{body}\nendmodule\n"
