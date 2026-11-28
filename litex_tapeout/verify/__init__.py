"""First-cut macro legality checks."""

from litex_tapeout.verify.connectivity import connectivity_errors
from litex_tapeout.verify.crossview import physical_errors
from litex_tapeout.verify.evidence import evidence_errors


def check_macro(contract, source_root, target_pdk, geometry, lef, schematic, pex, liberty):
    return (
        evidence_errors(contract, source_root, target_pdk, liberty)
        + connectivity_errors(contract, schematic, pex)
        + physical_errors(lef, geometry, contract.get("pin_class", {}))
    )
