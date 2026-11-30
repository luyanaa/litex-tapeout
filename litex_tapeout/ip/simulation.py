"""Simulation precision and mixed-signal boundary contracts.

A macro contract says what an IP *is* electrically; it also has to say how it is
*simulated*, and those are two independent choices.  The previous single-scale
"AMS-0/1/2" ladder mixed them, which is why "AMS-2" could be satisfied by
declaring that PEX exists.  This module splits them:

``F0..F4`` (fidelity)
    what the model *is*: ideal RTL, characterized behaviour, Verilog-A/OSDI,
    schematic SPICE, or device PEX plus boundary RC.

``C0..C4`` (coupling)
    how it is *co-simulated*: standalone, stimulus replay, sampled,
    event-synchronized, or a tightly coupled subsystem.

Any pair is meaningful -- ``F4 + C0`` is a post-layout standalone run, ``F1 +
C3`` is a fast SoC firmware regression with one asynchronous peripheral -- and
each half is validated against the artifacts it claims, not against a name.
"""

from __future__ import annotations

from dataclasses import dataclass

FIDELITY_LEVELS = ("F0", "F1", "F2", "F3", "F4")
COUPLING_LEVELS = ("C0", "C1", "C2", "C3", "C4")

FIDELITY_DESCRIPTIONS = {
    "F0": "ideal RTL: firmware, CSR and protocol behaviour",
    "F1": "characterized/RNM: system tolerance, latency, fault injection",
    "F2": "Verilog-A or compact model: continuous analog dynamics",
    "F3": "schematic SPICE: transistor-level verification",
    "F4": "device PEX plus boundary RC: post-layout verification",
}
COUPLING_DESCRIPTIONS = {
    "C0": "standalone simulation, IP characterization",
    "C1": "stimulus replay, one-way control validation",
    "C2": "sampled co-simulation, synchronized slow peripherals",
    "C3": "event-synchronized co-simulation, asynchronous analog peripherals",
    "C4": "tightly coupled subsystem (PLL, CDR, analog feedback)",
}

#: What a fidelity level may be built from, and which simulator consumes it.
FIDELITY_VIEW_KINDS = {
    "F0": ("systemverilog", "verilog"),
    "F1": ("characterized",),
    "F2": ("verilog_a", "osdi"),
    "F3": ("spice",),
    "F4": ("spice",),
}
FIDELITY_SIMULATORS = {
    "F0": ("verilator", "icarus"),
    "F1": ("python",),
    "F2": ("ngspice", "xyce"),
    "F3": ("ngspice", "xyce"),
    "F4": ("ngspice", "xyce"),
}
VIEW_KINDS = frozenset({"systemverilog", "verilog", "characterized", "verilog_a", "osdi", "spice"})

BRIDGE_DIRECTIONS = frozenset({"digital_to_analog", "analog_to_digital", "electrical"})


class SimulationContractError(ValueError):
    """A simulation contract cannot describe an executable simulation."""


@dataclass(frozen=True)
class SimulationView:
    """One simulation implementation of an IP at one fidelity level."""

    fidelity: str
    kind: str
    path: str | None = None
    simulator: str | None = None
    corner: str | None = None
    post_layout: bool = False

    def __post_init__(self):
        if self.fidelity not in FIDELITY_LEVELS:
            raise SimulationContractError(
                f"fidelity must be one of {FIDELITY_LEVELS}, not {self.fidelity!r}"
            )
        if self.kind not in VIEW_KINDS:
            raise SimulationContractError(
                f"{self.fidelity}: kind must be one of {sorted(VIEW_KINDS)}"
            )
        allowed = FIDELITY_VIEW_KINDS[self.fidelity]
        if self.kind not in allowed:
            raise SimulationContractError(
                f"{self.fidelity}: cannot be built from a {self.kind!r} view; allowed {allowed}"
            )
        if self.simulator is not None and self.simulator not in FIDELITY_SIMULATORS[self.fidelity]:
            raise SimulationContractError(
                f"{self.fidelity}: simulator {self.simulator!r} is not one of "
                f"{FIDELITY_SIMULATORS[self.fidelity]}"
            )
        if self.post_layout and self.fidelity != "F4":
            raise SimulationContractError(
                f"{self.fidelity}: a post-layout view is F4, not {self.fidelity}"
            )
        if self.fidelity == "F4" and not self.post_layout:
            raise SimulationContractError(
                "F4: a device-PEX view must be marked post_layout=True"
            )
        if self.fidelity == "F4" and self.corner is None:
            raise SimulationContractError("F4: a post-layout view needs an explicit corner")
        if self.fidelity != "F0" and self.path is None:
            raise SimulationContractError(f"{self.fidelity}: a non-RTL view needs a model file")


@dataclass(frozen=True)
class BridgeContract:
    """The semantics of one digital/analog boundary node.

    ``direction="electrical"`` is the important case: the node is an electrical
    net that must be connected as a real node inside the analog island, so no
    Boolean bridge is generated for it at all.
    """

    name: str
    direction: str
    discipline: str | None = None
    domain: str | None = None
    # digital -> analog
    rise_time_ns: float | None = None
    fall_time_ns: float | None = None
    output_impedance_ohm: float | None = None
    high_z: bool = False
    # analog -> digital
    threshold_high_v: float | None = None
    threshold_low_v: float | None = None
    hysteresis_v: float | None = None
    delay_ns: float | None = None
    unknown_state: str | None = None

    def __post_init__(self):
        if not self.name or not isinstance(self.name, str):
            raise SimulationContractError("bridge name must be a non-empty string")
        if self.direction not in BRIDGE_DIRECTIONS:
            raise SimulationContractError(
                f"{self.name}: direction must be one of {sorted(BRIDGE_DIRECTIONS)}"
            )
        digital_fields = {
            "rise_time_ns": self.rise_time_ns,
            "fall_time_ns": self.fall_time_ns,
            "output_impedance_ohm": self.output_impedance_ohm,
            "threshold_high_v": self.threshold_high_v,
            "threshold_low_v": self.threshold_low_v,
            "hysteresis_v": self.hysteresis_v,
            "delay_ns": self.delay_ns,
        }
        if self.direction == "electrical":
            boolean_fields = sorted(
                [name for name, value in digital_fields.items() if value is not None]
                + (["domain"] if self.domain else [])
            )
            if boolean_fields:
                raise SimulationContractError(
                    f"{self.name}: an electrical node must be connected inside the analog island, "
                    f"so it cannot carry digital bridge fields {boolean_fields}"
                )
            if self.discipline is None:
                raise SimulationContractError(
                    f"{self.name}: an electrical node declares its discipline (e.g. 'electrical')"
                )
            return
        if self.direction == "digital_to_analog":
            if self.domain is None:
                raise SimulationContractError(
                    f"{self.name}: a digital driver needs the supply domain it switches"
                )
            if self.rise_time_ns is None or self.fall_time_ns is None:
                raise SimulationContractError(
                    f"{self.name}: a digital driver needs rise_time_ns and fall_time_ns; an ideal "
                    f"0 V/1.2 V step is not a driver model"
                )
            if self.threshold_high_v is not None or self.threshold_low_v is not None:
                raise SimulationContractError(
                    f"{self.name}: a digital_to_analog node has no analog decision threshold"
                )
            return
        if self.threshold_high_v is None or self.threshold_low_v is None:
            raise SimulationContractError(
                f"{self.name}: an analog_to_digital node needs threshold_high_v and threshold_low_v"
            )
        if self.threshold_high_v <= self.threshold_low_v:
            raise SimulationContractError(
                f"{self.name}: threshold_high_v must exceed threshold_low_v"
            )
        if self.hysteresis_v is not None and self.hysteresis_v < 0:
            raise SimulationContractError(f"{self.name}: hysteresis_v cannot be negative")
        if self.rise_time_ns is not None:
            raise SimulationContractError(
                f"{self.name}: a digital_to_analog field belongs on the driver side"
            )


@dataclass(frozen=True)
class SimulationProfile:
    """Which view and which coupling an instance is simulated with."""

    instance: str
    view: SimulationView
    coupling: str
    analog_island: str | None = None
    sync_tolerance_ns: float | None = None

    def __post_init__(self):
        if not self.instance or not isinstance(self.instance, str):
            raise SimulationContractError("profile instance must be a non-empty string")
        if self.coupling not in COUPLING_LEVELS:
            raise SimulationContractError(
                f"{self.instance}: coupling must be one of {COUPLING_LEVELS}"
            )
        if self.coupling in {"C3", "C4"} and self.view.fidelity == "F0":
            raise SimulationContractError(
                f"{self.instance}: {self.coupling} needs a continuously varying model, not an "
                f"ideal RTL view (F0)"
            )
        if self.coupling in {"C2", "C3", "C4"} and self.sync_tolerance_ns is None:
            raise SimulationContractError(
                f"{self.instance}: {self.coupling} declares the synchronization tolerance it must "
                f"not exceed"
            )
        if self.coupling == "C4" and self.analog_island is None:
            raise SimulationContractError(
                f"{self.instance}: C4 is a coupled subsystem, so it must name its analog island"
            )

    @property
    def level(self):
        return f"{self.view.fidelity}+{self.coupling}"
