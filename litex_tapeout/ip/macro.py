#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import json
from dataclasses import dataclass, field
from pathlib import Path


ELECTRICAL_TYPES = frozenset({"digital", "analog", "supply", "ground"})
PIN_DIRECTIONS = frozenset({"input", "output", "inout"})
IMPLEMENTATION_POLICIES = frozenset({
    "autoroute", "shielded", "fixed", "differential", "no_buffer", "no_tie", "cts_allowed",
})
def is_body_bias_pin(pin):
    """True for a supply/ground pin that exists to bias the well or bulk.

    Such pins belong to a supply domain but are not its power or ground rail, so
    they are validated separately instead of forcing every hard macro with a
    body terminal into a special case.
    """
    return "body" in (pin.role or "").lower() or "bulk" in (pin.role or "").lower()


CANONICAL_VIEWS = frozenset({
    "verilog_blackbox",
    "behavioral_verilog",
    "liberty",
    "lef",
    "gds",
    "schematic_spice",
    "cdl",
    "pex_spice",
})
_LEGACY_VIEW_NAMES = frozenset({"vh", "lib", "schematic", "pex", "verilog", "layout"})
_INTEGRATION_MODES = frozenset({"flat", "island", "hierarchical"})
POWER_DOMAIN_PURPOSES = frozenset({"core", "io", "array", "memory", "analog"})
BODY_BIAS_MODES = frozenset({"none", "grounded", "separate"})

_MACRO_FIELDS = frozenset({
    "name",
    "cell",
    "gds_cell",
    "pdk",
    "pins",
    "views",
    "view_interfaces",
    "source_root",
    "timing_paths",
    "evidence",
    "kind",
    "integration",
    "power_domains",
    "keepout_um",
    "behavioral_source",
    "characterization",
    "electrical",
    "provenance",
})


@dataclass(frozen=True)
class Pin:
    name: str
    direction: str
    electrical_type: str
    role: str
    policies: frozenset[str] = field(default_factory=frozenset)
    supply_domain: str | None = None
    pair: str | None = None
    view_names: dict = field(default_factory=dict)

    def __post_init__(self):
        if not self.name or not isinstance(self.name, str):
            raise ValueError("pin name must be a non-empty string")
        if self.direction not in PIN_DIRECTIONS:
            raise ValueError(f"{self.name}: invalid direction {self.direction!r}")
        if self.electrical_type not in ELECTRICAL_TYPES:
            raise ValueError(f"{self.name}: invalid electrical_type {self.electrical_type!r}")
        if not self.role or not isinstance(self.role, str):
            raise ValueError(f"{self.name}: role must be a non-empty string")
        if self.electrical_type in {"supply", "ground"}:
            if not self.supply_domain:
                raise ValueError(f"{self.name}: supply and ground pins require an explicit supply_domain")
        elif self.supply_domain is not None:
            raise ValueError(f"{self.name}: only supply and ground pins may have a supply_domain")
        view_names = dict(self.view_names)
        invalid_views = sorted(set(view_names) - CANONICAL_VIEWS)
        if invalid_views:
            raise ValueError(f"{self.name}: view_names must use canonical names: {invalid_views}")
        object.__setattr__(self, "policies", _policies(self.policies, self.name))
        object.__setattr__(self, "view_names", view_names)

    def lef_name(self):
        return self.view_names.get("lef", self.name)


@dataclass(frozen=True)
class EvidenceRecord:
    id: str
    status: str
    scope: str
    summary: str
    artifact_view: str | None = None
    expected: dict = field(default_factory=dict)
    observed: dict = field(default_factory=dict)

    def __post_init__(self):
        if not self.id or not self.scope or not self.summary:
            raise ValueError("evidence records require id, scope, and summary")
        if self.status not in {"measured", "passed", "failed", "blocked", "unverified"}:
            raise ValueError(f"{self.id}: invalid evidence status {self.status!r}")
        if self.artifact_view is not None and self.artifact_view not in CANONICAL_VIEWS:
            raise ValueError(f"{self.id}: invalid artifact view {self.artifact_view!r}")
        object.__setattr__(self, "expected", dict(self.expected))
        object.__setattr__(self, "observed", dict(self.observed))


@dataclass(frozen=True)
class PowerDomain:
    """One supply domain, declared once instead of re-derived from pin strings.

    A pin carries a ``supply_domain`` *name*; the electrical intent of that
    domain (nominal voltage, purpose, whether its ground may be shared with
    another domain, how its body/bulk is biased) lives here, so an SRAM with
    ``VDD!``/``VDDARRAY!`` and an analog island with ``AVDD`` are described by
    the same object instead of by provider-specific YAML.
    """

    name: str
    voltage_v: float | None = None
    purpose: str = "core"
    shared_ground: bool = False
    body_bias: str = "none"

    def __post_init__(self):
        if not self.name or not isinstance(self.name, str):
            raise ValueError("power domain name must be a non-empty string")
        if self.voltage_v is not None:
            try:
                voltage = float(self.voltage_v)
            except (TypeError, ValueError) as error:
                raise ValueError(f"{self.name}: voltage_v must be a number") from error
            if voltage <= 0:
                raise ValueError(f"{self.name}: voltage_v must be positive")
            object.__setattr__(self, "voltage_v", voltage)
        if self.purpose not in POWER_DOMAIN_PURPOSES:
            raise ValueError(
                f"{self.name}: purpose must be one of {sorted(POWER_DOMAIN_PURPOSES)}"
            )
        if self.body_bias not in BODY_BIAS_MODES:
            raise ValueError(
                f"{self.name}: body_bias must be one of {sorted(BODY_BIAS_MODES)}"
            )


@dataclass(frozen=True)
class MacroDefinition:
    """Facts and view interfaces for one reusable hard IP."""

    name: str
    cell: str
    gds_cell: str
    pdk: str
    pins: tuple[Pin, ...]
    views: dict
    view_interfaces: dict = field(default_factory=dict)
    source_root: Path | None = None
    timing_paths: bool = False
    evidence: tuple[EvidenceRecord, ...] = ()
    kind: str | None = None
    integration: str = "flat"
    keepout_um: float = 0
    behavioral_source: str | None = None
    characterization: dict | None = None
    electrical: dict = field(default_factory=dict)
    provenance: dict = field(default_factory=dict)
    power_domains: tuple[PowerDomain, ...] = ()

    def __post_init__(self):
        for field_name in ("name", "cell", "gds_cell", "pdk"):
            if not getattr(self, field_name):
                raise ValueError(f"macro {field_name} must be a non-empty string")
        pins = tuple(self.pins)
        if not pins:
            raise ValueError(f"{self.name}: a macro requires at least one pin")
        if any(not isinstance(pin, Pin) for pin in pins):
            raise TypeError(f"{self.name}: pins must be Pin objects")
        names = [pin.name for pin in pins]
        if len(names) != len(set(names)):
            raise ValueError(f"{self.name}: pin names must be unique")

        views = dict(self.views)
        legacy = sorted(_LEGACY_VIEW_NAMES.intersection(views))
        if legacy:
            raise ValueError(f"{self.name}: non-canonical view names are not allowed: {legacy}")
        unknown = sorted(set(views) - CANONICAL_VIEWS)
        if unknown:
            raise ValueError(f"{self.name}: unknown canonical views: {unknown}")

        interfaces = dict(self.view_interfaces)
        invalid_interfaces = sorted(set(interfaces) - CANONICAL_VIEWS)
        if invalid_interfaces:
            raise ValueError(
                f"{self.name}: view_interfaces must use canonical names: {invalid_interfaces}"
            )
        if any(not isinstance(interface, dict) for interface in interfaces.values()):
            raise TypeError(f"{self.name}: each view interface must be a mapping")

        domains = {}
        for pin in pins:
            if pin.electrical_type in {"supply", "ground"}:
                domain = domains.setdefault(
                    pin.supply_domain, {"supply": [], "ground": [], "body": []})
                domain["body" if is_body_bias_pin(pin) else pin.electrical_type].append(pin.name)
        object.__setattr__(self, "power_domains", tuple(self.power_domains or ()))
        declared = {domain.name: domain for domain in self.power_domains}
        if len(declared) != len(self.power_domains):
            raise ValueError(f"{self.name}: duplicate power domain declarations")
        if declared:
            undeclared = sorted(set(domains) - set(declared))
            if undeclared:
                raise ValueError(
                    f"{self.name}: pins use undeclared power domain(s) {undeclared}"
                )
            for name, domain in declared.items():
                pins_by_role = domains.get(name)
                if pins_by_role is None:
                    raise ValueError(f"{self.name}: power domain {name!r} declares no pins")
                has_body = bool(pins_by_role["body"])
                if domain.body_bias == "separate" and not has_body:
                    raise ValueError(
                        f"{self.name}: power domain {name!r} declares a separate body bias but "
                        f"has no body/bulk pin"
                    )
                if domain.body_bias == "none" and has_body:
                    raise ValueError(
                        f"{self.name}: power domain {name!r} has a body/bulk pin but declares "
                        f"body_bias='none'"
                    )

        for domain, pins_by_role in domains.items():
            # A hard macro such as an SRAM legitimately has several supplies
            # (VDD!/VDDARRAY!) and body-bias pins; what it may not have is a
            # domain without a supply or without a ground reference.
            if not pins_by_role["supply"]:
                raise ValueError(
                    f"{self.name}: supply_domain {domain!r} requires at least one supply pin"
                )
            if not pins_by_role["ground"]:
                raise ValueError(
                    f"{self.name}: supply_domain {domain!r} requires at least one ground pin"
                )

        differential_pairs = {}
        for pin in pins:
            if pin.pair:
                differential_pairs.setdefault(pin.pair, []).append(pin.name)
        for pair, pair_pins in differential_pairs.items():
            if len(pair_pins) != 2:
                raise ValueError(
                    f"{self.name}: differential pair {pair!r} must contain exactly two pins"
                )

        if self.kind not in {None, "analog", "digital"}:
            raise ValueError(f"{self.name}: kind must be analog or digital when provided")
        if self.integration not in _INTEGRATION_MODES:
            raise ValueError(f"{self.name}: unknown integration mode {self.integration!r}")

        evidence = tuple(self.evidence)
        if any(not isinstance(record, EvidenceRecord) for record in evidence):
            raise TypeError(f"{self.name}: evidence must contain EvidenceRecord objects")
        object.__setattr__(self, "pins", pins)
        object.__setattr__(self, "views", views)
        object.__setattr__(self, "view_interfaces", interfaces)
        object.__setattr__(self, "source_root", Path(self.source_root) if self.source_root is not None else None)
        object.__setattr__(self, "evidence", evidence)
        object.__setattr__(self, "electrical", dict(self.electrical))
        object.__setattr__(self, "provenance", dict(self.provenance))
        if self.characterization is not None:
            object.__setattr__(self, "characterization", dict(self.characterization))


@dataclass(frozen=True)
class NetContract:
    """One actual SoC net and its independent electrical/routing contract."""

    name: str
    electrical_type: str
    role: str
    policies: frozenset[str] = field(default_factory=frozenset)
    routing: dict | None = None

    def __post_init__(self):
        if not self.name or not isinstance(self.name, str):
            raise ValueError("net name must be a non-empty string")
        if self.electrical_type not in ELECTRICAL_TYPES:
            raise ValueError(f"{self.name}: invalid electrical_type {self.electrical_type!r}")
        if not self.role or not isinstance(self.role, str):
            raise ValueError(f"{self.name}: role must be a non-empty string")
        object.__setattr__(self, "policies", _policies(self.policies, self.name))
        if self.routing is not None:
            object.__setattr__(self, "routing", dict(self.routing))


@dataclass(frozen=True)
class MacroInstance:
    """One placed SoC instance, with an explicit binding for every macro pin."""

    macro: MacroDefinition
    name: str
    connections: dict[str, NetContract]
    location: tuple[float, float]
    orientation: str = "R0"

    def __post_init__(self):
        if not isinstance(self.macro, MacroDefinition):
            raise TypeError("MacroInstance.macro must be a MacroDefinition")
        if not self.name:
            raise ValueError("macro instance name must be non-empty")
        location = tuple(self.location)
        if len(location) != 2:
            raise ValueError(f"{self.name}: location must contain x and y")
        object.__setattr__(self, "location", location)
        object.__setattr__(self, "connections", dict(self.connections))


def load_macro_definition(path, source_root=None):
    """Load the one canonical MacroDefinition JSON schema."""
    contract_path = Path(path).resolve()
    data = json.loads(contract_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{contract_path}: macro definition must be a JSON object")
    unknown = sorted(set(data) - _MACRO_FIELDS)
    if unknown:
        raise ValueError(f"{contract_path}: unknown macro contract fields: {unknown}")
    pins = tuple(Pin(**pin) for pin in data["pins"])
    evidence = tuple(EvidenceRecord(**record) for record in data.get("evidence", ()))
    declared_root = data.get("source_root", ".")
    root = Path(source_root) if source_root is not None else Path(declared_root)
    if source_root is None and not root.is_absolute():
        root = contract_path.parent / root
    return MacroDefinition(
        name=data["name"],
        cell=data["cell"],
        gds_cell=data["gds_cell"],
        pdk=data["pdk"],
        pins=pins,
        views=dict(data.get("views", {})),
        view_interfaces=dict(data.get("view_interfaces", {})),
        source_root=root.resolve(),
        timing_paths=bool(data.get("timing_paths", False)),
        evidence=evidence,
        kind=data.get("kind"),
        integration=data.get("integration", "flat"),
        keepout_um=float(data.get("keepout_um", 0)),
        behavioral_source=data.get("behavioral_source"),
        characterization=data.get("characterization"),
        electrical=dict(data.get("electrical", {})),
        provenance=dict(data.get("provenance", {})),
    )


def resolve_view_path(macro, view, source_root=None):
    """Resolve a canonical view that consists of exactly one source file."""
    paths = _resolve_view_paths(macro, view, source_root)
    if len(paths) != 1:
        raise ValueError(f"{macro.name}: {view} must resolve to exactly one path")
    return paths[0]


def _resolve_view_paths(macro, view, source_root=None):
    if not isinstance(macro, MacroDefinition):
        raise TypeError("view path resolution requires a MacroDefinition")
    if view not in CANONICAL_VIEWS:
        raise ValueError(f"{view!r} is not a canonical view name")
    if view not in macro.views:
        raise KeyError(f"{macro.name}: no {view} view is defined")
    paths = tuple(Path(path) for path in _view_path_values(macro.views[view]))
    root = Path(source_root) if source_root is not None else macro.source_root
    root = Path(".") if root is None else root
    return tuple(path.resolve() if path.is_absolute() else (root / path).resolve() for path in paths)


def load_instances(path):
    """Load a SoC binding document whose definitions reference canonical JSON files."""
    config_path = Path(path).resolve()
    data = json.loads(config_path.read_text(encoding="utf-8"))
    definitions = {}
    for identifier, reference in data["definitions"].items():
        definition_path = Path(reference)
        if not definition_path.is_absolute():
            definition_path = config_path.parent / definition_path
        definitions[identifier] = load_macro_definition(definition_path)

    instances = []
    for config in data["instances"]:
        try:
            macro = definitions[config["macro"]]
        except KeyError as error:
            raise ValueError(f"{config.get('name', '<unnamed>')}: unknown macro definition {error.args[0]!r}") from error
        connections = {}
        for pin_name, net in config["connections"].items():
            if not isinstance(net, dict):
                raise ValueError(f"{config['name']}.{pin_name}: connection must define a NetContract")
            connections[pin_name] = NetContract(**net)
        instance = MacroInstance(
            macro=macro,
            name=config["name"],
            connections=connections,
            location=tuple(config["location"]),
            orientation=config.get("orientation", "R0"),
        )
        errors = _instance_errors(instance)
        if errors:
            raise ValueError("; ".join(errors))
        instances.append(instance)
    _check_master_consistency(instances)
    return tuple(instances)


def _view_path_values(value):
    if isinstance(value, (str, Path)):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _view_path_values(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _view_path_values(child)
    else:
        raise TypeError(f"view paths must be strings, paths, lists, or mappings, got {type(value).__name__}")


def _instance_errors(instance):
    errors = []
    pins = {pin.name: pin for pin in instance.macro.pins}
    supplied = set(instance.connections)
    for name in sorted(pins.keys() - supplied):
        errors.append(f"{instance.name}.{name}: missing net binding")
    for name in sorted(supplied - pins.keys()):
        errors.append(f"{instance.name}.{name}: connection is not a macro pin")
    for name in sorted(pins.keys() & supplied):
        net = instance.connections[name]
        if not isinstance(net, NetContract):
            errors.append(f"{instance.name}.{name}: connection must be a NetContract")
        elif net.electrical_type != pins[name].electrical_type:
            errors.append(
                f"{instance.name}.{name}: net electrical_type {net.electrical_type!r} "
                f"does not match pin electrical_type {pins[name].electrical_type!r}"
            )
    return errors


def _policies(value, owner):
    if isinstance(value, str):
        raise ValueError(f"{owner}: policies must be a collection, not a string")
    policies = frozenset(value)
    unknown = policies - IMPLEMENTATION_POLICIES
    if unknown:
        raise ValueError(f"{owner}: unknown implementation policies: {sorted(unknown)}")
    return policies


def _check_master_consistency(instances):
    masters = {}
    nets = {}
    names = set()
    for instance in instances:
        if instance.name in names:
            raise ValueError(f"duplicate macro instance name {instance.name!r}")
        names.add(instance.name)
        cell = instance.macro.cell
        previous = masters.setdefault(cell, instance.macro)
        if previous != instance.macro:
            raise ValueError(f"{instance.name}: conflicting MacroDefinition for logical master {cell!r}")
        for pin_name, net in instance.connections.items():
            previous_net = nets.setdefault(net.name, net)
            if previous_net != net:
                raise ValueError(
                    f"{instance.name}.{pin_name}: conflicting NetContract for actual net {net.name!r}"
                )
