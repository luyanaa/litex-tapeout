#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import hashlib
from pathlib import Path

from litex_tapeout.ip.registry import PROCESSES, compatible
from litex_tapeout.ip.views.liberty import liberty_class


def evidence_errors(contract, source_root, target_pdk, liberty_text):
    errors = []
    macro_pdk = contract.get("pdk")
    if not compatible(macro_pdk, target_pdk):
        errors.append(f"IP-001: macro PDK {macro_pdk} is not compatible with target {target_pdk}")
    for key in ("schematic_spice", "pex_spice", "gds"):
        if not _exists(contract, source_root, key):
            errors.append(f"IP-002: missing {key}")
    layout_cell = contract.get("views", {}).get("layout", {}).get("cell", contract.get("gds_cell"))
    if layout_cell and contract.get("gds_cell") and layout_cell != contract["gds_cell"]:
        errors.append(f"IP-003: layout cell {layout_cell} does not match GDS cell {contract['gds_cell']}")
    voltage = contract.get("electrical", {}).get("vdd")
    limits = PROCESSES.get(macro_pdk, {}).get("vdd")
    if voltage is not None and limits and not limits[0] <= voltage <= limits[1]:
        errors.append(f"PWR-002: VDD {voltage} V is outside {limits}")
    kind = liberty_class(contract.get("pin_class", {}), contract.get("timing_paths", False))
    if kind == "interface_only" and "timing (" in liberty_text:
        errors.append("TIM-001: interface_only Liberty contains a timing arc")
    if contract.get("timing_paths") and "timing (" not in liberty_text:
        errors.append("TIM-001: digital timing path has no Liberty timing arc")
    expected = contract.get("gds_sha256")
    if not expected:
        errors.append("EVD-001: no GDS hash is recorded")
    else:
        actual = hashlib.sha256(_path(contract, source_root, "gds").read_bytes()).hexdigest()
        if actual != expected:
            errors.append("EVD-001: recorded GDS hash does not match the layout file")
    return errors


def _exists(contract, source_root, key):
    try:
        return _path(contract, source_root, key).is_file()
    except (KeyError, FileNotFoundError):
        return False


def _path(contract, source_root, key):
    path = Path(contract[key])
    if path.is_file():
        return path
    rooted = Path(contract.get("source_root", source_root)) / path
    if rooted.is_file():
        return rooted
    candidate = Path(source_root) / path
    if candidate.is_file():
        return candidate
    raise FileNotFoundError(path)
