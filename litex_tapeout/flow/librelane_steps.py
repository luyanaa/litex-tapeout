#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import json
from pathlib import Path

from litex_tapeout.flow.views import extract_pin_conductors, uncovered_pins
from litex_tapeout.ip.macro import ANALOG_KINDS
from litex_tapeout.ip.steps import check_routes, routes_from_def


_STEPS = None
_FLOW = None


def register():
    """Register the analog steps and the LitexAnalog flow. Safe to call more than once."""
    global _STEPS, _FLOW
    if _STEPS is not None:
        return _STEPS
    from typing import List, Optional

    from librelane.config import Variable
    from librelane.flows.classic import Classic
    from librelane.flows.flow import Flow
    from librelane.state import DesignFormat
    from librelane.steps import Step, StepError

    contracts = Variable(
        "ANALOG_CONTRACTS",
        Optional[List[str]],
        "Analog macro contract JSON paths. Empty skips every Litex analog step.",
        default=None,
    )

    def _load(config):
        loaded = []
        for path in config.get("ANALOG_CONTRACTS") or []:
            loaded.append(json.loads(Path(path).read_text(encoding="utf-8")))
        return loaded

    @Step.factory.register()
    class CheckMacroContract(Step):
        id = "Litex.CheckMacroContract"
        name = "Check Analog Macro Contract"
        inputs = []
        outputs = []
        config_vars = [contracts]

        def run(self, state_in, **kwargs):
            errors = []
            for contract in _load(self.config):
                geometry = extract_pin_conductors(
                    _contract_path(contract, "gds"),
                    contract.get("gds_cell", contract["cell"]),
                    contract["pins"],
                    contract.get("pin_layer"),
                )
                for pin in contract["pins"]:
                    if not geometry["pins"].get(pin):
                        errors.append(f"{contract['cell']}.{pin}: GDS label has no conductor")
                lef = contract.get("lef")
                if lef:
                    errors.extend(uncovered_pins(Path(lef).read_text(encoding="utf-8"), geometry["pins"]))
            if errors:
                raise StepError("\n".join(errors))
            return {}, {}

    @Step.factory.register()
    class ApplyAnalogConstraints(Step):
        id = "Litex.ApplyAnalogConstraints"
        name = "Apply Analog Constraints"
        inputs = []
        outputs = []
        config_vars = [contracts]

        def run(self, state_in, **kwargs):
            lines = []
            for contract in _load(self.config):
                for pin, kind in contract.get("pin_class", {}).items():
                    if kind in ANALOG_KINDS or kind in {"power", "ground"}:
                        lines.append(f"set_dont_touch [get_nets {{{contract['cell']}/{pin}}}]")
            Path(self.step_dir, "analog.sdc").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
            return {}, {}

    @Step.factory.register()
    class RouteAnalogNets(Step):
        id = "Litex.RouteAnalogNets"
        name = "Route Analog Nets"
        inputs = [DesignFormat.DEF]
        outputs = []
        config_vars = [contracts]

        def run(self, state_in, **kwargs):
            loaded = _load(self.config)
            if not loaded:
                return {}, {}
            errors = check_routes(routes_from_def(Path(state_in[DesignFormat.DEF]).read_text(encoding="utf-8"), loaded))
            if errors:
                raise StepError("\n".join(errors))
            return {}, {}

    @Step.factory.register()
    class CheckAnalogConnectivity(Step):
        id = "Litex.CheckAnalogConnectivity"
        name = "Check Analog Connectivity"
        inputs = [DesignFormat.DEF]
        outputs = []
        config_vars = [contracts]

        def run(self, state_in, **kwargs):
            loaded = _load(self.config)
            if not loaded:
                return {}, {}
            routes = routes_from_def(Path(state_in[DesignFormat.DEF]).read_text(encoding="utf-8"), loaded)
            errors = [
                f"{route['net']}: {cell} ties an analog {route['kind']} pin"
                for route in routes
                if route["kind"] in {"power", "ground", "vref"}
                for cell in route.get("cells", ())
                if "tie" in cell.lower()
            ]
            if errors:
                raise StepError("\n".join(errors))
            return {}, {}

    @Step.factory.register()
    class ExtractAnalogBoundary(Step):
        id = "Litex.ExtractAnalogBoundary"
        name = "Extract Analog Boundary"
        inputs = []
        outputs = []
        config_vars = [contracts]

        def run(self, state_in, **kwargs):
            errors = [
                f"{contract['name']}: {contract['pex_gap']}"
                for contract in _load(self.config)
                if contract.get("pex_gap")
            ]
            if errors:
                raise StepError("\n".join(errors))
            return {}, {}

    steps = [
        CheckMacroContract,
        ApplyAnalogConstraints,
        RouteAnalogNets,
        CheckAnalogConnectivity,
        ExtractAnalogBoundary,
    ]

    @Flow.factory.register("LitexAnalog")
    class LitexAnalog(Classic):
        pass

    LitexAnalog = LitexAnalog.Substitute([
        ("-OpenROAD.Floorplan", CheckMacroContract),
        ("-OpenROAD.Floorplan", ApplyAnalogConstraints),
        ("+OpenROAD.DetailedRouting", ExtractAnalogBoundary),
        ("+OpenROAD.DetailedRouting", CheckAnalogConnectivity),
        ("+OpenROAD.DetailedRouting", RouteAnalogNets),
    ])
    Flow.factory.register("LitexAnalog")(LitexAnalog)
    _STEPS = steps
    _FLOW = LitexAnalog
    return steps


def analog_flow():
    register()
    return _FLOW


def _contract_path(contract, key):
    path = Path(contract[key])
    if path.is_file():
        return path
    rooted = Path(contract.get("source_root", ".")) / path
    if rooted.is_file():
        return rooted
    raise FileNotFoundError(path)
