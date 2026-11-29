import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from litex_tapeout.flow.instances import (
    has_failed_device_pex_evidence,
    partition_macro_errors,
)
from litex_tapeout.ip.macro import EvidenceRecord, load_macro_definition
from litex_tapeout.ip.views.gds import extract_pin_conductors
from litex_tapeout.ip.views.lef import emit_lef
from litex_tapeout.ip.views.liberty import emit_liberty
from litex_tapeout.ip.views.technology import physical_layers


class AnalogContractClassificationTest(unittest.TestCase):
    def test_only_recorded_device_inventory_failure_is_deferred(self):
        errors = [
            "PEX-001: schematic and PEX device inventories differ",
            "EVD-002: recorded device inventory disagrees with PEX SPICE",
            "EVD-001: GDS hash evidence does not match",
            "IP-005: generated pin order does not match",
        ]
        macro = SimpleNamespace(
            evidence=(
                EvidenceRecord(
                    id="PEX-001",
                    status="failed",
                    scope="device_pex",
                    summary="Measured device inventory is incomplete",
                ),
            )
        )
        blocking, signoff = partition_macro_errors(
            errors,
            defer_device_pex=has_failed_device_pex_evidence(macro),
        )
        self.assertEqual(signoff, (errors[0],))
        self.assertEqual(blocking, tuple(errors[1:]))

    def test_unrecorded_device_inventory_difference_blocks_integration(self):
        error = "PEX-001: schematic and PEX device inventories differ"
        blocking, signoff = partition_macro_errors([error])
        self.assertEqual(blocking, (error,))
        self.assertEqual(signoff, ())


class AnalogStepRunTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.step_index = 0

    def tearDown(self):
        self.temporary.cleanup()

    def test_distinct_liberty_corners_and_repeated_path_are_checked_once(self):
        fixture = self._macro_fixture("corner_master")
        repeated = fixture["liberty"]
        second_corner = self.root / "corner_master_slow.lib"
        second_corner.write_text(repeated.read_text(encoding="utf-8"), encoding="utf-8")
        fixture["generated"].lib = {
            "fast": [repeated, repeated],
            "slow": [second_corner],
        }
        config = self._config([fixture])
        state = self._state()
        step = self._step("Litex.CheckMacroContract", config, state)

        from litex_tapeout.verify import check_macro

        with patch("litex_tapeout.verify.check_macro", wraps=check_macro) as full_check:
            _, metrics = step.run(state)

        self.assertEqual(full_check.call_count, 1)
        self.assertEqual(metrics["litex__analog__device_pex_status"], "unverified")
        report = self._report(step, "macro_contract_report.json")
        self.assertEqual(report["integration_errors"], [])
        self.assertEqual(report["status"], "integrated")

    def test_invalid_liberty_alternate_reports_its_first_failing_path(self):
        fixture = self._macro_fixture("invalid_alternate_master")
        invalid = self.root / "invalid_alternate.lib"
        invalid_text = fixture["liberty"].read_text(encoding="utf-8")
        invalid_text = invalid_text.replace("pin(sig)", "pin(other)")
        invalid_text = invalid_text.replace(
            "    timing (sig) {\n    }\n",
            "",
        )
        invalid.write_text(invalid_text, encoding="utf-8")
        later_invalid = self.root / "later_invalid.lib"
        later_invalid.write_text("not a Liberty file", encoding="utf-8")
        fixture["generated"].lib = {
            "typical": [fixture["liberty"]],
            "slow": [invalid],
            "fast": [later_invalid],
        }
        config = self._config([fixture])
        state = self._state()
        step = self._step("Litex.CheckMacroContract", config, state)

        from librelane.steps import StepError
        from litex_tapeout.verify import check_macro

        with patch("litex_tapeout.verify.check_macro", wraps=check_macro) as full_check:
            with self.assertRaises(StepError) as failure:
                step.run(state)

        self.assertEqual(full_check.call_count, 1)
        self.assertIn(str(invalid), str(failure.exception))
        self.assertNotIn(str(later_invalid), str(failure.exception))
        report = self._report(step, "macro_contract_report.json")
        errors = report["macros"][0]["integration_errors"]
        self.assertTrue(
            any(
                error.startswith(f"TIM-001: generated Liberty {invalid}:")
                for error in errors
            )
        )
        self.assertTrue(
            any(
                error.startswith(f"TIM-002: generated Liberty {invalid}:")
                for error in errors
            )
        )
        self.assertFalse(any(str(later_invalid) in error for error in errors))

    def test_passed_pex_for_one_master_does_not_hide_another_without_records(self):
        recorded = self._macro_fixture("pex_recorded_master", pex_record=True)
        unrecorded = self._macro_fixture("pex_unrecorded_master")
        config = self._config([recorded, unrecorded])
        state = self._state()
        step = self._step("Litex.CheckMacroContract", config, state)

        _, metrics = step.run(state)

        self.assertEqual(metrics["litex__analog__device_pex_status"], "unverified")
        report = self._report(step, "macro_contract_report.json")
        self.assertEqual(report["device_pex"]["status"], "unverified")

    def test_same_definition_name_does_not_hide_missing_master_characterization(self):
        characterized = self._macro_fixture(
            "characterized_master",
            definition_name="shared-definition",
            pex_record=True,
            characterization={"method": "fixture"},
        )
        missing = self._macro_fixture(
            "uncharacterized_master",
            definition_name="shared-definition",
            pex_record=True,
        )
        config = self._config([characterized, missing])
        state = self._state(
            metrics={
                "litex__analog__connectivity_status": "passed",
                "litex__analog__boundary_rc_status": "passed",
                "litex__analog__streamout_status": "passed",
                "litex__analog__device_pex_status": "passed",
                "litex__analog__device_pex_errors": "[]",
            }
        )
        step = self._step("Litex.CheckAnalogSignoff", config, state)

        from librelane.steps import DeferredStepError

        with self.assertRaises(DeferredStepError) as failure:
            step.run(state)

        report = self._report(step, "analog_signoff_report.json")
        self.assertEqual(
            report["characterization_status"],
            {
                "characterized_master": "declared",
                "uncharacterized_master": "missing",
            },
        )
        self.assertIn("uncharacterized_master", str(failure.exception))

    def _macro_fixture(
        self,
        cell,
        *,
        definition_name=None,
        pex_record=False,
        characterization=None,
    ):
        import pya

        definition_name = definition_name or cell
        gds_cell = f"{cell}_raw"
        source_gds = self.root / f"{cell}_source.gds"
        layout = pya.Layout()
        layout.dbu = 0.001
        raw = layout.create_cell(gds_cell)
        raw.shapes(layout.layer(8, 0)).insert(pya.Box(0, 0, 1000, 1000))
        raw.shapes(layout.layer(8, 2)).insert(pya.Text("sig", pya.Trans(500, 500)))
        layout.write(str(source_gds))

        schematic = self.root / f"{cell}.spice"
        schematic.write_text(f".subckt {cell} sig\n.ends {cell}\n", encoding="utf-8")
        pex = self.root / f"{cell}_pex.spice"
        pex.write_text(f".subckt {gds_cell} sig\n.ends {gds_cell}\n", encoding="utf-8")

        evidence = [
            {
                "id": "GDS-001",
                "status": "measured",
                "scope": "artifact_integrity",
                "summary": "Temporary fixture GDS hash.",
                "artifact_view": "gds",
                "expected": {
                    "sha256": hashlib.sha256(source_gds.read_bytes()).hexdigest()
                },
            }
        ]
        if pex_record:
            evidence.append(
                {
                    "id": "PEX-001",
                    "status": "passed",
                    "scope": "device_pex",
                    "summary": "Fixture schematic and extracted inventories match.",
                    "artifact_view": "pex_spice",
                    "expected": {"device_counts": {}},
                    "observed": {"device_counts": {}},
                }
            )
        definition = {
            "name": definition_name,
            "kind": "analog",
            "cell": cell,
            "gds_cell": gds_cell,
            "pdk": "ihp-sg13cmos5l",
            "pins": [
                {
                    "name": "sig",
                    "direction": "output",
                    "electrical_type": "analog",
                    "role": "reference",
                }
            ],
            "views": {
                "gds": source_gds.name,
                "schematic_spice": schematic.name,
                "pex_spice": pex.name,
            },
            "view_interfaces": {
                "schematic_spice": {"cell": cell, "pins": ["sig"]},
                "pex_spice": {"cell": gds_cell, "pins": ["sig"]},
            },
            "source_root": str(self.root),
            "timing_paths": True,
            "evidence": evidence,
        }
        if characterization is not None:
            definition["characterization"] = characterization
        definition_path = self.root / f"{cell}.json"
        definition_path.write_text(json.dumps(definition), encoding="utf-8")
        macro = load_macro_definition(definition_path)

        geometry = extract_pin_conductors(
            source_gds,
            gds_cell,
            ["sig"],
            layers=physical_layers(macro.pdk),
        )
        lef = self.root / f"{cell}.lef"
        lef.write_text(emit_lef(macro, geometry), encoding="utf-8")
        normalized_gds = self.root / f"{cell}_normalized.gds"
        normalized = pya.Layout()
        normalized.read(str(source_gds))
        raw = normalized.cell(gds_cell)
        wrapper = normalized.create_cell(cell)
        wrapper.insert(pya.CellInstArray(raw.cell_index(), pya.Trans(0, 0)))
        normalized.write(str(normalized_gds))

        liberty = self.root / f"{cell}_typical.lib"
        liberty_text = emit_liberty(cell, macro.pins, geometry, timing_paths=True)
        liberty_text = liberty_text.replace(
            "  }\n}\n",
            "    timing (sig) {\n    }\n  }\n}\n",
            1,
        )
        liberty.write_text(liberty_text, encoding="utf-8")
        instance_name = f"u_{cell}"
        return {
            "cell": cell,
            "definition": definition_path,
            "instance": {
                "macro": cell,
                "name": instance_name,
                "connections": {
                    "sig": {
                        "name": f"N_{cell}",
                        "electrical_type": "analog",
                        "role": "reference",
                    }
                },
                "location": [10, 20],
                "orientation": "R0",
            },
            "liberty": liberty,
            "generated": SimpleNamespace(
                gds=[normalized_gds],
                lef=[lef],
                lib={"typical": [liberty]},
                instances={
                    instance_name: SimpleNamespace(
                        location=(10, 20),
                        orientation="R0",
                    )
                },
            ),
        }

    def _config(self, fixtures):
        manifest = self.root / f"instances_{self.step_index}.json"
        self.step_index += 1
        manifest.write_text(
            json.dumps(
                {
                    "definitions": {
                        fixture["cell"]: str(fixture["definition"])
                        for fixture in fixtures
                    },
                    "instances": [fixture["instance"] for fixture in fixtures],
                }
            ),
            encoding="utf-8",
        )
        return {
            "ANALOG_CONTRACTS": [str(manifest)],
            "PDK": "ihp-sg13cmos5l",
            "DESIGN_NAME": "analog_contract_fixture",
            "MACROS": {
                fixture["cell"]: fixture["generated"] for fixture in fixtures
            },
        }

    def _state(self, metrics=None):
        from librelane.state import State

        return State(metrics=metrics)

    def _step(self, step_id, config, state):
        from librelane.config import Config
        from litex_tapeout.flow.librelane_steps import register

        step_class = next(step for step in register() if step.id == step_id)
        step = step_class(
            config=Config(config),
            state_in=state,
            _no_filter_conf=True,
        )
        self.step_index += 1
        step.step_dir = str(self.root / f"step_{self.step_index}")
        Path(step.step_dir).mkdir()
        return step

    @staticmethod
    def _report(step, filename):
        return json.loads((Path(step.step_dir) / filename).read_text(encoding="utf-8"))
