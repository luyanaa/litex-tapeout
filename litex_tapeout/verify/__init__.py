"""Unified hard-macro legality checks."""

from pathlib import Path

from litex_tapeout.ip.macro import MacroDefinition, _resolve_view_paths
from litex_tapeout.verify.connectivity import connectivity_errors
from litex_tapeout.verify.crossview import physical_errors
from litex_tapeout.verify.evidence import evidence_errors, validate_macro_stage


def check_macro(
    macro,
    *,
    stage="integrate",
    source_root=None,
    target_pdk=None,
    geometry=None,
    lef=None,
    schematic=None,
    pex=None,
    liberty=None,
):
    """Check one canonical macro definition against its measured views."""
    if not isinstance(macro, MacroDefinition):
        raise TypeError("check_macro requires a MacroDefinition")

    liberty = _view_text(macro, "liberty", source_root, liberty)
    errors = validate_macro_stage(macro, stage, source_root, liberty=liberty)
    if macro.integration == "hierarchical":
        errors.append(f"{macro.name}: hierarchical integration is not in phase 1")
    if macro.integration == "island" and macro.keepout_um <= 0:
        errors.append(f"{macro.name}: an analog island requires a positive keepout")
    if macro.behavioral_source == "liberty":
        errors.append(f"{macro.name}: Liberty is a timing boundary, not an analog behavioral model")

    schematic = _view_text(macro, "schematic_spice", source_root, schematic)
    pex = _view_text(macro, "pex_spice", source_root, pex)
    lef = _view_text(macro, "lef", source_root, lef)

    errors.extend(evidence_errors(macro, source_root, target_pdk, liberty))
    errors.extend(connectivity_errors(macro, schematic, pex))
    if geometry is None or lef is None:
        errors.append("PHY-001: integration requires measured GDS geometry and LEF text")
    else:
        errors.extend(
            physical_errors(
                lef,
                geometry,
                pins=macro.pins,
                cell=macro.cell,
                gds_cell=macro.gds_cell,
            )
        )
    return errors


def _view_text(macro, view, source_root, supplied):
    if supplied is not None:
        if isinstance(supplied, Path):
            try:
                return supplied.read_text(encoding="utf-8")
            except OSError:
                return None
        return str(supplied)
    if view not in macro.views:
        return None
    try:
        return "\n".join(
            path.read_text(encoding="utf-8")
            for path in _resolve_view_paths(macro, view, source_root)
        )
    except (OSError, KeyError, TypeError, ValueError):
        return None


__all__ = ["check_macro", "validate_macro_stage"]
