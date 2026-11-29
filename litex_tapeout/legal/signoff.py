#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause


def check_signoff(macros, top_lvs, top_blackboxes):
    """A black-box top LVS or an unverified macro is not a pass."""
    errors = []
    if top_lvs == "pass" and top_blackboxes:
        names = ", ".join(top_blackboxes)
        errors.append(f"top-level LVS still black-boxes {names}")
    for macro in macros:
        name = macro["name"]
        status = macro.get("lvs")
        if status == "unverified":
            errors.append(f"{name}: unverified macro is not a pass")
        elif status == "third_party":
            if not macro.get("evidence"):
                errors.append(f"{name}: third-party signoff needs evidence")
        elif status != "pass":
            errors.append(f"{name}: LVS status {status!r} is not evidence")
        lvs_hash = macro.get("lvs_gds_sha256")
        chip_hash = macro.get("integrated_gds_sha256")
        if not lvs_hash or lvs_hash != chip_hash:
            errors.append(f"{name}: integrated GDS does not match the LVS GDS")
        if macro.get("timing_required") and not macro.get("liberty"):
            errors.append(f"{name}: timed path has no Liberty evidence")
    return errors
