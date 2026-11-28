#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

from dataclasses import dataclass, field


DIGITAL_KINDS = {"digital", "clock"}
ANALOG_KINDS = {"analog_io", "differential", "vref", "power", "ground", "phy"}
PIN_KINDS = DIGITAL_KINDS | ANALOG_KINDS
MACRO_KINDS = {"digital", "analog"}
INTEGRATION_MODES = {"flat", "island", "hierarchical"}
SUPPLY_KINDS = {"power", "ground"}

_COMMON_VIEWS = ("verilog_blackbox", "lef", "gds", "cdl")
_ANALOG_VIEWS = ("pex_spice", "electrical", "physical")


@dataclass(frozen=True)
class Pin:
    name: str
    direction: str
    kind: str
    pair: str | None = None
    view_names: dict = field(default_factory=dict)

    def lef_name(self):
        return self.view_names.get("lef", self.name)


@dataclass(frozen=True)
class MacroDefinition:
    """One hard IP. ``digital`` and ``analog`` are both composable macro kinds."""

    name: str
    kind: str
    pins: tuple
    views: dict
    timing_paths: bool = False
    integration: str = "flat"
    keepout_um: float = 0
    behavioral_source: str | None = None
    characterization: dict | None = None

    @classmethod
    def from_mapping(cls, data):
        pins = tuple(
            Pin(
                name=pin["name"],
                direction=pin["direction"],
                kind=pin["kind"],
                pair=pin.get("pair"),
                view_names=dict(pin.get("view_names", {})),
            )
            for pin in data["pins"]
        )
        return cls(
            name=data["name"],
            kind=data["kind"],
            pins=pins,
            views=dict(data.get("views", {})),
            timing_paths=bool(data.get("timing_paths", False)),
            integration=data.get("integration", "flat"),
            keepout_um=float(data.get("keepout_um", 0)),
            behavioral_source=data.get("behavioral_source"),
            characterization=data.get("characterization"),
        )


def check_macro(macro, stage="integrate"):
    """Return contract violations. An empty list is the only pass."""
    errors = []
    if macro.kind not in MACRO_KINDS:
        errors.append(f"{macro.name}: kind {macro.kind!r} is not digital or analog")
    if macro.integration not in INTEGRATION_MODES:
        errors.append(f"{macro.name}: integration {macro.integration!r} is unknown")
    if macro.integration == "hierarchical":
        errors.append(f"{macro.name}: hierarchical integration is not in phase 1")
    if macro.integration == "island" and macro.keepout_um <= 0:
        errors.append(f"{macro.name}: an analog island requires a positive keepout")
    if macro.behavioral_source == "liberty":
        errors.append(f"{macro.name}: Liberty is a timing boundary, not an analog behavioral model")

    for pin in macro.pins:
        if pin.kind not in PIN_KINDS:
            errors.append(f"{macro.name}.{pin.name}: unknown pin kind {pin.kind}")

    pairs = {}
    for pin in macro.pins:
        if pin.kind == "differential":
            pairs.setdefault(pin.pair, []).append(pin.name)
    for pair, names in pairs.items():
        if pair is None or len(names) != 2:
            errors.append(f"{macro.name}: differential pair {pair!r} must contain exactly two pins")

    required = list(_COMMON_VIEWS)
    if macro.kind == "analog":
        required.extend(_ANALOG_VIEWS)
    if any(pin.kind in DIGITAL_KINDS for pin in macro.pins):
        required.append("behavioral_verilog")
    if macro.timing_paths:
        required.append("liberty")
    if stage == "signoff":
        required.append("characterization")
    for view in required:
        if not macro.views.get(view):
            errors.append(f"{macro.name}: missing {view}")
    if stage == "signoff" and not macro.characterization:
        errors.append(f"{macro.name}: signoff requires characterization separate from Liberty")
    return errors
