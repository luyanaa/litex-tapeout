#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause


def statements(text):
    """SPICE statements with comments removed and `+` continuations joined."""
    logical = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("*"):
            continue
        if stripped.startswith("+"):
            if not logical:
                raise ValueError("SPICE continuation has no statement to continue")
            logical[-1] = f"{logical[-1]} {stripped[1:].strip()}"
            continue
        logical.append(stripped)
    return logical


def subckts(text):
    found = []
    for statement in statements(text):
        parts = statement.split()
        if parts[0].lower() != ".subckt":
            continue
        if len(parts) < 2:
            raise ValueError(f"malformed SPICE subcircuit: {statement}")
        found.append({"name": parts[1], "pins": parts[2:]})
    return found


def subckt(text, name):
    for item in subckts(text):
        if item["name"].lower() == name.lower():
            return item
    return None


def model_counts(text):
    counts = {}
    for statement in statements(text):
        parts = statement.split()
        if parts[0][0].lower() not in "xmqrdc":
            continue
        model = None
        for token in parts[1:]:
            if "=" in token:
                break
            model = token
        if model is None:
            continue
        counts[model] = counts.get(model, 0) + 1
    return counts


def tracked_devices(counts):
    """Devices whose schematic and PEX inventories must match."""
    tracked = {}
    for name, count in counts.items():
        lowered = name.lower()
        if any(token in lowered for token in ("pnp", "nmos", "pmos", "hbt", "npn")):
            tracked[name] = count
    return tracked
