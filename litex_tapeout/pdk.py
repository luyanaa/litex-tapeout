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
SKY130_REVISION = "792ef67037d74c8c51811eab3ce23cf793491296"
# The gf180mcu ciel revision happens to share sky130's commit hash.
GF180_REVISION = "792ef67037d74c8c51811eab3ce23cf793491296"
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
    #: liberty filename pattern; when ``{corner}`` is present it is substituted
    #: with the STA corner suffix (gf180 ships one lib per corner, e.g.
    #: ``<name>__tt_025C_5v00.lib``); vendors that ship a single literal corner
    #: file (sky130's OpenRAM macros) store the complete filename instead
    liberty: str = ""
    verilog: str = ""
    #: power/ground pins in the macro LEF; IHP uses ``VDD!``/``VSS!`` while
    #: sky130's OpenRAM macros expose ``vccd1``/``vssd1``
    power_pins: tuple = ("VDD!",)
    ground_pins: tuple = ("VSS!",)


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
    #: pins on the tie cells when they are separate from the cell name (IHP
    #: names one cell per rail; sky130 uses one conb_1 with HI and LO pins)
    tie_high_pin: str = ""
    tie_low_pin: str = ""
    antenna_diode: str = ""
    antenna_diode_pin: str = ""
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
    #: optional role map in the fixed logical order (clk, gate, test-bypass,
    #: gated-clock); when empty the legacy ``clock_gate_ports`` order applies.
    #: GF180 names the test bypass ``TE`` rather than ``SCE`` and the enable
    #: ``E`` rather than ``GATE``.
    clock_gate_roles: tuple = ()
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
        if self.family == "local":
            # A symlink farm such as ~/.litex-tapeout-pdks whose entries are
            # the process directories themselves (PDK_ROOT=<farm>, so that
            # $PDK_ROOT/ics55/libs.tech/... resolves through the symlink).
            return home / ".litex-tapeout-pdks"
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


# Matches both IHP keys (``*_typ_1p20V_25C``) and sky130/gf180 keys
# (``*_tt_025C_1v80``): the key is whatever follows ``*_`` up to the quote.
# sky130 quotes the key in ``dict set ::env(CELL_LIBS) "*_tt..." "..."`` while
# gf180 leaves it unquoted (``dict set ::env(CELL_LIBS) *_tt_025C_5v00 "..."``),
# so both quotes are optional here.
_CELL_LIB = re.compile(
    r'dict set ::env\(CELL_LIBS\)\s+["\']?(\*_[^\s"\']+)["\']?\s+"(.*?)"', re.S)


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


def _sky130_timing_libs(config):
    """sky130 publishes CELL_LIBS in the process-level librelane config.

    Unlike IHP, the SCL config (``libs.tech/librelane/sky130_fd_sc_hd/config.tcl``)
    carries no CELL_LIBS; the table lives one directory up at
    ``libs.tech/librelane/config.tcl`` next to the process corner list, so the
    generated LIB table belongs there too.
    """
    process_config = Path(config).resolve().parent.parent / "config.tcl"
    if not process_config.is_file():
        raise ValueError(
            f"{config} has no process-level librelane config at {process_config}")
    _ensure_timing_libs(process_config)


def _gf180_timing_libs(config):
    """gf180mcu publishes CELL_LIBS in the process-level librelane config.

    Like sky130, the SCL config (``libs.tech/librelane/<scl>/config.tcl``)
    carries no CELL_LIBS; the table lives one directory up at
    ``libs.tech/librelane/config.tcl``.  Unlike sky130 the keys there are
    unquoted, which _CELL_LIB accepts.
    """
    process_config = Path(config).resolve().parent.parent / "config.tcl"
    if not process_config.is_file():
        raise ValueError(
            f"{config} has no process-level librelane config at {process_config}")
    _ensure_timing_libs(process_config)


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


def _sky130_install(revision=SKY130_REVISION):
    return InstallLayout(
        family="ciel", library="sky130", revision=revision,
        config_fixups=(_sky130_timing_libs,),
    )


# These OpenRAM macros ship a single characterised TT corner liberty file and
# no corner-templated views, so the liberty name is a literal (no ``{corner}``);
# STA across ss/ff corners is not covered by these macro models.
_SKY130_SRAM = (
    SramMacroSpec(
        name="sky130_sram_1kbyte_1rw1r_32x256_8", depth=256, width=32,
        ports="1rw1r", mask=True, bist=False, latency=1,
        library="sky130_sram_macros",
        lef="sky130_sram_1kbyte_1rw1r_32x256_8.lef",
        liberty="sky130_sram_1kbyte_1rw1r_32x256_8_TT_1p8V_25C.lib",
        verilog="sky130_sram_1kbyte_1rw1r_32x256_8.v",
        power_pins=("vccd1",), ground_pins=("vssd1",),
    ),
    SramMacroSpec(
        name="sky130_sram_2kbyte_1rw1r_32x512_8", depth=512, width=32,
        ports="1rw1r", mask=True, bist=False, latency=1,
        library="sky130_sram_macros",
        lef="sky130_sram_2kbyte_1rw1r_32x512_8.lef",
        liberty="sky130_sram_2kbyte_1rw1r_32x512_8_TT_1p8V_25C.lib",
        verilog="sky130_sram_2kbyte_1rw1r_32x512_8.v",
        power_pins=("vccd1",), ground_pins=("vssd1",),
    ),
)


def _gf180_install(revision=GF180_REVISION):
    return InstallLayout(
        family="ciel", library="gf180mcu", revision=revision,
        config_fixups=(_gf180_timing_libs,),
    )


# GF180's SRAM compiler ships one liberty per corner, named
# ``<macro>__<corner>.lib`` where ``<corner>`` matches the STA corner suffixes
# (tt_025C_5v00, ss_125C_4v50, ff_n40C_5v50, ...).  The provider therefore
# stores the liberty filename as a ``{corner}`` template rather than a literal.
_GF180_SRAM_COMMON = {
    "ports": "1rw", "mask": True, "bist": False, "latency": 1,
    "library": "gf180mcu_fd_ip_sram",
    "power_pins": ("VDD",), "ground_pins": ("VSS",),
}


def _gf180_sram_macro(depth):
    name = f"gf180mcu_fd_ip_sram__sram{depth}x8m8wm1"
    return SramMacroSpec(
        name=name, depth=depth, width=8,
        lef=f"{name}.lef",
        liberty=f"{name}__{{corner}}.lib",
        verilog=f"{name}.v",
        **_GF180_SRAM_COMMON,
    )


# Default macro is the workhorse 512x8 single-port SRAM; smallest last.
_GF180_SRAM = (
    _gf180_sram_macro(512),
    _gf180_sram_macro(256),
    _gf180_sram_macro(128),
    _gf180_sram_macro(64),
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
    # SkyWater SKY130A as installed by ciel under the ``sky130`` library
    # (process directory ``sky130A``).
    "sky130A": ProcessProvider(
        name="sky130A",
        label="SkyWater SKY130A (sky130_fd_sc_hd, no SiGe HBT)",
        scls=("sky130_fd_sc_hd",),
        default_scl="sky130_fd_sc_hd",
        install=_sky130_install(),
        stdcell=StdCellProvider(
            library="sky130_fd_sc_hd",
            inverter=("sky130_fd_sc_hd__inv_1", "A", "Y"),
            buffer="sky130_fd_sc_hd__buf_2",
            buffer_pin=("A", "X"),
            # One cell carries both tie rails: conb_1 has HI and LO pins.
            tie_high="sky130_fd_sc_hd__conb_1",
            tie_low="sky130_fd_sc_hd__conb_1",
            tie_high_pin="HI",
            tie_low_pin="LO",
            antenna_diode="sky130_fd_sc_hd__diode_2",
            antenna_diode_pin="DIODE",
            fill=("sky130_fd_sc_hd__fill_1", "sky130_fd_sc_hd__fill_2",
                  "sky130_fd_sc_hd__fill_4", "sky130_fd_sc_hd__fill_8"),
            decap=("sky130_fd_sc_hd__decap_3", "sky130_fd_sc_hd__decap_4",
                   "sky130_fd_sc_hd__decap_6", "sky130_fd_sc_hd__decap_8"),
            # Characterised input-net-transition range of the delay tables in
            # sky130_fd_sc_hd__tt_025C_1v80.lib: typical cells such as buf_2
            # use cell_rise/fall index_1 0.010 ... 1.500 ns (a few high-drive
            # cells go to 5.0 ns).  LibreLane's MAX_TRANSITION_CONSTRAINT of
            # 0.75 ns is a tighter design-rule ceiling than the table extent.
            transition_range=(0.01, 1.5),
            max_fanout=10,
        ),
        clocking=ClockingProvider(
            # SCE forces the gate open (nor(GATE, SCE)); plain dlclkp_* has no
            # scan/test bypass and must not be substituted for sdlclkp.
            clock_gate="sky130_fd_sc_hd__sdlclkp_2",
            clock_gate_ports=("CLK", "GATE", "SCE", "GCLK"),
            test_bypass=True,
            reset_synchronizer=None,
            notes="sky130_fd_sc_hd__sdlclkp_2 has an SCE test bypass; "
                  "dlclkp has none",
        ),
        sram=_SKY130_SRAM,
        # sky130 has no bondpad cell; the pad ring is Caravel-style and M1 has
        # no pad ring, so leave pad cell details empty for now.
        io=IoProvider(),
        dft=DftProvider(
            scan_flops={
                "sky130_fd_sc_hd__dfrtp_1": "sky130_fd_sc_hd__sdfrtp_1",
                "sky130_fd_sc_hd__dfrtp_2": "sky130_fd_sc_hd__sdfrtp_2",
                "sky130_fd_sc_hd__dfrtp_4": "sky130_fd_sc_hd__sdfrtp_4",
            },
            test_clock_ports=("CLK",),
        ),
        physical=PhysicalProvider(
            # libs.tech/librelane/config.tcl: RT_MIN_LAYER met1, RT_MAX_LAYER
            # met5 (li1 is local interconnect, not a routing layer).
            routing_layers=("met1", "met2", "met3", "met4", "met5"),
            # RT_CLOCK_MIN_LAYER met3, CLOCK_WIRE_RC_LAYER met5.
            clock_layers=("met3", "met4", "met5"),
            die_default=(1000, 1000),
        ),
        timing=TimingProvider(
            # Underlying library corner names; the LibreLane STA_CORNERS
            # scheme prefixes each with nom_/min_/max_ (e.g.
            # nom_tt_025C_1v80).  Nominal supply is 1.8 V (1v80).
            corners=("tt_025C_1v80", "ss_100C_1v60", "ff_n40C_1v95"),
            voltages=("1v80",),
            default_corner="tt_025C_1v80",
        ),
        analog=None,
        hbt=False,
        installed=True,
    ),
    # GlobalFoundries GF180MCU-D as installed by ciel under the ``gf180mcu``
    # library (process directory ``gf180mcuD``).  Only the foundry standard
    # cell libraries are complete in this checkout; the as_* and osu_* trees
    # are dangling symlinks, so they are deliberately not listed in ``scls``.
    "gf180mcuD": ProcessProvider(
        name="gf180mcuD",
        label="GlobalFoundries GF180MCU-D (gf180mcu_fd_sc_mcu7t5v0, 5V)",
        scls=("gf180mcu_fd_sc_mcu7t5v0", "gf180mcu_fd_sc_mcu9t5v0"),
        default_scl="gf180mcu_fd_sc_mcu7t5v0",
        install=_gf180_install(),
        stdcell=StdCellProvider(
            library="gf180mcu_fd_sc_mcu7t5v0",
            inverter=("gf180mcu_fd_sc_mcu7t5v0__inv_1", "I", "ZN"),
            buffer="gf180mcu_fd_sc_mcu7t5v0__buf_1",
            buffer_pin=("I", "Z"),
            tie_high="gf180mcu_fd_sc_mcu7t5v0__tieh",
            tie_low="gf180mcu_fd_sc_mcu7t5v0__tiel",
            tie_high_pin="Z",
            tie_low_pin="ZN",
            antenna_diode="gf180mcu_fd_sc_mcu7t5v0__antenna",
            antenna_diode_pin="I",
            fill=("gf180mcu_fd_sc_mcu7t5v0__fill_1",
                  "gf180mcu_fd_sc_mcu7t5v0__fill_2",
                  "gf180mcu_fd_sc_mcu7t5v0__fill_4",
                  "gf180mcu_fd_sc_mcu7t5v0__fill_8"),
            decap=("gf180mcu_fd_sc_mcu7t5v0__fillcap_4",
                   "gf180mcu_fd_sc_mcu7t5v0__fillcap_8",
                   "gf180mcu_fd_sc_mcu7t5v0__fillcap_16",
                   "gf180mcu_fd_sc_mcu7t5v0__fillcap_32",
                   "gf180mcu_fd_sc_mcu7t5v0__fillcap_64"),
            # Delay-table input-transition index_1 of typical cells (buf_1,
            # buf_2, inv_1) in gf180mcu_fd_sc_mcu7t5v0__tt_025C_5v00.lib runs
            # 0.02 ... 4.0 ns.  The SCL config notes the library limit is
            # 8.9 ns and sets MAX_TRANSITION_CONSTRAINT 3 ns.
            transition_range=(0.02, 4.0),
            max_fanout=10,
        ),
        clocking=ClockingProvider(
            # icgtp_1 pins: CLK, E (enable), TE (test bypass), Q.  TE forces the
            # gate open; the SCL config ties TE low for functional use.
            clock_gate="gf180mcu_fd_sc_mcu7t5v0__icgtp_1",
            clock_gate_ports=("CLK", "E", "TE", "Q"),
            clock_gate_roles=("CLK", "E", "TE", "Q"),
            test_bypass=True,
            reset_synchronizer=None,
            notes="gf180mcu_fd_sc_mcu7t5v0__icgtp_1 has a TE test bypass",
        ),
        sram=_GF180_SRAM,
        # M1 has no pad ring; gf180mcu_fd_io pads are out of scope for now.
        io=IoProvider(),
        dft=DftProvider(
            scan_flops={
                "gf180mcu_fd_sc_mcu7t5v0__dffq_1":
                    "gf180mcu_fd_sc_mcu7t5v0__sdffq_1",
                "gf180mcu_fd_sc_mcu7t5v0__dffq_2":
                    "gf180mcu_fd_sc_mcu7t5v0__sdffq_2",
                "gf180mcu_fd_sc_mcu7t5v0__dffrnq_1":
                    "gf180mcu_fd_sc_mcu7t5v0__sdffrnq_1",
                "gf180mcu_fd_sc_mcu7t5v0__dffrsnq_1":
                    "gf180mcu_fd_sc_mcu7t5v0__sdffrsnq_1",
                "gf180mcu_fd_sc_mcu7t5v0__dffsnq_1":
                    "gf180mcu_fd_sc_mcu7t5v0__sdffsnq_1",
            },
            test_clock_ports=("CLK",),
        ),
        physical=PhysicalProvider(
            # libs.tech/librelane/config.tcl: METAL_LAYER_NAMES Metal1..Metal5,
            # RT_MIN_LAYER Metal2, RT_MAX_LAYER Metal5.
            routing_layers=("Metal1", "Metal2", "Metal3", "Metal4", "Metal5"),
            # CLOCK_WIRE_RC_LAYERS "Metal2 Metal3 Metal4".
            clock_layers=("Metal2", "Metal3", "Metal4"),
            die_default=(1000, 1000),
        ),
        timing=TimingProvider(
            # gf180mcuD's LibreLane integration is characterised/validated at
            # the 5V corner set by upstream (pdk_compat hardcodes these).
            # 1.8V/3.3V corners exist on disk but are out of scope here.
            corners=("tt_025C_5v00", "ss_125C_4v50", "ff_n40C_5v50"),
            voltages=("5v00",),
            default_corner="tt_025C_5v00",
        ),
        analog=None,
        hbt=False,
        installed=True,
    ),
    # ICsprout 55LLULP 55nm.  Not a ciel install: the PDK lives in a local
    # checkout (~/icsprout55-pdk, an open_pdks-style install root) and is
    # exposed to LibreLane through a symlink farm under
    # ~/.litex-tapeout-pdks/ics55.  The provider's ``install`` uses the
    # ``local`` family: the root is the farm directory itself and the process
    # name is the symlink name inside it.
    "ics55": ProcessProvider(
        name="ics55",
        label="ICsprout 55LLULP 55nm (ics55_LLSC_H7CR, core 1.2V)",
        scls=("ics55_LLSC_H7CR", "ics55_LLSC_H7CL", "ics55_LLSC_H7CH"),
        default_scl="ics55_LLSC_H7CR",
        install=InstallLayout(
            family="local", library="ics55", revision="",
            # LibreLane 3-native LIB dict already in the PDK config — no
            # timing fixups needed.
            config_fixups=(),
        ),
        stdcell=StdCellProvider(
            library="ics55_LLSC_H7CR",
            inverter=("INVX1H7R", "A", "Y"),
            buffer="BUFX2H7R",
            buffer_pin=("A", "Y"),
            tie_high="TIEHIH7R",
            tie_low="TIELOH7R",
            tie_high_pin="Z",
            tie_low_pin="Z",
            # The H7 libraries carry NO antenna diode cell; the SCL config
            # leaves DIODE_CELL unset and antenna insertion is skipped.  Flow
            # configs must not enable diode insertion for this process.
            antenna_diode="",
            antenna_diode_pin="",
            fill=("FILLERX1H7R",),
            decap=("FILLCAPX1H7R",),
            # Delay tables in ics55_LLSC_H7CR_typ_tt_1p2_25_nldm.lib index
            # input slews 0..1 ns (index_1 0, 0.01567, ..., 1).  The SCL
            # config sets NO MAX_TRANSITION_CONSTRAINT at all, so the flow
            # config must pin one inside the characterised range.
            transition_range=(0.015, 1.0),
            max_fanout=10,
        ),
        clocking=ClockingProvider(
            # ICGX1H7R: posedge latch-postcontrol gate, pins CK/E/ECK.
            # NO test-bypass pin exists on the H7 ICG (unlike gf180/sky130):
            # usable for functional clock gating, but scan through a gated
            # domain is impossible — which M1 does not need anyway.
            clock_gate="ICGX1H7R",
            clock_gate_ports=("CK", "E", "ECK"),
            clock_gate_roles=("CK", "E", "ECK"),
            test_bypass=False,
        ),
        # No SRAM: the only ECOS SRAM macro ships LEF/Liberty/Verilog without
        # GDS or CDL, so it cannot enter a physical flow.  The user fetches
        # physical deliverables from ECOS Factory separately; until then this
        # process is smoke-only (min_soc, register-based memory).
        sram=(),
        io=IoProvider(),
        dft=DftProvider(),
        physical=PhysicalProvider(
            routing_layers=("MET1", "MET2", "MET3", "MET4"),
            clock_layers=("MET3", "MET4"),
            die_default=(300, 300),
        ),
        timing=TimingProvider(
            corners=("tt_025C_1v20", "ss_125C_1v08", "ff_n40C_1v32"),
            voltages=("1v20",),
            default_corner="tt_025C_1v20",
        ),
        analog=None,
        hbt=False,
        installed=True,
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
    # sky130 puts its corner/voltage list in the process-level librelane config
    # one directory up; include it so the scan sees that process's supplies.
    process_config = config.parent.parent / "config.tcl"
    if process_config.is_file() and process_config != config:
        text += "\n" + process_config.read_text(encoding="utf-8")
    voltages = tuple(sorted({
        item for item in ("1p20V", "1p50V", "1p80V", "1v80") if item in text
    }))
    if voltage is not None and voltage not in text:
        raise ValueError(f"{scl} is not configured for {voltage}; selected corners are {voltages or 'none'}")
    return ResolvedPdk(process, scl, root, pdk_dir, chosen.hbt, chosen.label,
                       voltages, chosen)
