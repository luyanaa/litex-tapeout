#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

"""Process abstraction: one provider object per PDK.

Every module that needs a process-specific fact (a cell name, a macro list, an
install path, a characterised slew range) goes through the provider returned by
:func:`provider` instead of hard-coding IHP names.  The point is not tidiness:
the same SoC has to be buildable on a second PDK without a second generator,
and the failure mode to avoid is a silent one -- porting
``sg13cmos5l_slgcp_1`` to a library that has a different clock gate (or none)
must stop the build with an explanation, not produce a design that happens to
map.

Layers this file owns:

* **install layout** -- where a checkout lives (CIEL/volare), and the LibreLane
  config fixups a particular vendor needs;
* **capabilities** -- standard cells, clocking (clock gate, test bypass, clock
  mux, reset synchroniser), SRAM macros, IO/pad cells, DFT mapping, physical
  layers, timing corners, analog devices;
* **capability gates** -- :meth:`ClockingProvider.require_clock_gate` and
  friends turn a missing capability into an actionable error.

The legacy table API (:data:`PROCESSES`, :func:`resolve`, :func:`pdk_root`) is
kept working and now delegates to the providers, so existing callers and tests
see no change.
"""

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

# Combined IHP-Open-PDK checkout: ihp-sg13cmos5l and ihp-sg13g2 together.
COMBINED_REVISION = "89d42ee6d2fd9b50b86a1aada6fee6673c3e6008"
# Older ciel pin used by the first SG13G2-only harden. It has no CMOS5L tree.
G2_ONLY_REVISION = "c4b8b4e5e7a05f375cca3815d51b3a37721fbf5c"
DEFAULT_PROCESS = "ihp-sg13cmos5l"
HBT_DEVICES = ("npn13g2", "hbt")


# ---------------------------------------------------------------------------
# capability records


@dataclass(frozen=True)
class SramMacroSpec:
    """One physical memory macro a provider can bind to."""

    name: str
    depth: int
    width: int
    ports: str = "1P"
    mask: bool = True
    bist: bool = True
    latency: int = 1
    #: library directory under ``libs.ref``; views are derived from it
    library: str = ""
    lef: str = ""
    liberty: str = ""      # pattern, ``{corner}`` substituted
    verilog: str = ""


@dataclass(frozen=True)
class StdCellProvider:
    """The standard cell library a process synthesises into."""

    library: str
    #: ``(cell, input_pin, output_pin)`` of the inverter used for a
    #: falling-edge clock domain -- neither IHP variant has a negedge flop.
    inverter: tuple
    buffer: str
    buffer_pin: tuple = ("A", "X")
    tie_high: str = ""
    tie_low: str = ""
    antenna_diode: str = ""
    fill: tuple = ()
    decap: tuple = ()
    #: characterised transition range of the delay tables, in ns
    transition_range: tuple = (0.0186, 2.5074)
    #: drives a standard cell can feed before the library's own limit
    max_fanout: int = 8


@dataclass(frozen=True)
class ClockingProvider:
    """Clock gating and clock shaping cells.

    ``test_bypass`` says whether the gate cell itself has a scan/test enable
    (``SCE`` on the IHP cell).  A gate without one cannot be used for a design
    that has to shift scan through the gated domain: the enable is functional
    and cannot be forced from the tester, so :meth:`require_test_bypass` stops
    the build instead of leaving a chain that only looks correct.
    """

    clock_gate: Optional[str]
    clock_gate_ports: tuple = ()
    test_bypass: bool = False
    clock_mux: Optional[str] = None
    reset_synchronizer: Optional[str] = None
    notes: str = ""

    def require_clock_gate(self, consumer="clock gating"):
        if not self.clock_gate:
            raise ValueError(
                f"{consumer} needs an integrated clock gate cell, but this PDK "
                f"declares none: {self.notes or 'no equivalent cell identified'}")
        return self.clock_gate

    def require_test_bypass(self, consumer="scan through a gated domain"):
        if not self.test_bypass:
            raise ValueError(
                f"{consumer} needs a clock gate with a test bypass pin; "
                f"{self.clock_gate or 'this PDK'} has none.  A compliant "
                f"replacement (latch-based gate plus an explicit test mux) has "
                f"to be implemented and verified, not mapped from another PDK's "
                f"cell name")
        return self.clock_gate


@dataclass(frozen=True)
class IoProvider:
    """Pad ring resources."""

    #: pad cell used for a digital signal pad
    pad_cell: str = ""
    power_pins: tuple = ()
    ground_pins: tuple = ()
    #: default pad frame corner/spacer cells, if the PDK ships them
    corner_cell: str = ""
    fill_cell: str = ""


@dataclass(frozen=True)
class DftProvider:
    """How a functional flop becomes a scannable one."""

    #: ``{plain_flop: scan_flop}`` for the flops the flow replaces
    scan_flops: dict = field(default_factory=dict)
    #: test clock inputs a macro or cell exposes, if named specially
    test_clock_ports: tuple = ()
    notes: str = ""


@dataclass(frozen=True)
class PhysicalProvider:
    """Geometry and layer stack."""

    routing_layers: tuple = ()
    #: routing layers legal for a clock net
    clock_layers: tuple = ()
    #: default die area in um, ``(width, height)``
    die_default: tuple = (1300, 1100)


@dataclass(frozen=True)
class TimingProvider:
    """PVT corners the provider is characterised over."""

    corners: tuple = ()
    voltages: tuple = ()
    default_corner: str = ""


@dataclass(frozen=True)
class AnalogProvider:
    """Analog devices / models, when the process has them."""

    devices: tuple = ()
    model_file: Optional[str] = None


# ---------------------------------------------------------------------------
# install layout


@dataclass(frozen=True)
class InstallLayout:
    """Where one vendor's PDK checkout lives and how it is configured.

    ``ciel``-style layouts are ``<root>/<library>/versions/<revision>/<process>``;
    ``volare``-style layouts are ``<root>/<revision>/<process>``.  A provider
    states which one it uses instead of every caller assuming IHP's.
    """

    family: str
    library: str
    revision: str
    #: older checkout that still hosts some processes of the same family
    fallback_revision: Optional[str] = None
    #: LibreLane config fixups this vendor needs, applied in order
    config_fixups: tuple = ()

    def root(self, revision=None, home=None):
        revision = self.revision if revision is None else revision
        home = Path.home() if home is None else Path(home)
        if self.family == "ciel":
            return home / ".ciel/ciel" / self.library / "versions" / revision
        if self.family == "volare":
            return home / ".volare" / self.library / revision
        raise ValueError(f"unknown install family {self.family}")

    def pdk_dir(self, process, root=None):
        return Path(root) / process if root is not None else \
            self.root() / process

    def scl_config(self, process, scl, root=None):
        return self.pdk_dir(process, root) / "libs.tech/librelane" / scl / "config.tcl"

    def apply_fixups(self, config):
        for fixup in self.config_fixups:
            fixup(Path(config))
        return Path(config)


# ---------------------------------------------------------------------------
# process provider


@dataclass(frozen=True)
class ProcessProvider:
    """Everything the framework is allowed to know about one PDK."""

    name: str
    label: str
    scls: tuple
    default_scl: str
    install: InstallLayout
    stdcell: StdCellProvider
    clocking: ClockingProvider
    sram: tuple = ()
    io: IoProvider = IoProvider()
    dft: DftProvider = DftProvider()
    physical: PhysicalProvider = PhysicalProvider()
    timing: TimingProvider = TimingProvider()
    analog: Optional[AnalogProvider] = None
    hbt: bool = False
    #: False for a declared-but-not-installed target (a porting goal, not a build)
    installed: bool = True

    def scl(self, scl=None):
        scl = self.default_scl if scl is None else scl
        if scl not in self.scls:
            raise ValueError(f"{scl} is not a standard-cell variant of {self.name}")
        return scl

    def scl_config(self, scl=None, root=None):
        return self.install.scl_config(self.name, self.scl(scl), root)

    def pdk_dir(self, root=None):
        return self.install.pdk_dir(self.name, root)

    def macro(self, name=None):
        """Look up one SRAM macro, defaulting to the widest 1P maskable one."""

        if not self.sram:
            raise ValueError(f"{self.name} declares no SRAM macros")
        if name is None:
            return self.sram[0]
        for spec in self.sram:
            if spec.name == name:
                return spec
        known = ", ".join(spec.name for spec in self.sram)
        raise ValueError(f"{self.name} has no SRAM macro {name}; known: {known}")

    def transition_range(self):
        return self.stdcell.transition_range


# ---------------------------------------------------------------------------
# IHP SG13CMOS5L / SG13G2


_CELL_LIB = re.compile(r'dict set ::env\(CELL_LIBS\) "(\*_[^"]+)"\s+"(.*?)"', re.S)


def _ensure_timing_libs(config):
    """LibreLane 3 reads LIB. Upstream CMOS5L still publishes only CELL_LIBS."""
    text = config.read_text(encoding="utf-8")
    if "::env(LIB)" in text:
        return
    pairs = _CELL_LIB.findall(text)
    if not pairs:
        raise ValueError(f"{config} has no CELL_LIBS to convert into LIB")
    lines = ["set ::env(LIB) [dict create \\"]
    for corner, raw_path in pairs:
        path = " ".join(raw_path.replace("\\", " ").split())
        lines.append(f'    "{corner}" [list "{path}"] \\')
    lines[-1] = lines[-1][:-2] + "]"
    config.write_text(
        text.rstrip()
        + "\n\n# LibreLane 3 requires LIB in addition to CELL_LIBS.\n"
        + "\n".join(lines)
        + "\n",
        encoding="utf-8",
    )


def _ihp_install(revision, fallback=None):
    return InstallLayout(
        family="ciel", library="ihp-sg13", revision=revision,
        fallback_revision=fallback, config_fixups=(_ensure_timing_libs,),
    )


def _ihp_common(name, label, scl, inverter, hbt, revision, clock_gate,
                clock_gate_ports, scan_flops, macros, analog, scls=None,
                fallback=None):
    return ProcessProvider(
        name=name, label=label, scls=tuple(scls or (scl,)), default_scl=scl,
        install=_ihp_install(revision, fallback=fallback),
        stdcell=StdCellProvider(
            library=scl, inverter=inverter,
            buffer=f"{scl.split('_stdcell')[0]}_buf_1",
            buffer_pin=("A", "X"),
            tie_high=f"{scl.split('_stdcell')[0]}_tiehi",
            tie_low=f"{scl.split('_stdcell')[0]}_tielo",
            antenna_diode=f"{scl.split('_stdcell')[0]}_antennanp",
            fill=(f"{scl.split('_stdcell')[0]}_fill_1", f"{scl.split('_stdcell')[0]}_fill_2"),
            decap=(f"{scl.split('_stdcell')[0]}_decap_4",),
        ),
        clocking=ClockingProvider(
            clock_gate=clock_gate, clock_gate_ports=clock_gate_ports,
            test_bypass=bool(clock_gate) and "SCE" in clock_gate_ports,
            reset_synchronizer=None,
        ),
        sram=macros,
        io=IoProvider(pad_cell=f"{scl.split('_stdcell')[0]}_bondpad",
                      power_pins=("VDD",), ground_pins=("VSS",)),
        dft=DftProvider(scan_flops=scan_flops,
                        test_clock_ports=("CLK",)),
        physical=PhysicalProvider(
            routing_layers=("Metal1", "Metal2", "Metal3", "Metal4", "Metal5",
                            "TopMetal1", "TopMetal2"),
            clock_layers=("Metal4", "Metal5"),
            die_default=(1300, 1100),
        ),
        timing=TimingProvider(
            corners=("nom_fast_1p32V_m40C", "nom_typ_1p20V_25C",
                     "nom_slow_1p08V_125C"),
            voltages=("1p20V",),
            default_corner="nom_typ_1p20V_25C",
        ),
        analog=analog, hbt=hbt,
    )


_IHP_SRAM = (
    SramMacroSpec(
        name="RM_IHPSG13_1P_1024x32_c2_bm_bist", depth=1024, width=32,
        ports="1P", mask=True, bist=True, latency=1,
        library="sg13cmos5l_sram",
        lef="RM_IHPSG13_1P_1024x32_c2_bm_bist.lef",
        liberty="RM_IHPSG13_1P_1024x32_c2_bm_bist_{corner}.lib",
        verilog="RM_IHPSG13_1P_1024x32_c2_bm_bist.v",
    ),
)


PROVIDERS = {
    "ihp-sg13cmos5l": _ihp_common(
        name="ihp-sg13cmos5l",
        label="IHP SG13CMOS5L (CMOS only, no SiGe HBT)",
        scl="sg13cmos5l_stdcell",
        inverter=("sg13cmos5l_inv_1", "A", "Y"),
        hbt=False, revision=COMBINED_REVISION,
        clock_gate="sg13cmos5l_slgcp_1",
        clock_gate_ports=("CLK", "GATE", "SCE", "GCLK"),
        scan_flops={
            "sg13cmos5l_dfrbpq_1": "sg13cmos5l_sdfrbpq_1",
            "sg13cmos5l_dfrbpq_2": "sg13cmos5l_sdfrbpq_2",
        },
        macros=_IHP_SRAM,
        analog=AnalogProvider(devices=("rppd", "rsil", "cap_cmim", "npn13g2")),
    ),
    "ihp-sg13g2": _ihp_common(
        name="ihp-sg13g2",
        label="IHP SG13G2 (SiGe HBT)",
        scl="sg13g2_stdcell",
        inverter=("sg13g2_inv_1", "A", "Y"),
        hbt=True, revision=COMBINED_REVISION, fallback=G2_ONLY_REVISION,
        scls=("sg13g2_stdcell", "ez130_8t_v1p1"),
        clock_gate="sg13g2_slgcp_1",
        clock_gate_ports=("CLK", "GATE", "SCE", "GCLK"),
        scan_flops={
            "sg13g2_dfrbpq_1": "sg13g2_sdfrbpq_1",
            "sg13g2_dfrbpq_2": "sg13g2_sdfrbpq_2",
        },
        macros=(),
        analog=AnalogProvider(devices=("rppd", "npn13g2", "npn13g2l"),
                              model_file="libs.tech/ngspice/models/cornerHBT.lib"),
    ),
    # Declared so the abstraction is exercised by more than one vendor, and so
    # a port has a name to fill in.  ``installed=False``: the framework refuses
    # to build rather than guessing cell names.
    "gf180mcuD": ProcessProvider(
        name="gf180mcuD",
        label="GlobalFoundries GF180MCU (declared, not installed)",
        scls=("gf180mcuD_stdcell",),
        default_scl="gf180mcuD_stdcell",
        install=InstallLayout(family="volare", library="gf180mcu",
                              revision="", config_fixups=()),
        stdcell=StdCellProvider(
            library="gf180mcuD_stdcell",
            inverter=("gf180mcuD__inv_2", "I", "ZN"),
            buffer="gf180mcuD__buf_4", buffer_pin=("I", "ZN"),
            tie_high="gf180mcuD__tieh", tie_low="gf180mcuD__tiel",
        ),
        clocking=ClockingProvider(
            clock_gate=None,
            notes=("no integrated clock gate carries a test bypass in this "
                   "library; a latch-based gate plus a test mux has to be "
                   "implemented and verified before clock gating can be used"),
        ),
        sram=(),
        installed=False,
    ),
}


def provider(process=DEFAULT_PROCESS):
    """Return the :class:`ProcessProvider` for ``process``."""

    try:
        return PROVIDERS[process]
    except KeyError:
        known = ", ".join(sorted(PROVIDERS))
        raise ValueError(f"unknown PDK {process}; known processes: {known}") from None


def require_installed(process=DEFAULT_PROCESS, scl=None, root=None):
    """Return ``(provider, scl, pdk_dir)`` or stop with an actionable error."""

    chosen = provider(process)
    if not chosen.installed:
        raise SystemExit(
            f"{process} is declared but not installed: {chosen.label}.  "
            f"Install it (volare: {chosen.install.family} layout under "
            f"{chosen.install.root()}) and fill in its provider before building")
    scl = chosen.scl(scl)
    pdk_dir = chosen.pdk_dir(root)
    if not pdk_dir.is_dir():
        raise SystemExit(f"{process} is not installed at {pdk_dir}")
    return chosen, scl, pdk_dir


# ---------------------------------------------------------------------------
# legacy API, now a view of the providers


def _process_table():
    table = {}
    for name, chosen in PROVIDERS.items():
        if not chosen.installed:
            continue
        table[name] = {
            "scl": chosen.default_scl,
            "scls": chosen.scls,
            "hbt": chosen.hbt,
            "label": chosen.label,
            "clock_inverter": chosen.stdcell.inverter,
        }
    return table


#: Installed-and-configured process variants, keyed by PDK name.
PROCESSES = _process_table()


def clock_inverter_cell(process=DEFAULT_PROCESS):
    """Return ``(cell, input_pin, output_pin)`` for a hard clock inverter.

    Pure table lookup on purpose: the ASIC Verilog generator needs the cell name
    before any PDK tree exists on disk, and a missing PDK must not turn into a
    silent fall back to behavioural RTL.
    """
    return provider(process).stdcell.inverter


@dataclass(frozen=True)
class ResolvedPdk:
    process: str
    scl: str
    root: Path
    pdk_dir: Path
    hbt: bool
    label: str
    configured_voltages: tuple
    provider: Optional[ProcessProvider] = None


def pdk_root(revision=COMBINED_REVISION, family="ciel"):
    return InstallLayout(family=family, library="ihp-sg13",
                         revision=revision).root()


def resolve(process=DEFAULT_PROCESS, scl=None, root=None, devices=(), voltage=None):
    """Select one installed PDK variant. The default is CMOS5L without an HBT."""

    chosen = provider(process)
    if not chosen.installed:
        raise ValueError(
            f"{process} is declared but not installed: {chosen.label}")
    root = Path(root) if root is not None else chosen.install.root()
    pdk_dir = chosen.pdk_dir(root)
    if not pdk_dir.is_dir():
        raise ValueError(f"{process} is not installed under {root}")
    scl = chosen.scl(scl)
    scl_dir = pdk_dir / "libs.tech" / "librelane" / scl
    config = scl_dir / "config.tcl"
    if not config.is_file():
        raise ValueError(f"{process} SCL {scl} has no LibreLane config at {config}")
    hbt_model = pdk_dir / "libs.tech" / "ngspice" / "models" / "cornerHBT.lib"
    if hbt_model.is_file() != chosen.hbt:
        state = "present" if hbt_model.is_file() else "absent"
        raise ValueError(f"{process} HBT model is {state}, which does not match {chosen.label}")
    requested = [device for device in devices
                 if device.lower() in HBT_DEVICES or "hbt" in device.lower()]
    if requested and not chosen.hbt:
        raise ValueError(f"{process} has no SiGe HBT; refused {', '.join(requested)}")
    chosen.install.apply_fixups(config)
    text = config.read_text(encoding="utf-8")
    voltages = tuple(sorted({item for item in ("1p20V", "1p50V", "1p80V") if item in text}))
    if voltage is not None and voltage not in text:
        raise ValueError(f"{scl} is not configured for {voltage}; selected corners are {voltages or 'none'}")
    return ResolvedPdk(process, scl, root, pdk_dir, chosen.hbt, chosen.label,
                       voltages, chosen)
