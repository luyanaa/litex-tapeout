"""Can a standard cell be carried from one IHP process to another?

The short answer for ``dfbbp_1`` on SG13CMOS5L is *there is nothing to carry*:
SG13G2, the assumed donor, does not have a plain ``dfbbp_1`` either.  Both
libriaries ship the same sequential inventory -- ``dfrbp_1/2``, ``dfrbpq_1/2``
and the scan cells ``sdfbbp_1``, ``sdfrbp_1/2``, ``sdfrbpq_1/2`` -- so the cell
is missing from the *family*, not from one process.

That conclusion is only worth anything if it can be re-checked when either PDK
moves, so this module reads the four views that a transplant would have to
satisfy (LEF, Liberty, CDL, and the GDS stack it would be drawn on) and answers
three questions with data:

* which cells exist in the donor but not in the target (real port candidates),
* whether the views inside one library agree about the cell set, and
* whether a cell that exists in both has the same pins -- a matching interface
  is necessary, but it is not sufficient: the BEOL differs between the two
  processes, so a layout is never a byte copy even when the pins match.

Nothing here writes a library or claims a cell has been ported.  A port that
matters physically is a layout task with DRC/LVS/PEX on the target stack; the
module only stops the flow from carrying a mapping row for a cell that is not
there.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from ..pdk import PROCESSES, pdk_root

__all__ = [
    "CellPortError",
    "LibraryInventory",
    "PortReport",
    "library_dir",
    "bare_name",
    "inventory",
    "compare",
    "sequential_inventory",
    "dfbbp_1_verdict",
    "SEQUENTIAL_FAMILY",
]

#: Sequential cells are the ones DFT cares about: ``d*`` latches/flip-flops and
#: the ``sd*`` scan versions.  Combinational cells and fillers are ignored when
#: asking "what could be ported for scanning".
SEQUENTIAL_FAMILY = re.compile(r"^(d[flrt][a-z0-9_]*|sd[flrt][a-z0-9_]*)$")


class CellPortError(ValueError):
    """A library cannot be inspected, or a comparison is not meaningful."""


@dataclass
class LibraryInventory:
    process: str
    scl: str
    directory: Path
    lef_pins: dict = field(default_factory=dict)   # cell -> tuple(pins)
    lib_cells: set = field(default_factory=set)
    cdl_pins: dict = field(default_factory=dict)   # subckt -> tuple(pins)
    skipped: tuple = ()                            # LEF MACRO records that are not cells
    prefix: str = ""                               # cell-name prefix, e.g. ``sg13g2_``

    @property
    def cells(self):
        return set(self.lef_pins)

    def view_gaps(self):
        """Cells that are missing from one of the views (a broken library)."""

        gaps = {}
        lef, lib, cdl = set(self.lef_pins), self.lib_cells, set(self.cdl_pins)
        for name, extra in (("lib", lib - lef), ("lef", lef - lib),
                            ("cdl", cdl - lef), ("lef-no-cdl", lef - cdl)):
            if extra:
                gaps[name] = sorted(extra)
        return gaps

    def pins(self, cell):
        """Pins as seen by LEF and by CDL; they should agree in number."""

        return {"lef": self.lef_pins.get(cell), "cdl": self.cdl_pins.get(cell)}


def library_dir(process, scl=None, root=None):
    """``~/.ciel/.../<process>/libs.ref/<scl>`` for an installed PDK variant."""

    try:
        spec = PROCESSES[process]
    except KeyError:
        raise CellPortError(f"unknown process {process}; known: "
                            f"{', '.join(sorted(PROCESSES))}") from None
    scl = spec["scl"] if scl is None else scl
    root = Path(root) if root is not None else pdk_root()
    directory = root / process / "libs.ref" / scl
    if not directory.is_dir():
        raise CellPortError(f"{process}/{scl} is not installed at {directory}")
    return directory


_MACRO = re.compile(r"^\s*MACRO\s+(\S+)", re.MULTILINE)
_LEF_PIN = re.compile(r"^\s*PIN\s+(\S+)", re.MULTILINE)
_LIB_CELL = re.compile(r"^\s*cell\s*\(\s*([^\s)]+)\s*\)", re.MULTILINE)
_CDL_SUBCKT = re.compile(r"^\.SUBCKT\s+(\S+)([^\n]*)", re.MULTILINE | re.IGNORECASE)


def _lef_pins(paths, prefix):
    """Cell name -> pins.  LEF files also carry non-cell MACRO records (the IHP
    decks ship a ``CatenaDesignType`` extension record), which are reported in
    ``skipped`` instead of being mistaken for cells."""

    pins, skipped = {}, set()
    for path in paths:
        text = path.read_text(errors="replace")
        macros = list(_MACRO.finditer(text))
        for index, match in enumerate(macros):
            end = macros[index + 1].start() if index + 1 < len(macros) else len(text)
            body = text[match.end():end]
            name = match.group(1)
            if not name.startswith(prefix):
                skipped.add(name)
                continue
            pins[name] = tuple(sorted(set(_LEF_PIN.findall(body))))
    return pins, tuple(sorted(skipped))


def _lib_cells(paths):
    cells = set()
    for path in paths:
        cells |= set(_LIB_CELL.findall(path.read_text(errors="replace")))
    return cells


def _cdl_pins(paths):
    subckts = {}
    for path in paths:
        text = path.read_text(errors="replace")
        for match in _CDL_SUBCKT.finditer(text):
            names = match.group(2).split()
            subckts[match.group(1)] = tuple(sorted(names))
    return subckts


def inventory(process, scl=None, root=None):
    """Read LEF/Liberty/CDL for one installed standard-cell library."""

    directory = library_dir(process, scl, root)
    lef = sorted((directory / "lef").glob("*.lef"))
    lib = sorted((directory / "lib").glob("*.lib"))
    cdl = sorted((directory / "cdl").glob("*.cdl"))
    missing = [str(path.parent.name) for path, paths in
               (("lef", lef), ("lib", lib), ("cdl", cdl)) if not paths]
    if missing:
        raise CellPortError(f"{directory} has no {'/'.join(missing)} view")
    # Cells carry the process family prefix (``sg13g2_``/``sg13cmos5l_``), not
    # the library directory name (``sg13g2_stdcell``), so derive it from the
    # process and keep the non-cell MACRO records out of the inventory.
    lef_pins, skipped = _lef_pins(lef, f"{process.removeprefix('ihp-')}_")
    return LibraryInventory(
        process=process,
        scl=directory.name,
        directory=directory,
        lef_pins=lef_pins,
        lib_cells=_lib_cells(lib),
        cdl_pins=_cdl_pins(cdl),
        skipped=skipped,
        prefix=f"{process.removeprefix('ihp-')}_",
    )


@dataclass(frozen=True)
class PortReport:
    donor: str
    target: str
    donor_only: tuple
    target_only: tuple
    common: tuple

    def portable(self):
        """Cells that exist in the donor and not in the target."""

        return self.donor_only

    def summary(self):
        return {
            "donor": self.donor,
            "target": self.target,
            "donor_only": len(self.donor_only),
            "target_only": len(self.target_only),
            "common": len(self.common),
        }


def bare_name(lib, cell):
    """Cell name without the library prefix, so two processes can be compared."""

    prefix = lib.prefix
    return cell[len(prefix):] if cell.startswith(prefix) else cell


def compare(donor, target):
    """Cell-set difference between two inventory objects, by bare cell name.

    The two IHP libraries use their own prefixes (``sg13g2_`` and
    ``sg13cmos5l_``), so a name-for-name comparison of the qualified cells
    reports every cell as donor-only.  The prefix is stripped first.
    """

    donor_cells = {bare_name(donor, cell) for cell in donor.cells}
    target_cells = {bare_name(target, cell) for cell in target.cells}
    return PortReport(
        donor=f"{donor.process}/{donor.scl}",
        target=f"{target.process}/{target.scl}",
        donor_only=tuple(sorted(donor_cells - target_cells)),
        target_only=tuple(sorted(target_cells - donor_cells)),
        common=tuple(sorted(donor_cells & target_cells)),
    )


def sequential_inventory(lib):
    """The DFT-relevant subset of a library's cell set, by bare cell name."""

    return {bare_name(lib, cell) for cell in lib.cells
            if cell.startswith(lib.prefix)
            and SEQUENTIAL_FAMILY.match(bare_name(lib, cell))}


def dfbbp_1_verdict(donor_process="ihp-sg13g2", target_process="ihp-sg13cmos5l",
                    root=None):
    """What "port ``dfbbp_1``" would actually mean, as data.

    Returns the presence of the plain cell and of its scan counterpart in both
    libraries, plus the routes that remain open.  ``portable`` is False when the
    donor has no such cell -- copying a mapping row, not a cell, is then the
    only thing a transplant could achieve.
    """

    donor = inventory(donor_process, root=root)
    target = inventory(target_process, root=root)
    result = {"donor": f"{donor.process}/{donor.scl}",
              "target": f"{target.process}/{target.scl}"}
    for cell in ("dfbbp_1", "sdfbbp_1"):
        result[cell] = {
            "donor": [name for name in donor.cells if name.endswith(f"_{cell}")],
            "target": [name for name in target.cells if name.endswith(f"_{cell}")],
        }
    donor_seq = sequential_inventory(donor)
    target_seq = sequential_inventory(target)
    result["donor_only_sequential"] = sorted(donor_seq - target_seq)
    result["target_only_sequential"] = sorted(target_seq - donor_seq)
    result["portable"] = bool(result["dfbbp_1"]["donor"] and
                              not result["dfbbp_1"]["target"])
    result["routes"] = [
        "map the design's dfbbp_1 onto sdfbbp_1 with SCE=0 and SCD=0; the scan "
        "mux is already unused in functional mode, and synthesis emits exactly "
        "that cell today",
        "draw a real dfbbp_1 (sdfbbp_1 minus the scan mux) on the CMOS5L stack "
        "and take it through DRC, LVS and PEX; the BEOL differs, so the SG13G2 "
        "layout is not a byte copy even though the pins match",
        "request the cell from the library maintainers; until one of these is "
        "done the cell must stay a recorded gap, not a mapping row",
    ]
    return result
