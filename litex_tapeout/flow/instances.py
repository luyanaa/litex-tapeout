#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

from decimal import Decimal
from pathlib import Path

from litex_tapeout.ip.macro import _check_master_consistency, load_instances


_DEVICE_PEX_CODE = "PEX-001"


def load_analog_instances(manifests):
    """Load all analog manifests through the canonical typed schema."""
    instances = tuple(
        instance
        for manifest in manifests or ()
        for instance in load_instances(Path(manifest).resolve())
    )
    _check_master_consistency(instances)
    return instances


def generated_macro_views(config, instances):
    """Resolve normalized LibreLane views and check their instance inventory."""
    macros = config.get("MACROS") or {}
    expected = {}
    for instance in instances:
        expected.setdefault(instance.macro.cell, {})[instance.name] = instance

    views = {}
    errors = []
    for master, declared in expected.items():
        configured = macros.get(master)
        if configured is None:
            errors.append(f"{master}: no generated MACROS view mapping")
            continue

        master_views = {}
        for key in ("gds", "lef", "lib"):
            paths = tuple(_paths(getattr(configured, key, None)))
            if key in {"gds", "lef"} and not paths:
                errors.append(f"{master}: generated {key.upper()} view mapping is empty")
            for path in paths:
                if not path.is_file():
                    errors.append(f"{master}: generated {key.upper()} view is missing: {path}")
            master_views[key] = paths
        if len(master_views["gds"]) != 1:
            errors.append(
                f"{master}: expected exactly one normalized GDS view, "
                f"found {len(master_views['gds'])}"
            )

        configured_instances = getattr(configured, "instances", {}) or {}
        missing = sorted(set(declared) - set(configured_instances))
        extra = sorted(set(configured_instances) - set(declared))
        errors.extend(
            f"{master}: manifest instance {name} is absent from MACROS"
            for name in missing
        )
        errors.extend(
            f"{master}: uncontracted MACROS instance {name}" for name in extra
        )
        for name in sorted(set(declared) & set(configured_instances)):
            instance = declared[name]
            placement = configured_instances[name]
            expected_location = tuple(Decimal(str(value)) for value in instance.location)
            if _location(placement) != expected_location:
                errors.append(
                    f"{name}: MACROS placement differs from the canonical manifest"
                )
            if _orientation(getattr(placement, "orientation", None)) != _orientation(
                instance.orientation
            ):
                errors.append(
                    f"{name}: MACROS orientation differs from the canonical manifest"
                )
        views[master] = master_views

        requires_liberty = any(
            instance.macro.timing_paths or "liberty" in instance.macro.views
            for instance in declared.values()
        )
        if requires_liberty and not master_views["lib"]:
            errors.append(f"{master}: a generated Liberty view is required")
    return views, errors


def generated_liberty_errors(macro, paths):
    """Check distinct configured Liberty alternatives and identify the first failure."""
    from litex_tapeout.verify.liberty import liberty_content_errors

    seen = set()
    for path in paths:
        path = Path(path).resolve()
        if path in seen:
            continue
        seen.add(path)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as error:
            return [f"TIM-002: generated Liberty {path} could not be read: {error}"]
        errors = liberty_content_errors(macro, text)
        if errors:
            return [
                f"{error.partition(':')[0]}: generated Liberty {path}: "
                f"{error.partition(':')[2].strip()}"
                for error in errors
            ]
    return []


def unique_paths(paths):
    """Preserve configured view order while removing repeated file paths."""
    return tuple(dict.fromkeys(Path(path).resolve() for path in paths))


def has_failed_device_pex_evidence(macro):
    return any(
        record.id == _DEVICE_PEX_CODE
        and record.scope == "device_pex"
        and record.status == "failed"
        for record in macro.evidence
    )


def partition_macro_errors(errors, *, defer_device_pex=False):
    """Separate the recorded device-inventory failure from integration blockers."""
    signoff = []
    blocking = []
    for error in errors:
        code = error.partition(":")[0]
        if defer_device_pex and code == _DEVICE_PEX_CODE:
            signoff.append(error)
        else:
            blocking.append(error)
    return tuple(blocking), tuple(signoff)


def _paths(value):
    if value is None:
        return
    if isinstance(value, dict):
        for child in value.values():
            yield from _paths(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _paths(child)
    else:
        yield Path(value).resolve()


def _location(instance):
    location = getattr(instance, "location", None)
    if location is None:
        return None
    return tuple(Decimal(str(value)) for value in location)


def _orientation(value):
    aliases = {
        "R0": "N", "R90": "W", "R180": "S", "R270": "E",
        "MX": "FS", "MY": "FN", "MXR90": "FW", "MYR90": "FE",
    }
    value = getattr(value, "value", value)
    return aliases.get(str(value), str(value)) if value is not None else None
