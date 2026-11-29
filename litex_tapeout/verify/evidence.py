#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import hashlib

from litex_tapeout.ip.macro import MacroDefinition, _resolve_view_paths, resolve_view_path
from litex_tapeout.ip.registry import PROCESSES, compatible
from litex_tapeout.verify.liberty import liberty_content_errors


def validate_macro_stage(macro, stage="integrate", source_root=None, *, liberty=None):
    """Check that the selected stage has real source artifacts to inspect."""
    if not isinstance(macro, MacroDefinition):
        raise TypeError("validate_macro_stage requires a MacroDefinition")
    if stage not in {"integrate", "signoff"}:
        return [f"{macro.name}: unknown validation stage {stage!r}"]

    required = ["gds", "schematic_spice"]
    if stage == "signoff" and not liberty:
        required.append("liberty")
    errors = []
    for view in required:
        if view not in macro.views:
            errors.append(f"IP-002: missing {view}")
            continue
        try:
            paths = _resolve_view_paths(macro, view, source_root)
        except (KeyError, TypeError, ValueError) as error:
            errors.append(f"IP-002: invalid {view} path: {error}")
            continue
        if not paths:
            errors.append(f"IP-002: {view} has no source paths")
        for path in paths:
            if not path.is_file():
                errors.append(f"IP-002: missing {view} file {path}")

    if "pex_spice" not in macro.views:
        errors.append("PEX-002: missing pex_spice")
    else:
        try:
            paths = _resolve_view_paths(macro, "pex_spice", source_root)
        except (KeyError, TypeError, ValueError) as error:
            errors.append(f"PEX-002: invalid pex_spice path: {error}")
        else:
            if not paths:
                errors.append("PEX-002: pex_spice has no source paths")
            for path in paths:
                if not path.is_file():
                    errors.append(f"PEX-002: missing pex_spice file {path}")

    if macro.timing_paths and "liberty" not in macro.views and not liberty:
        errors.append(f"{macro.name}: timing paths require a Liberty view")
    if stage == "signoff" and not macro.characterization:
        errors.append(f"{macro.name}: signoff requires characterization separate from Liberty")
    return errors


def evidence_errors(macro, source_root=None, target_pdk=None, liberty_text=None):
    """Validate declared evidence against independently measured source artifacts."""
    if not isinstance(macro, MacroDefinition):
        raise TypeError("evidence_errors requires a MacroDefinition")
    errors = []
    target_pdk = macro.pdk if target_pdk is None else target_pdk
    if not compatible(macro.pdk, target_pdk):
        errors.append(f"IP-001: macro PDK {macro.pdk} is not compatible with target {target_pdk}")

    voltage = macro.electrical.get("vdd")
    limits = PROCESSES.get(macro.pdk, {}).get("vdd")
    if voltage is not None and limits and not limits[0] <= voltage <= limits[1]:
        errors.append(f"PWR-002: VDD {voltage} V is outside {limits}")

    if liberty_text is None and "liberty" in macro.views:
        try:
            liberty_text = "\n".join(
                path.read_text(encoding="utf-8")
                for path in _resolve_view_paths(macro, "liberty", source_root)
            )
        except (OSError, KeyError, TypeError, ValueError):
            liberty_text = None
    errors.extend(liberty_content_errors(macro, liberty_text))

    gds_records = [
        record for record in macro.evidence
        if record.artifact_view == "gds" and "sha256" in record.expected
    ]
    if len(gds_records) != 1:
        errors.append("EVD-001: exactly one measured GDS SHA-256 evidence record is required")
    elif "gds" in macro.views:
        record = gds_records[0]
        if record.status not in {"measured", "passed"}:
            errors.append(f"EVD-001: GDS hash evidence status is {record.status!r}, not measured")
        try:
            actual = hashlib.sha256(resolve_view_path(macro, "gds", source_root).read_bytes()).hexdigest()
        except (OSError, KeyError, TypeError, ValueError) as error:
            errors.append(f"EVD-001: could not measure GDS hash: {error}")
        else:
            expected = record.expected["sha256"]
            if actual != expected:
                errors.append("EVD-001: recorded GDS hash does not match the layout file")
    return errors
