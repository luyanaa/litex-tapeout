#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import json
import re
from pathlib import Path

from litex_tapeout.ip.macro import (
    CANONICAL_VIEWS,
    _check_master_consistency,
    _instance_errors,
    _view_path_values,
)


_LIBRELANE_VIEW_NAMES = {
    "gds": "gds",
    "lef": "lef",
    "verilog_blackbox": "vh",
    "liberty": "lib",
}


def emit_librelane(instances, views=None):
    """Emit a parsed LibreLane config from typed macro instances.

    ``views`` may supply generated integration views keyed by logical cell. The
    source MacroDefinition remains unchanged, retaining its raw-IP provenance.
    """
    instances = tuple(instances)
    _check_master_consistency(instances)
    overrides = {} if views is None else dict(views)
    cells = {instance.macro.cell for instance in instances}
    unknown_cells = set(overrides) - cells
    if unknown_cells:
        raise ValueError(f"integration views reference unknown logical masters: {sorted(unknown_cells)}")

    macros = {}
    pdn_connections = []
    seen_instances = set()
    for instance in instances:
        errors = _instance_errors(instance)
        if errors:
            raise ValueError("; ".join(errors))
        if instance.name in seen_instances:
            raise ValueError(f"duplicate macro instance name {instance.name!r}")
        seen_instances.add(instance.name)

        macro = instance.macro
        macro_views = dict(macro.views)
        integration_views = dict(overrides.get(macro.cell, {}))
        aliases = sorted(set(integration_views) - CANONICAL_VIEWS)
        if aliases:
            raise ValueError(f"{macro.cell}: integration view keys must be canonical: {aliases}")
        macro_views.update(integration_views)

        entry = macros.get(macro.cell)
        if entry is None:
            entry = {}
            for canonical_name, librelane_name in _LIBRELANE_VIEW_NAMES.items():
                if canonical_name not in macro_views:
                    continue
                value = _librelane_view(
                    macro,
                    macro_views[canonical_name],
                    canonical_name in integration_views,
                )
                entry[librelane_name] = {"*": value} if canonical_name == "liberty" and not isinstance(value, dict) else value
            entry["instances"] = {}
            macros[macro.cell] = entry
        entry["instances"][instance.name] = {
            "location": list(instance.location),
            "orientation": instance.orientation,
        }

        pdn_connections.extend(_instance_pdn_connections(instance))

    mapping = {
        "MACROS": macros,
        "PDN_MACRO_CONNECTIONS": pdn_connections,
    }
    return {
        "mapping": mapping,
        "config": json.dumps(mapping, indent=2) + "\n",
        "analog_pdn_complete": False,
        "pdn_connections": pdn_connections,
    }


def _librelane_view(macro, value, is_override):
    def emit_path(path):
        path = Path(path)
        if not path.is_absolute():
            if is_override:
                path = path.resolve()
            else:
                root = macro.source_root if macro.source_root is not None else Path.cwd()
                path = root / path
        return str(path)

    if isinstance(value, dict):
        return {
            corner: [emit_path(path) for path in _view_path_values(paths)]
            for corner, paths in value.items()
        }
    return [emit_path(path) for path in _view_path_values(value)]


def _instance_pdn_connections(instance):
    supplies = {}
    for pin in instance.macro.pins:
        if pin.electrical_type in {"supply", "ground"}:
            pair = supplies.setdefault(pin.supply_domain, {})
            pair[pin.electrical_type] = pin

    result = []
    for domain, pair in supplies.items():
        supply_pin = pair["supply"]
        ground_pin = pair["ground"]
        supply_net = instance.connections[supply_pin.name]
        ground_net = instance.connections[ground_pin.name]
        if supply_net.name == ground_net.name:
            raise ValueError(f"{instance.name}: supply_domain {domain!r} binds supply and ground to one net")
        if any(any(character.isspace() for character in token) for token in (
            instance.name, supply_net.name, ground_net.name, supply_pin.lef_name(), ground_pin.lef_name(),
        )):
            raise ValueError(f"{instance.name}: LibreLane PDN tokens cannot contain whitespace")
        result.append(
            f"{re.escape(instance.name)} {supply_net.name} {ground_net.name} "
            f"{re.escape(supply_pin.lef_name())} {re.escape(ground_pin.lef_name())}"
        )
    return result
