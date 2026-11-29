#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import json
import os
import re
import sys
from concurrent.futures import Future
from pathlib import Path

from litex_tapeout.flow.instances import (
    generated_liberty_errors,
    generated_macro_views,
    has_failed_device_pex_evidence,
    load_analog_instances,
    partition_macro_errors,
    unique_paths,
)


_STEPS = None
_FLOW = None


def register():
    """Register the stateful analog steps and the LitexAnalog flow."""
    global _STEPS, _FLOW
    if _STEPS is not None:
        return _STEPS

    from typing import List, Optional

    from librelane.common import Path as StatePath
    from librelane.config import Variable
    from librelane.flows.classic import Classic
    from librelane.flows.flow import Flow
    from librelane.state import DesignFormat
    from librelane.steps import DeferredStepError, KLayout, Odb, OpenROAD, Step, StepError
    from librelane.steps.openroad import OpenROADStep

    contracts = Variable(
        "ANALOG_CONTRACTS",
        Optional[List[str]],
        "Canonical analog instance manifest JSON paths.",
        default=None,
    )

    def _context(config):
        manifests = tuple(
            Path(path).resolve() for path in (config.get("ANALOG_CONTRACTS") or ())
        )
        if not manifests:
            return (), (), {}, {}
        try:
            instances = load_analog_instances(manifests)
            if not instances:
                raise StepError("ANALOG_CONTRACTS contains no macro instances")
            views, errors = generated_macro_views(config, instances)
        except StepError:
            raise
        except (OSError, TypeError, ValueError, KeyError) as error:
            raise StepError(
                f"Could not resolve analog macro instances: {error}"
            ) from error
        if errors:
            raise StepError(
                "Could not resolve analog macro instances:\n" + "\n".join(errors)
            )
        engine_macros = {
            master: {
                key: [str(path) for path in master_views[key]]
                for key in ("gds", "lef")
            }
            for master, master_views in views.items()
        }
        return manifests, instances, views, engine_macros

    def _state_with_updates(state, updates):
        return state.__class__(state, overrides=updates, metrics=state.metrics)

    def _engine(
        step, action, state_in, *, physical_check=None, constraints_ready=None,
        fixed_signal_projection=None,
    ):
        manifests, instances, _, macros = _context(step.config)
        if not instances:
            return {}, {}

        call_number = getattr(step, "_analog_engine_call_number", 0)
        step._analog_engine_call_number = call_number + 1
        directory = Path(step.step_dir)
        stem = f"analog-{action}-{call_number}"
        request_path = directory / f"{stem}.request.json"
        report_path = directory / f"{stem}.report.json"
        request = {
            "action": action,
            "input_odb": str(Path(state_in[DesignFormat.ODB]).resolve()),
            "report": str(report_path.resolve()),
            "manifests": [str(path) for path in manifests],
            "macros": macros,
            "design_name": step.config["DESIGN_NAME"],
        }
        mutating = action in {"bind", "constraints", "route", "guard"}
        output_odb = directory / f"{stem}.odb"
        output_def = directory / f"{stem}.def"
        if mutating:
            request["output_odb"] = str(output_odb.resolve())
            request["output_def"] = str(output_def.resolve())
        if physical_check is not None:
            request["physical_check"] = physical_check
        if constraints_ready is not None:
            request["constraints_ready"] = constraints_ready
        if fixed_signal_projection is not None:
            request["fixed_signal_projection"] = fixed_signal_projection
        request_path.write_text(json.dumps(request, indent=2) + "\n", encoding="utf-8")

        environment = os.environ.copy()
        python_paths = [str(Path(__file__).resolve().parents[2])]
        python_paths.extend(
            path
            for path in sys.path
            if path and ("site-packages" in path or "dist-packages" in path)
        )
        python_paths.extend(environment.get("PYTHONPATH", "").split(os.pathsep))
        environment["PYTHONPATH"] = os.pathsep.join(
            dict.fromkeys(filter(None, python_paths))
        )
        command = [
            OpenROADStep.get_openroad_path(),
            "-python",
            "-exit",
            "-no_splash",
            str(Path(__file__).with_name("odb_analog.py").resolve()),
            str(request_path.resolve()),
        ]
        step.run_subprocess(
            command,
            env=environment,
            log_to=directory / f"{stem}.log",
        )

        if not report_path.is_file():
            raise StepError(f"Analog engine action {action!r} did not write its report")
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise StepError(
                f"Analog engine action {action!r} wrote an invalid report: {error}"
            ) from error
        if not isinstance(report, dict):
            raise StepError(f"Analog engine action {action!r} report is not a JSON object")
        if not mutating:
            return {}, report
        if not output_odb.is_file() or not output_def.is_file():
            raise StepError(f"Analog engine action {action!r} did not write both ODB and DEF")
        return {
            DesignFormat.ODB: StatePath(str(output_odb)),
            DesignFormat.DEF: StatePath(str(output_def)),
        }, report

    class AnalogMutationGuardMixin:
        _analog_constraints_ready = True
        _analog_physical_check = False
        _project_fixed_signals = False

        def run(self, state_in, **kwargs):
            if not self.config.get("ANALOG_CONTRACTS"):
                return super().run(state_in, **kwargs)
            before, _ = _engine(
                self,
                "guard",
                state_in,
                physical_check=self._analog_physical_check,
                constraints_ready=self._analog_constraints_ready,
                fixed_signal_projection="enter" if self._project_fixed_signals else None,
            )
            guarded_input = _state_with_updates(state_in, before)
            future = Future()
            future.set_result(guarded_input)
            self.state_in = future

            view_updates, metrics = super().run(guarded_input, **kwargs)
            stage_output = _state_with_updates(guarded_input, view_updates)
            after, _ = _engine(
                self,
                "guard",
                stage_output,
                physical_check=self._analog_physical_check,
                constraints_ready=self._analog_constraints_ready,
                fixed_signal_projection="leave" if self._project_fixed_signals else None,
            )
            view_updates.update(after)
            return view_updates, metrics

    def _guarded(step_class, *, constraints_ready, physical_check=False, project_fixed_signals=False):
        guarded = type(
            step_class.__name__,
            (AnalogMutationGuardMixin, step_class),
            {
                "_analog_constraints_ready": constraints_ready,
                "_analog_physical_check": physical_check,
                "_project_fixed_signals": project_fixed_signals,
                "__module__": step_class.__module__,
            },
        )
        # CompositeStep computes its configuration in __init_subclass__.
        guarded.config_vars = [*guarded.config_vars, contracts]
        return guarded

    class AnalogGlobalAntennaCheck(OpenROAD.CheckAntennas):
        config_vars = [*OpenROAD.CheckAntennas.config_vars, contracts]

        def run(self, state_in, **kwargs):
            if self.config.get("ANALOG_CONTRACTS"):
                # Only the read-only pre-DRT check sees the projected state.
                views, _ = _engine(
                    self, "guard", state_in, physical_check=True, fixed_signal_projection="enter",
                )
                state_in = _state_with_updates(state_in, views)
            return super().run(state_in, **kwargs)

    @Step.factory.register()
    class ResolveMacroInstances(Step):
        id = "Litex.ResolveMacroInstances"
        name = "Resolve Analog Macro Instances"
        inputs = []
        outputs = []
        config_vars = [contracts]

        def run(self, state_in, **kwargs):
            manifests, instances, views, _ = _context(self.config)
            if not instances:
                return {}, {}
            result = {
                "manifests": [str(path) for path in manifests],
                "instances": [
                    {
                        "master": instance.macro.cell,
                        "name": instance.name,
                        "origin_um": list(instance.location),
                        "orientation": instance.orientation,
                        "bindings": {
                            pin: net.name for pin, net in instance.connections.items()
                        },
                    }
                    for instance in instances
                ],
                "generated_views": {
                    master: {key: [str(path) for path in paths] for key, paths in mapping.items()}
                    for master, mapping in views.items()
                },
            }
            _write_json(Path(self.step_dir) / "resolved_analog_instances.json", result)
            return {}, {"litex__analog__instance_count": len(instances)}

    @Step.factory.register()
    class CheckMacroContract(Step):
        id = "Litex.CheckMacroContract"
        name = "Check Analog Macro Contract"
        inputs = []
        outputs = []
        config_vars = [contracts]

        def run(self, state_in, **kwargs):
            manifests, instances, views, _ = _context(self.config)
            if not instances:
                return {}, {}
            target_pdk = self.config.get("PDK")
            if not target_pdk:
                raise StepError("Analog contract checking requires the selected PDK")

            from litex_tapeout.flow.views import _canonicalize_pin_names, _view_pin_name, extract_pin_conductors
            from litex_tapeout.ip.macro import resolve_view_path
            from litex_tapeout.ip.views.technology import physical_layers
            from litex_tapeout.verify import check_macro
            from litex_tapeout.verify.streamout import normalized_gds_errors

            by_master = {}
            for instance in instances:
                by_master.setdefault(instance.macro.cell, instance.macro)
            results = []
            integration_errors = []
            device_pex_errors = []
            deferred_device_pex_errors = []
            pex_statuses = {}
            for master, macro in by_master.items():
                mapping = views[master]
                source_gds = resolve_view_path(macro, "gds")
                source_names = [_view_pin_name(pin, "gds") for pin in macro.pins]
                geometry = extract_pin_conductors(
                    source_gds,
                    macro.gds_cell,
                    source_names,
                    layers=physical_layers(macro.pdk),
                )
                _canonicalize_pin_names(geometry, macro.pins, source_names)
                lef = "\n".join(
                    path.read_text(encoding="utf-8") for path in mapping["lef"]
                )
                liberty_paths = unique_paths(mapping["lib"])
                errors = normalized_gds_errors(
                    source_gds, macro.gds_cell, mapping["gds"][0], master
                )
                liberty = None
                if liberty_paths:
                    try:
                        liberty = liberty_paths[0].read_text(encoding="utf-8")
                    except (OSError, UnicodeError):
                        # The per-file check below reports the failing path.
                        liberty = ""
                macro_errors = check_macro(
                    macro,
                    source_root=macro.source_root,
                    target_pdk=target_pdk,
                    geometry=geometry,
                    lef=lef,
                    liberty=liberty,
                )
                if liberty_paths:
                    macro_errors = [
                        error for error in macro_errors
                        if error.partition(":")[0] not in {"TIM-001", "TIM-002"}
                    ]
                    macro_errors.extend(generated_liberty_errors(macro, liberty_paths))
                errors.extend(macro_errors)
                errors = list(dict.fromkeys(errors))
                blocking, deferred = partition_macro_errors(
                    errors,
                    defer_device_pex=has_failed_device_pex_evidence(macro),
                )
                integration_errors.extend(f"{master}: {error}" for error in blocking)
                for error in errors:
                    if error.partition(":")[0] in {"PEX-001", "PEX-002", "EVD-002"}:
                        device_pex_errors.append(f"{master}: {error}")
                deferred_device_pex_errors.extend(
                    f"{master}: {error}" for error in deferred
                )
                results.append(
                    {
                        "master": master,
                        "source_gds": str(macro.views.get("gds")),
                        "generated_gds": [str(path) for path in mapping["gds"]],
                        "generated_lef": [str(path) for path in mapping["lef"]],
                        "generated_liberty": [str(path) for path in mapping["lib"]],
                        "integration_errors": list(blocking),
                        "device_pex_signoff_errors": list(deferred),
                        "device_pex_evidence": [
                            {
                                "id": record.id,
                                "scope": record.scope,
                                "status": record.status,
                                "summary": record.summary,
                                "expected": record.expected,
                                "observed": record.observed,
                            }
                            for record in macro.evidence
                            if record.scope == "device_pex"
                        ],
                    }
                )

            for master, macro in by_master.items():
                pex_records = tuple(
                    record for record in macro.evidence if record.scope == "device_pex"
                )
                master_errors = tuple(
                    error for error in device_pex_errors if error.startswith(f"{master}:")
                )
                if master_errors or any(record.status == "failed" for record in pex_records):
                    pex_statuses[master] = "failed"
                elif not pex_records or any(
                    record.status in {"blocked", "unverified"} for record in pex_records
                ):
                    pex_statuses[master] = "unverified"
                elif any(record.status == "measured" for record in pex_records):
                    pex_statuses[master] = "measured"
                else:
                    pex_statuses[master] = "passed"
            if any(status == "failed" for status in pex_statuses.values()):
                pex_status = "failed"
            elif len(pex_statuses) != len(by_master) or any(
                status == "unverified" for status in pex_statuses.values()
            ):
                pex_status = "unverified"
            elif any(status == "measured" for status in pex_statuses.values()):
                pex_status = "measured"
            else:
                pex_status = "passed"
            report = {
                "design_name": self.config["DESIGN_NAME"],
                "manifests": [str(path) for path in manifests],
                "status": "blocked" if integration_errors else "integrated",
                "integration_errors": integration_errors,
                "device_pex": {
                    "status": pex_status,
                    "by_master": pex_statuses,
                    "errors": device_pex_errors,
                    "deferred_integration_errors": deferred_device_pex_errors,
                },
                "macros": results,
            }
            _write_json(Path(self.step_dir) / "macro_contract_report.json", report)
            if integration_errors:
                raise StepError("\n".join(integration_errors))
            if pex_status != "passed":
                self.warn(
                    f"Device PEX signoff status is {pex_status}; physical integration may "
                    "continue, but final analog signoff remains blocked."
                )
            return {}, {
                "litex__analog__device_pex_status": pex_status,
                "litex__analog__device_pex_errors": json.dumps(device_pex_errors),
            }

    @Step.factory.register()
    class BindAnalogNets(Step):
        id = "Litex.BindAnalogNets"
        name = "Bind Analog Nets"
        inputs = [DesignFormat.ODB]
        outputs = [DesignFormat.ODB, DesignFormat.DEF]
        config_vars = [contracts]

        def run(self, state_in, **kwargs):
            updates, _ = _engine(self, "bind", state_in, constraints_ready=False)
            return updates, {}

    @Step.factory.register()
    class ApplyAnalogConstraints(Step):
        id = "Litex.ApplyAnalogConstraints"
        name = "Apply Analog Constraints"
        inputs = [DesignFormat.ODB]
        outputs = [DesignFormat.ODB, DesignFormat.DEF]
        config_vars = [contracts]

        def run(self, state_in, **kwargs):
            updates, _ = _engine(self, "constraints", state_in)
            return updates, {}

    @Step.factory.register()
    class RouteAnalogNets(Step):
        id = "Litex.RouteAnalogNets"
        name = "Route Analog Nets"
        inputs = [DesignFormat.ODB]
        outputs = [DesignFormat.ODB, DesignFormat.DEF]
        config_vars = [contracts]

        def run(self, state_in, **kwargs):
            updates, _ = _engine(self, "route", state_in)
            routed_state = _state_with_updates(state_in, updates)
            guarded, _ = _engine(
                self,
                "guard",
                routed_state,
                physical_check=True,
                constraints_ready=True,
            )
            updates.update(guarded)
            return updates, {}

    @Step.factory.register()
    class CheckAnalogConnectivity(Step):
        id = "Litex.CheckAnalogConnectivity"
        name = "Check Analog Connectivity"
        inputs = [DesignFormat.ODB]
        outputs = []
        config_vars = [contracts]

        def run(self, state_in, **kwargs):
            if not self.config.get("ANALOG_CONTRACTS"):
                return {}, {}
            _, report = _engine(self, "check", state_in)
            _write_json(Path(self.step_dir) / "analog_connectivity_report.json", report)
            return {}, {"litex__analog__connectivity_status": "passed"}

    @Step.factory.register()
    class ExtractAnalogBoundary(Step):
        id = "Litex.ExtractAnalogBoundary"
        name = "Extract Analog Boundary"
        inputs = [DesignFormat.ODB, DesignFormat.SPEF]
        outputs = []
        config_vars = [contracts]

        def run(self, state_in, **kwargs):
            if not self.config.get("ANALOG_CONTRACTS"):
                return {}, {}
            _, odb_report = _engine(self, "placements", state_in)
            boundary_nets = odb_report.get("boundary_nets")
            if not isinstance(boundary_nets, dict) or not boundary_nets:
                raise StepError("OpenDB did not report actual analog boundary SPEF terminals")
            spefs = state_in.get(DesignFormat.SPEF)
            if not isinstance(spefs, dict) or not spefs:
                raise StepError("OpenRCX did not provide corner-indexed State SPEF artifacts")

            from litex_tapeout.verify.boundary import extract_boundary_spef

            corners = {}
            used_names = set()
            for corner, source in spefs.items():
                base = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(corner)).strip("._")
                base = base or "corner"
                safe_corner = base
                suffix = 1
                while safe_corner in used_names:
                    safe_corner = f"{base}-{suffix}"
                    suffix += 1
                used_names.add(safe_corner)
                output = Path(self.step_dir) / (
                    f"{self.config['DESIGN_NAME']}.{safe_corner}.analog-boundary.spef"
                )
                corner_report = extract_boundary_spef(source, output, boundary_nets)
                corners[str(corner)] = {
                    "source_spef": str(source),
                    "selected_spef": str(output),
                    **corner_report,
                }
            report = {
                "design_name": self.config["DESIGN_NAME"],
                "full_state_spef_preserved": True,
                "state_spef_corners": list(spefs),
                "boundary_nets": boundary_nets,
                "corners": corners,
            }
            _write_json(Path(self.step_dir) / "analog_boundary_report.json", report)
            return {}, {
                "litex__analog__boundary_rc_status": "passed",
                "litex__analog__boundary_corner_count": len(corners),
            }

    @Step.factory.register()
    class CheckAnalogStreamout(Step):
        id = "Litex.CheckAnalogStreamout"
        name = "Check Analog Streamout"
        inputs = [DesignFormat.ODB, DesignFormat.KLAYOUT_GDS.mkOptional()]
        outputs = []
        config_vars = [
            contracts,
            next(var for var in Classic.config_vars if var.name == "RUN_KLAYOUT_STREAMOUT"),
        ]

        def run(self, state_in, **kwargs):
            if not self.config.get("ANALOG_CONTRACTS"):
                return {}, {}
            if not self.config["RUN_KLAYOUT_STREAMOUT"]:
                raise StepError("Analog signoff requires KLayout.StreamOut to run")
            _, report = _engine(self, "placements", state_in)
            placements = report.get("placements")
            if not isinstance(placements, list) or not placements:
                raise StepError("OpenDB did not report actual macro placements for streamout")
            from litex_tapeout.verify.streamout import streamout_errors

            gds = state_in.get_by_df(DesignFormat.KLAYOUT_GDS)
            if gds is None:
                raise StepError("KLayout.StreamOut did not provide a GDS artifact")
            errors = streamout_errors(
                gds,
                self.config["DESIGN_NAME"],
                placements,
            )
            _write_json(
                Path(self.step_dir) / "analog_streamout_report.json",
                {
                    "design_name": self.config["DESIGN_NAME"],
                    "gds": str(gds),
                    "placements": placements,
                    "errors": errors,
                    "status": "blocked" if errors else "passed",
                },
            )
            if errors:
                raise StepError("\n".join(errors))
            return {}, {"litex__analog__streamout_status": "passed"}

    @Step.factory.register()
    class CheckAnalogSignoff(Step):
        id = "Litex.CheckAnalogSignoff"
        name = "Check Analog Device Signoff"
        inputs = []
        outputs = []
        config_vars = [contracts]

        def run(self, state_in, **kwargs):
            manifests, instances, _, _ = _context(self.config)
            if not instances:
                return {}, {}
            metrics = state_in.metrics
            required_proofs = {
                "connectivity": metrics.get("litex__analog__connectivity_status"),
                "boundary_rc": metrics.get("litex__analog__boundary_rc_status"),
                "streamout": metrics.get("litex__analog__streamout_status"),
            }
            missing_proofs = [
                name for name, status in required_proofs.items() if status != "passed"
            ]
            pex_status = metrics.get("litex__analog__device_pex_status")
            try:
                pex_errors = json.loads(metrics.get("litex__analog__device_pex_errors", "[]"))
            except (TypeError, json.JSONDecodeError):
                pex_errors = ["invalid device PEX findings metric"]
            if pex_status == "failed" and not pex_errors:
                pex_errors = ["device PEX failure recorded without diagnostic details"]

            macros_by_master = {}
            for instance in instances:
                macros_by_master.setdefault(instance.macro.cell, instance.macro)
            characterization_status = {
                master: "declared" if macro.characterization else "missing"
                for master, macro in macros_by_master.items()
            }
            characterizations = {
                master: macro.characterization
                for master, macro in macros_by_master.items()
            }
            characterization_missing = sorted(
                master for master, status in characterization_status.items()
                if status == "missing"
            )
            report = {
                "design_name": self.config["DESIGN_NAME"],
                "manifests": [str(path) for path in manifests],
                "status": "blocked",
                "tapeout_readiness": "not established by this analog-device report",
                "physical_proofs": required_proofs,
                "device_pex": {"status": pex_status, "errors": pex_errors},
                "characterization": characterizations,
                "characterization_status": characterization_status,
                "additional_signoff": (
                    "LibreLane DRC, LVS, and timing results are separate signoff limits; "
                    "this device-PEX report does not waive or replace them."
                ),
            }
            _write_json(Path(self.step_dir) / "analog_signoff_report.json", report)
            if missing_proofs:
                raise StepError(
                    "Analog device signoff reached without completed physical proofs: "
                    + ", ".join(missing_proofs)
                )
            failures = list(pex_errors) if pex_status != "passed" else []
            if pex_status != "passed" and not pex_errors:
                failures.append(f"device PEX evidence status is {pex_status}")
            failures.extend(
                f"{name}: macro characterization is not provided"
                for name in characterization_missing
            )
            if failures:
                message = (
                    "Analog device signoff failed after connectivity, boundary-RC, and "
                    "streamout proofs: " + "; ".join(failures)
                )
                self.err(message)
                raise DeferredStepError(message)
            report["status"] = "passed"
            _write_json(Path(self.step_dir) / "analog_signoff_report.json", report)
            return {}, {"litex__analog__device_signoff_status": "passed"}


    class OriginalPowerConnections(Odb.SetPowerConnections):
        config_vars = [*Odb.SetPowerConnections.config_vars, contracts]

        def run(self, state_in, **kwargs):
            if self.config.get("ANALOG_CONTRACTS"):
                return {}, {}
            return super().run(state_in, **kwargs)

    class GuardedAnalogPowerConnections(
        AnalogMutationGuardMixin, Odb.SetPowerConnections
    ):
        id = "Litex.AnalogSetPowerConnections"
        name = "Analog Set Power Connections"
        _analog_constraints_ready = False
        config_vars = [*Odb.SetPowerConnections.config_vars, contracts]

        def run(self, state_in, **kwargs):
            if not self.config.get("ANALOG_CONTRACTS"):
                return {}, {}
            return super().run(state_in, **kwargs)

    power_connections = GuardedAnalogPowerConnections
    guarded_steps = [
        (OpenROAD.CutRows, False, False),
        (OpenROAD.TapEndcapInsertion, False, False),
        (Odb.AddPDNObstructions, False, False),
        (OpenROAD.GeneratePDN, False, False),
        (Odb.RemovePDNObstructions, False, False),
        (Odb.AddRoutingObstructions, False, False),
        (OpenROAD.GlobalPlacementSkipIO, True, True),
        (OpenROAD.IOPlacement, True, True),
        (Odb.CustomIOPlacement, True, True),
        (Odb.ApplyDEFTemplate, True, True),
        (OpenROAD.GlobalPlacement, True, True),
        (OpenROAD.RepairDesignPostGPL, True, True),
        (Odb.ManualGlobalPlacement, True, True),
        (OpenROAD.DetailedPlacement, True, True),
        (OpenROAD.CTS, True, True),
        (OpenROAD.ResizerTimingPostCTS, True, True),
        (OpenROAD.GlobalRouting, True, True),
        (OpenROAD.RepairDesignPostGRT, True, True),
        (Odb.DiodesOnPorts, True, True),
        (Odb.HeuristicDiodeInsertion, True, True),
        (OpenROAD.RepairAntennas, True, True),
        (OpenROAD.ResizerTimingPostGRT, True, True),
        (OpenROAD.DetailedRouting, True, True),
        (Odb.RemoveRoutingObstructions, True, True),
        (OpenROAD.FillInsertion, True, True),
    ]
    protected_steps = [
        (step_class.id, _guarded(
            step_class,
            constraints_ready=constraints_ready,
            physical_check=physical_check,
            project_fixed_signals=step_class in {
                OpenROAD.RepairDesignPostGRT, OpenROAD.RepairAntennas,
                OpenROAD.ResizerTimingPostGRT,
            },
        ))
        for step_class, constraints_ready, physical_check in guarded_steps
    ]

    @Flow.factory.register("LitexAnalog")
    class LitexAnalog(Classic):
        pass

    substitutions = [
        ("-Yosys.Synthesis", ResolveMacroInstances),
        ("+Litex.ResolveMacroInstances", CheckMacroContract),
        ("Odb.SetPowerConnections", OriginalPowerConnections),
        ("OpenROAD.CheckAntennas", AnalogGlobalAntennaCheck),
        ("+Odb.ManualMacroPlacement", BindAnalogNets),
        ("+Litex.BindAnalogNets", ApplyAnalogConstraints),
        ("+Litex.ApplyAnalogConstraints", power_connections),
        ("+Odb.AddRoutingObstructions", RouteAnalogNets),
        ("+OpenROAD.DetailedRouting", CheckAnalogConnectivity),
        ("+OpenROAD.RCX", ExtractAnalogBoundary),
        # Record independent analog evidence before native tool failures can stop signoff.
        ("KLayout.StreamOut", None),
        ("-Magic.StreamOut", KLayout.StreamOut),
        ("+KLayout.StreamOut", CheckAnalogStreamout),
        ("+Litex.CheckAnalogStreamout", CheckAnalogSignoff),
        *protected_steps,
    ]
    LitexAnalog = LitexAnalog.Substitute(substitutions)
    Flow.factory.register("LitexAnalog")(LitexAnalog)
    _STEPS = [
        ResolveMacroInstances,
        CheckMacroContract,
        BindAnalogNets,
        ApplyAnalogConstraints,
        RouteAnalogNets,
        CheckAnalogConnectivity,
        ExtractAnalogBoundary,
        CheckAnalogStreamout,
        CheckAnalogSignoff,
    ]
    _FLOW = LitexAnalog
    return _STEPS


def analog_flow():
    register()
    return _FLOW


def _write_json(path, value):
    Path(path).write_text(
        json.dumps(value, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )
