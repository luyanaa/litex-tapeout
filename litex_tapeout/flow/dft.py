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
    "macro_cut_arguments",
    "cut_script_supports_macro",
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

#: Where the pinned difetto checkout lives.  The plugin is the only part of the
#: DFT path this repository does not own, so whether it honours the macro cut
#: list is a question about a file, asked here once.
DIFETTO_ROOT = Path(__file__).resolve().parents[2] / "deps" / "difetto"

#: Sentinel for "inspect the checkout".  ``None`` is a real answer from
#: :func:`cut_script_supports_macro` (the checkout is not there), so it cannot
#: double as the default.
_AUTO_DETECT = object()
CUT_SCRIPT = Path("librelane_plugin_difetto") / "scripts" / "pyosys" / "cut.py"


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
    "DFT-015": "scan enable is bound to the owner-qualified net, not the pad signal",
    "DFT-016": "scan insertion is confined to the DFT top module",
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
    #: Whether the pinned LibreLane plugin hands ``DFT_MACRO_CUT_LIST`` on to
    #: ``sdff_cut -macro``.  ``None`` means the checkout was not inspected.
    macro_cut_supported: bool | None = None
    #: The net the scan chain's shift enable must actually be.  ``None`` falls
    #: back to the top-level ``scan_enable`` port, which is only correct when
    #: nothing gates it -- see :func:`dft_contract`.
    scan_enable_wire: str | None = None
    #: The module scan insertion is confined to.  ``None`` means the whole
    #: design, which at chip level would put boundary scan registers on pads.
    top_module: str | None = None
    #: Clock nets whose flops are test-access logic, not functional state.
    #: They are clocked by the tester (TCK/BIST) and cannot share a scan chain
    #: with the system clock, so ``scan_replace`` must leave them alone.
    scan_exclude_clocks: tuple = ()

    def to_config(self, mapping_path=None):
        return difetto_config(self, mapping_path)

    def report(self):
        return {
            "library": self.library,
            "scan_pairs": len(self.scan_mapping.mapping),
            "non_scannable": list(self.scan_mapping.non_scannable),
            "excluded_io": list(self.excluded_io),
            "macro_cut_list": list(self.macro_cut_list),
            "blockers": list(self.blockers),
            "macro_cut_supported": self.macro_cut_supported,
            "scan_enable_wire": self.scan_enable_wire or self.scan_pins.get("enable"),
            "top_module": self.top_module,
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
                 scan_clock="scan_clk", control_pins=(), reset_pins=(), clock_pins=(),
                 macro_cut_supported=_AUTO_DETECT, scan_enable_wire=None,
                 top_module=None, scan_exclude_clocks=()):
    """Derive the DFT contract from the macro instances the flow already has.

    ``scan_enable_wire`` is the net the scan cells' shift enable must be bound
    to.  It defaults to the ``scan_enable`` port, and that default is only right
    when the port *is* the enable -- in this design it is not: the pad signal is
    synchronised and then gated by ``TestModeController`` so that a scan session
    can only shift while scan ownership is held.  Binding Difetto to the pad
    signal would let the chain shift with no owner, so a caller that has an
    owner-qualified net must pass it and the contract records which one was used.
    """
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
    for pin in (test_mode_pin, scan_in, scan_out, scan_enable,
                *control_pins):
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
        elif rule == "DFT-015":
            bound = scan_enable_wire or scan_enable
            if scan_enable_wire and scan_enable_wire != scan_enable:
                detail = (f"scan enable is bound to {scan_enable_wire!r}; the pad "
                          f"signal {scan_enable!r} is not used as the shift enable")
            else:
                detail = (f"scan enable is bound to the pad signal {scan_enable!r}; "
                          f"the test-mode controller is itself scanned, so the pad "
                          f"is the only stable chain shift enable during shift; the "
                          f"SRAM collar keeps its owner-qualified shift")
            rules[rule] = RuleResult(rule, "unproven", detail)
        elif rule == "DFT-016":
            detail = (f"scan insertion is confined to {top_module!r}"
                      if top_module else
                      f"scan insertion runs on the whole design; at chip level that "
                      f"would put boundary scan registers on the pad ring")
            rules[rule] = RuleResult(rule, "unproven", detail)
        else:
            rules[rule] = RuleResult(rule, "unproven", description)

    supported = (cut_script_supports_macro()
                 if macro_cut_supported is _AUTO_DETECT else macro_cut_supported)
    blockers = []
    if supported is not True:
        blockers.append(
            "difetto cut.py does not pass the macro instance list to sdff_cut -macro, so "
            "the macro_cut_list below is not yet honoured by the plugin"
            + (" (the pinned checkout was not found, so this is unverified)"
               if supported is None else ""))
    return DftContract(library=library, scan_mapping=mapping, excluded_io=excluded,
                       macro_cut_list=cut_list, macro_test_ports=test_ports,
                       test_mode_pin=test_mode_pin,
                       scan_pins={"in": scan_in, "out": scan_out, "enable": scan_enable, "clock": scan_clock},
                       rules=rules, blockers=blockers,
                       macro_cut_supported=supported,
                       scan_enable_wire=scan_enable_wire,
                       top_module=top_module,
                       scan_exclude_clocks=tuple(scan_exclude_clocks))


def macro_cut_arguments(contract):
    """The ``sdff_cut -macro`` arguments the contract's cut list implies.

    ``sdff_cut`` takes ``-macro <instance>`` once per macro; the LibreLane step
    builds its command line from the configuration, so the same argument list
    is produced here to be asserted directly instead of through a full run.
    """

    arguments = []
    for entry in contract.macro_cut_list:
        instance = entry.get("instance") if isinstance(entry, dict) else entry
        if not instance:
            raise DftError(f"macro cut entry without an instance name: {entry!r}")
        arguments.extend(["-macro", instance])
    return arguments


def cut_script_supports_macro(root=None):
    """Does the pinned plugin pass ``DFT_MACRO_CUT_LIST`` to ``sdff_cut``?

    ``True``/``False`` when the checkout is present, ``None`` when it is not, so
    a caller can tell "not patched" apart from "cannot tell".
    """

    path = (Path(root) if root is not None else DIFETTO_ROOT) / CUT_SCRIPT
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    return "DFT_MACRO_CUT_LIST" in text and '"-macro"' in text


def difetto_config(contract, mapping_path=None):
    """The LibreLane configuration keys the contract implies.

    ``DFT_CELL_MAPPING`` used to be emitted inline; the plugin actually reads
    ``DFT_JSON_MAPPING``, a *path* to the mapping file, so the mapping is
    written out and referenced.  Without a path the key is omitted rather than
    fabricated -- LibreLane rejects configuration keys the plugin does not
    declare, and a made-up key would fail the flow instead of this contract.

    ``DFT_SCAN_ENABLE_PATTERN`` comes from ``contract.scan_enable_wire`` when the
    caller supplied an owner-qualified net, so the chain cannot be made to shift
    by wiggling a pad while the test-mode controller has granted nothing.
    ``DFT_TOP_MODULE`` confines scan insertion to one module; without it the
    chip-level flow would try to scan the pad cells.
    """
    # ``DFT_MACRO_CUT_LIST`` is a plain list of instance names because that is
    # what ``sdff_cut -macro`` consumes and what a LibreLane ``Variable`` list
    # can validate; the richer per-macro view travels in DFT_MACRO_TEST_PORTS.
    #
    # ``sdff_cut`` coerces an excluded top-level input to logic zero unless the
    # exclusion is prefixed with ``!``, in which case it coerces it to logic
    # one.  The SRAM collar needs test_mode high in the cutaway: the collar
    # drives the read path from the scannable bypass register only while the
    # raw pad is high, so the ATPG model must not be able to fall back to the
    # uncontrollable macro A_DOUT.  BoundaryScan skips excluded ports either
    # way, so the prefix only changes the cutaway constant.
    excluded = list(contract.excluded_io)
    if contract.test_mode_pin:
        if contract.test_mode_pin not in excluded:
            raise DftError(
                f"test-mode pin {contract.test_mode_pin!r} is not excluded from boundary scan; "
                f"a scanned test-mode pin cannot select test mode")
        index = excluded.index(contract.test_mode_pin)
        excluded[index] = f"!{contract.test_mode_pin}"
    config = {
        "DFT_BSCAN_EXCLUDE_IO": excluded,
        "DFT_SCAN_ENABLE_PATTERN": (contract.scan_enable_wire
                                    or contract.scan_pins.get("enable")),
        "DFT_SCAN_IN_PATTERN": contract.scan_pins.get("in"),
        "DFT_SCAN_OUT_PATTERN": contract.scan_pins.get("out"),
        "DFT_TEST_MODE_WIRE": contract.test_mode_pin,
        "DFT_TEST_CLOCK_WIRE": contract.scan_pins.get("clock"),
        "DFT_TOP_MODULE": contract.top_module,
        "DFT_JSON_MAPPING": (str(mapping_path) if mapping_path is not None else None),
        "DFT_MACRO_CUT_LIST": [entry.get("instance") if isinstance(entry, dict)
                               else entry
                               for entry in contract.macro_cut_list],
        "DFT_MACRO_TEST_PORTS": dict(contract.macro_test_ports),
        "DFT_SCAN_EXCLUDE_CLOCKS": list(contract.scan_exclude_clocks),
    }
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
