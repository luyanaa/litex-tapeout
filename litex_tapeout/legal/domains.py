#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import re


SDC_COMMANDS = {
    "create_clock",
    "create_generated_clock",
    "set_clock_groups",
    "set_clock_uncertainty",
    "set_input_delay",
    "set_output_delay",
    "set_multicycle_path",
    "set_max_delay",
    "set_min_delay",
    "set_false_path",
}

_COMMAND = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\b", re.M)
_COLLECTION = re.compile(r"\[get_(ports|clocks|nets|pins)\s+\{([^}]+)\}\]")


def check_domains(design):
    """Clock, reset, and power legality. A false path is not a crossing mechanism."""
    errors = []
    clocks = {clock["name"] for clock in design["clocks"]}
    for clock in design["clocks"]:
        if clock.get("generated") and clock.get("source") not in clocks:
            errors.append(f"{clock['name']}: generated clock has no traceable source")
    for endpoint in design["endpoints"]:
        if endpoint.get("clock") not in clocks:
            errors.append(f"{endpoint['name']}: sequential endpoint has no legal clock")
    for crossing in design["crossings"]:
        if crossing.get("mechanism") in {None, "false_path"}:
            errors.append(
                f"{crossing['source']}->{crossing['destination']}: "
                "set_false_path is not a CDC or RDC mechanism"
            )
    for instance in design["instances"]:
        if not instance.get("domain"):
            errors.append(f"{instance['name']}: instance has no power domain")
    for path in design["power_paths"]:
        if path["source_voltage"] != path["sink_voltage"] and not path.get("level_shifter"):
            errors.append(f"{path['source']}->{path['sink']}: voltage crossing has no level shifter")
        if path.get("source_off") and path.get("sink_on") and not path.get("isolation"):
            errors.append(f"{path['source']}->{path['sink']}: powered-down driver has no isolation")
        if path.get("needs_retention") and not path.get("retention"):
            errors.append(f"{path['source']}->{path['sink']}: retention state is not preserved")
    return errors


def check_sdc(text, objects):
    errors = []
    for command in _COMMAND.findall(text):
        if command not in SDC_COMMANDS:
            errors.append(f"unsupported SDC command {command}")
    for kind, name in _COLLECTION.findall(text):
        if name not in objects:
            errors.append(f"{kind} collection {name} matches nothing")
    return errors
