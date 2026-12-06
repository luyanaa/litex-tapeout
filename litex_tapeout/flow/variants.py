"""One generated LibreLane flow, two variants: DFT off and DFT on.

The repository must not grow two divergent copies of the same Classic flow just
because structural DFT is optional.  So the base configuration stays DFT-free
(it is the flow that has always run), and the DFT variant is *derived* from it
plus a :class:`~litex_tapeout.flow.dft.DftContract`.  Two consequences are
enforced here rather than documented:

* the base config may not already carry DFT keys -- otherwise there would be
  two sources of truth and the two variants would silently drift;
* the enabled variant cannot be produced without a contract, and its boundary
  scan exclusions are the contract's exclusions, so an analog pin cannot reach
  the boundary scan register through a hand-written list.

The MBIST entry carries the operation count of the March sequence actually
implemented in ``sim/sram/march.py``, so the flow configuration and the test
that runs against the macro cannot disagree.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml

from .dft import DftError, difetto_config

__all__ = [
    "FlowVariant",
    "BASE_NAME",
    "MAPPING_NAME",
    "MBIST_NAME",
    "DFT_NAME",
    "DFT_KEYS",
    "dft_keys",
    "base_config",
    "variants",
    "write_variants",
]

BASE_NAME = "config.yaml"
DFT_NAME = "config.dft.yaml"

#: Keys the DFT variant is allowed to add.  Anything else would mean the two
#: variants differ in more than structural test, which is what this module
#: exists to prevent.
DFT_KEYS = frozenset({
    "DFT_BSCAN_EXCLUDE_IO",
    "DFT_SCAN_ENABLE_PATTERN",
    "DFT_SCAN_IN_PATTERN",
    "DFT_SCAN_OUT_PATTERN",
    "DFT_SCAN_EXCLUDE_CLOCKS",
    "DFT_JSON_MAPPING",
    "DFT_TEST_MODE_WIRE",
    "DFT_TEST_CLOCK_WIRE",
    "DFT_TOP_MODULE",
    "DFT_MACRO_CUT_LIST",
    "DFT_MACRO_TEST_PORTS",
    "SYNTH_WRITE_NOATTR",
    "meta",
})


def dft_keys(config):
    """The DFT-owned keys present in ``config`` (case-insensitive prefix)."""

    return sorted(key for key in config if str(key).upper().startswith("DFT"))


def base_config(config):
    """The DFT-free base: refuses a config that already has DFT keys."""

    present = dft_keys(config)
    if present:
        raise DftError(
            "the base flow config already carries DFT keys "
            f"{present}; the DFT variant must be derived from a DFT-free base"
        )
    return dict(config)


def _mbist(words, contract):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sim" / "sram"))
    from march import march_c_minus, operation_count  # noqa: PLC0415

    ops = operation_count(words, 10)
    assert sum(1 for _ in march_c_minus(words)) == 6 * words
    return {
        "algorithm": "march-c-minus",
        "words": words,
        "operations_per_macro": ops,
        "operations_total": ops * len(contract.macro_cut_list),
        "macros": sorted(entry["instance"] for entry in contract.macro_cut_list),
    }


@dataclass(frozen=True)
class FlowVariant:
    """One LibreLane configuration plus the name it is written under."""

    name: str
    enabled: bool
    config: dict
    filename: str

    def as_yaml(self):
        return yaml.safe_dump(self.config, sort_keys=False)


MAPPING_NAME = "scan_mapping.json"
MBIST_NAME = "mbist_plan.json"


def variants(base, contract=None, *, sram_words=1024, mapping_path=None):
    """Derive ``(dft off, dft on)`` from one DFT-free base configuration."""

    base = base_config(base)
    off = FlowVariant("base", False, dict(base), BASE_NAME)
    if contract is None:
        raise DftError("the DFT variant needs a DftContract, not a hand-written list")
    if mapping_path is None:
        raise DftError(
            "the DFT variant needs the path the scan cell mapping is written to; "
            "the plugin reads DFT_JSON_MAPPING as a file, not inline JSON")
    added = difetto_config(contract, mapping_path)
    unknown = set(added) - DFT_KEYS
    if unknown:
        raise DftError(f"difetto_config produced keys this module does not own: {unknown}")
    enabled = dict(base)
    enabled.update(added)
    metadata = dict(enabled.get("meta", {}))
    metadata["flow"] = "DifettoPNR"
    enabled["meta"] = metadata
    # Difetto consumes keep/dont_touch/scan exclusions from synthesis output.
    enabled["SYNTH_WRITE_NOATTR"] = False
    on = FlowVariant("dft", True, enabled, DFT_NAME)

    # Only meta.flow and attribute preservation may override existing values;
    # allowing arbitrary changes to all DFT_KEYS would hide unrelated drift.
    for key, value in base.items():
        expected = value
        if key == "meta":
            expected = {**value, "flow": "DifettoPNR"}
        elif key == "SYNTH_WRITE_NOATTR":
            expected = False
        if on.config[key] != expected:  # pragma: no cover - defensive
            raise DftError(f"DFT variant changed the base value of {key!r}")
    return off, on


def write_variants(base, out_dir, contract=None, *, sram_words=1024):
    """Write variants, scan mapping and MBIST sidecar; return ``{name: path}``."""

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    mapping_path = (contract.scan_mapping.write(out_dir / MAPPING_NAME)
                    if contract is not None else None)
    paths = {}
    for variant in variants(base, contract, sram_words=sram_words,
                            mapping_path=mapping_path):
        path = out_dir / variant.filename
        path.write_text(variant.as_yaml(), encoding="utf-8")
        paths[variant.name] = path
    # LibreLane's Meta schema does not accept application-specific fields.
    paths["mbist"] = out_dir / MBIST_NAME
    paths["mbist"].write_text(
        json.dumps(_mbist(sram_words, contract), indent=2) + "\n", encoding="utf-8")
    return paths
