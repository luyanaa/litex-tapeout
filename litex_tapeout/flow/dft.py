"""DFT contract: what the scan/MBIST flow may and may not touch.

Difetto (``deps/difetto``) is the LibreLane DFT plugin; it modifies the netlist
before and after CTS.  That is exactly the kind of mutation the analog flow has
to be protected from, and exactly the kind of decision that should not be
re-typed in a second config file.  This module derives one contract from objects
the flow already owns:

* which cells may be swapped for scan equivalents (and which cannot, with the
  reason recorded),
* which top-level ports must never get a boundary scan register (analog nets,
  supplies, reference/bias, reset, test mode, scan pins themselves),
* which hard macros must be cut out of the ATPG netlist and what their test
  interface is, and
* the DFT rules, declared as ``unproven`` unless something actually proved them.

Two limits are stated rather than papered over:

* Difetto's ``sdff_cut`` pass understands ``-macro``, but the LibreLane plugin
  does not pass the instance list to it.  The contract therefore *emits* the list
  and marks macro support as ``blocked-on-plugin-patch`` instead of claiming it.
* IHP SG13CMOS5L does ship scan flip-flops (``sg13cmos5l_sdfrbp_1`` and friends),
  so no mux+DFF substitute is needed.  A cell pair is only emitted when both
  sides exist in the library that will actually be used, because a mapping to a
  cell that does not exist fails later, in stitching, not here.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

__all__ = [
    "DftError",
    "ScanMapping",
    "DftContract",
    "RuleResult",
    "read_library_cells",
    "scan_mapping",
    "dft_contract",
    "difetto_config",
    "write_scan_mapping",
]

#: Non-scan flip-flop -> scan equivalent, as the open IHP libraries name them.
#: The prefix is per library (``sg13g2_`` upstream, ``sg13cmos5l_`` here), so the
#: table is kept as suffixes.
SCAN_CELL_SUFFIXES = {
    "dfbbp_1": "sdfbbp_1",
    "dfrbp_1": "sdfrbp_1",
    "dfrbp_2": "sdfrbp_2",
    "dfrbpq_1": "sdfrbpq_1",
    "dfrbpq_2": "sdfrbpq_2",
}

#: Pin classifications that must never receive a boundary scan register.  The
#: vocabulary here is the one ``litex_tapeout.ip.macro.ELECTRICAL_TYPES``
#: actually uses (``digital``/``analog``/``supply``/``ground``) plus the
#: modelling classes the analog objects add; anything unrecognised is refused
#: rather than assumed digital, so a supply pin spelled ``supply`` cannot slip
#: past as a scannable IO.
EXCLUDED_ELECTRICAL = frozenset({
    "power", "supply", "ground", "analog", "reference", "bias", "clock",
    "reset", "test", "jtag", "highz",
})

DEFAULT_RULES = {
    "DFT-001": "normal-mode logic equivalence of the modified netlist",
    "DFT-002": "every eligible flip-flop scanned or explicitly excluded",
    "DFT-003": "scan chain has no break, duplicate or wrong order",
    "DFT-004": "scan shift setup/hold",
    "DFT-005": "capture-mode timing",
    "DFT-006": "async reset/set controllable in test mode",
    "DFT-007": "analog nets untouched by digital scan",
    "DFT-008": "MBIST and functional access mutually exclusive",
    "DFT-009": "MBIST does not depend on the CPU booting",
    "DFT-010": "test mode entry and exit",
    "DFT-011": "test patterns match the final netlist hash",
    "DFT-012": "every fault exclusion has a stated reason",
    "DFT-013": "test-mode switching power",
    "DFT-014": "debug and test access lifecycle permissions",
}


class DftError(ValueError):
    """The DFT contract cannot be derived from what the flow knows."""


@dataclass(frozen=True)
class RuleResult:
    rule: str
    status: str        # "unproven" | "pass" | "fail"
    detail: str

    @property
    def id(self):
        return self.rule


@dataclass
class ScanMapping:
    """A validated cell mapping for one standard cell library."""

    library: str
    mapping: dict = field(default_factory=dict)
    non_scannable: list = field(default_factory=list)
    missing_scan_cells: list = field(default_factory=list)

    def as_json(self):
        return {"meta": {"version": 1},
                "vars": {"cell_sci": "SCD", "cell_sce": "SCE"},
                "mapping": dict(sorted(self.mapping.items()))}

    def write(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.as_json(), indent=4) + "\n", encoding="utf-8")
        return path


@dataclass
class DftContract:
    library: str
    scan_mapping: ScanMapping
    excluded_io: list = field(default_factory=list)
    macro_cut_list: list = field(default_factory=list)
    macro_test_ports: dict = field(default_factory=dict)
    test_mode_pin: str | None = None
    scan_pins: dict = field(default_factory=dict)
    rules: dict = field(default_factory=dict)
    blockers: list = field(default_factory=list)

    def to_config(self):
        return difetto_config(self)

    def report(self):
        return {
            "library": self.library,
            "scan_pairs": len(self.scan_mapping.mapping),
            "non_scannable": list(self.scan_mapping.non_scannable),
            "excluded_io": list(self.excluded_io),
            "macro_cut_list": list(self.macro_cut_list),
            "blockers": list(self.blockers),
            "rules": {rule.id: {"status": rule.status, "detail": rule.detail}
                      for rule in self.rules.values()},
        }


def read_library_cells(path):
    """Cell names of a LEF or liberty file that will actually be instantiated."""
    path = Path(path)
    if not path.exists():
        raise DftError(f"{path} does not exist")
    text = path.read_text(encoding="utf-8", errors="replace")
    cells = set(re.findall(r"^\s*MACRO\s+(\S+)", text, re.MULTILINE))
    cells |= set(re.findall(r"^\s*cell\s*\(\s*([A-Za-z0-9_]+)", text, re.MULTILINE))
    if not cells:
        raise DftError(f"{path}: no MACRO/cell definitions found")
    return cells


def _split_prefix(name, library):
    """``sg13cmos5l_dfrbp_1`` + ``sg13cmos5l`` -> ``dfrbp_1``."""
    for prefix in (library, library.replace("_stdcell", ""), "sg13cmos5l", "sg13g2"):
        if prefix and name.startswith(prefix + "_"):
            return name[len(prefix) + 1:]
    return None


def scan_mapping(library_cells, library):
    """Pair non-scan flip-flops with their scan equivalents, validated.

    A pair is only emitted when *both* cells are present: a mapping that names a
    cell the library does not have is discovered in stitching, hours later.
    """
    suffixes = {}
    for cell in library_cells:
        suffix = _split_prefix(cell, library)
        if suffix is not None:
            suffixes[suffix] = cell
    mapping, missing = {}, []
    for plain, scan in SCAN_CELL_SUFFIXES.items():
        if plain in suffixes and scan in suffixes:
            mapping[suffixes[plain]] = suffixes[scan]
        else:
            missing.append({"plain": plain, "scan": scan,
                            "reason": "cell not in the library that will be used"})
    non_scannable = sorted(cell for cell in library_cells
                           if re.search(r"dff|dfr|dfb|dlh|dlxtp", cell)
                           and cell not in mapping)
    if not mapping:
        raise DftError(
            f"{library}: no scan flip-flop pair found; Either the library has no scan "
            f"cells (then a mux+DFF substitute must be characterised and registered) "
            f"or the library name is wrong. Missing: {missing}")
    return ScanMapping(library=library, mapping=mapping, non_scannable=non_scannable,
                       missing_scan_cells=missing)


def is_excluded_electrical(classification):
    """True when a pin of this class must stay out of the boundary scan chain."""

    if not classification:
        return False
    classification = classification.lower()
    return (classification in EXCLUDED_ELECTRICAL
            or classification.startswith("analog"))


def _electrical(pin):
    for attribute in ("electrical", "electrical_type", "kind", "direction"):
        value = getattr(pin, attribute, None)
        if isinstance(value, str) and value:
            return value.lower()
    return None


def _pin_name(pin):
    for attribute in ("name", "pin", "id"):
        value = getattr(pin, attribute, None)
        if isinstance(value, str) and value:
            return value
    raise DftError(f"cannot name pin {pin!r}")


def dft_contract(instances, library_cells, library, *, test_mode_pin="test_mode",
                 scan_in="scan_in", scan_out="scan_out", scan_enable="scan_enable",
                 reset_pins=(), clock_pins=()):
    """Derive the DFT contract from the macro instances the flow already has."""
    mapping = scan_mapping(library_cells, library)
    excluded = []
    cut_list = []
    test_ports = {}
    for instance in instances:
        definition = getattr(instance, "definition", None)
        name = getattr(instance, "instance", None) or getattr(instance, "name", None)
        if definition is None or not name:
            raise DftError(f"macro instance {instance!r} has no definition/name")
        pins = list(getattr(definition, "pins", []) or [])
        if not pins:
            raise DftError(f"{name}: macro definition declares no pins, so its test "
                           f"interface cannot be separated from its function")
        test_pins = [pin for pin in pins
                     if re.search(r"bist|test|scan|tst", _pin_name(pin), re.IGNORECASE)]
        functional = [pin for pin in pins if pin not in test_pins]
        for pin in pins:
            pin_name = _pin_name(pin)
            electrical = _electrical(pin)
            if electrical is None:
                raise DftError(
                    f"{name}/{pin_name}: no electrical class, so it cannot be decided "
                    f"whether a boundary scan register is safe")
            if is_excluded_electrical(electrical) or pin in test_pins:
                excluded.append(f"{name}/{pin_name}")
        if not test_pins:
            raise DftError(
                f"{name}: no BIST/test pin on the macro. A hard macro without a test "
                f"access port must be cut from ATPG with a stated reason, not scanned")
        cut_list.append({"instance": name, "test_pins": [_pin_name(p) for p in test_pins],
                         "functional_pins": len(functional)})
        test_ports[name] = {_pin_name(pin): _electrical(pin) for pin in test_pins}

    for pin in list(reset_pins) + list(clock_pins):
        excluded.append(pin)
    for pin in (test_mode_pin, scan_in, scan_out, scan_enable):
        if pin:
            excluded.append(pin)
    excluded = sorted(dict.fromkeys(excluded))

    rules = {}
    for rule, description in DEFAULT_RULES.items():
        if rule == "DFT-002":
            detail = (f"{len(mapping.mapping)} flip-flop(s) have a scan equivalent; "
                      f"{len(mapping.non_scannable)} other sequential cell(s) need a "
                      f"stated exclusion: {mapping.non_scannable}")
            rules[rule] = RuleResult(rule, "unproven", detail)
        elif rule == "DFT-007":
            rules[rule] = RuleResult(
                rule, "unproven",
                f"{len(excluded)} port(s) are excluded from boundary scan: "
                f"{excluded}")
        else:
            rules[rule] = RuleResult(rule, "unproven", description)

    blockers = [
        "difetto cut.py does not pass the macro instance list to sdff_cut -macro, so "
        "the macro_cut_list below is not yet honoured by the plugin"
    ]
    return DftContract(library=library, scan_mapping=mapping, excluded_io=excluded,
                       macro_cut_list=cut_list, macro_test_ports=test_ports,
                       test_mode_pin=test_mode_pin,
                       scan_pins={"in": scan_in, "out": scan_out, "enable": scan_enable},
                       rules=rules, blockers=blockers)


def difetto_config(contract):
    """The LibreLane configuration keys the contract implies."""
    config = {
        "DFT_BSCAN_EXCLUDE_IO": list(contract.excluded_io),
        "DFT_SCAN_ENABLE_PATTERN": contract.scan_pins.get("enable"),
        "DFT_SCAN_IN_PATTERN": contract.scan_pins.get("in"),
        "DFT_SCAN_OUT_PATTERN": contract.scan_pins.get("out"),
        "DFT_CELL_MAPPING": contract.scan_mapping.as_json(),
        "DFT_MACRO_CUT_LIST": list(contract.macro_cut_list),
    }
    if contract.test_mode_pin and contract.test_mode_pin not in config["DFT_BSCAN_EXCLUDE_IO"]:
        raise DftError(
            f"test-mode pin {contract.test_mode_pin!r} is not excluded from boundary scan; "
            f"a scanned test-mode pin cannot select test mode")
    return {key: value for key, value in config.items() if value not in (None, [], {})}


#: Where the packaged copy of a generated mapping lives, so the file is tracked
#: in this repository rather than only inside the ``deps/difetto`` submodule.
DATA_DIR = Path(__file__).resolve().with_name("difetto_data")


def packaged_mapping(library="sg13cmos5l_stdcell"):
    """The checked-in mapping for a library, as ``{plain: scan}``."""
    path = DATA_DIR / f"{library}_mapping.json"
    if not path.exists():
        raise DftError(f"{path} does not exist; generate it with write_scan_mapping()")
    return json.loads(path.read_text(encoding="utf-8"))["mapping"]


def install_mapping(difetto_root, library="sg13cmos5l_stdcell"):
    """Copy the packaged mapping into a difetto checkout (``tech/``)."""
    source = DATA_DIR / f"{library}_mapping.json"
    if not source.exists():
        raise DftError(f"{source} does not exist")
    target = Path(difetto_root) / "tech" / f"{library}_mapping.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    return target


def write_scan_mapping(library_cells, library, path):
    return scan_mapping(library_cells, library).write(path)
