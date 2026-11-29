#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause


def evaluate(level, models, boot):
    """AMS-0 is ideal RTL. AMS-1 injects characterization. AMS-2 is PEX, not sample exchange."""
    if level == 0:
        return {"ok": bool(boot({})), "errors": []}
    if level == 1:
        errors = [
            f"{model['name']}: system boot fails with {model['kind']} characterization"
            for model in models
            if not boot(model["parameters"])
        ]
        return {"ok": not errors, "errors": errors}
    if level != 2:
        return {"ok": False, "errors": [f"unknown AMS level {level}"]}
    errors = []
    for model in models:
        if model.get("exchange_only"):
            errors.append(f"{model['name']}: exchanging samples is not AMS-2 verification")
        if not model.get("pex"):
            errors.append(f"{model['name']}: AMS-2 requires a PEX netlist")
    return {"ok": not errors, "errors": errors}
