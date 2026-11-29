import hashlib
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from litex_tapeout.flow.views import prepare_views
from litex_tapeout.ip.macro import load_macro_definition, resolve_view_path
from litex_tapeout.verify.crossview import physical_errors


ROOT = Path(__file__).resolve().parents[1]
MACRO_PATH = ROOT / "flow/analog/sg13cmos5l-bandgap.json"


class AnalogViewTest(unittest.TestCase):
    def test_generated_views_use_measured_multilayer_geometry(self):
        macro = load_macro_definition(MACRO_PATH)
        source_gds = resolve_view_path(macro, "gds")
        expected_hash = next(
            record.expected["sha256"]
            for record in macro.evidence
            if record.artifact_view == "gds"
        )
        self.assertEqual(
            hashlib.sha256(source_gds.read_bytes()).hexdigest(),
            expected_hash,
        )

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            views = prepare_views(macro, macro.source_root, output / "views")
            lef = views["lef"].read_text(encoding="utf-8")
            liberty = views["liberty"].read_text(encoding="utf-8")
            geometry = views["geometry"]

            self.assertIn("MACRO bandgap_top", lef)
            self.assertIn("FOREIGN bandgap_top 0 0", lef)
            self.assertIn("ORIGIN 0 0", lef)
            self.assertIn("SIZE 248.000 BY 135.514", lef)
            self.assertIn("RECT 98.000 67.710 114.000 68.710", lef)
            self.assertIn("RECT 243.250 80.960 243.750 81.460", lef)
            self.assertNotIn("RECT 0.000 1.000 1.000 2.000", lef)
            self.assertIn("\n  OBS\n", lef)
            self.assertEqual(geometry["cell"], macro.gds_cell)
            self.assertIn("Metal1", geometry["metal"])
            self.assertIn((90.25, 65.0), {
                tuple(label["point"]) for label in geometry["labels"]["vdd"]
            })
            self.assertEqual(physical_errors(
                lef,
                geometry,
                pins=macro.pins,
                cell=macro.cell,
                gds_cell=macro.gds_cell,
            ), [])
            self.assertTrue(views["gds"].is_file())
            self.assertIn("pg_pin(vdd)", liberty)
            self.assertIn("pin(vref)", liberty)
            for pin in macro.pins:
                self.assertTrue(geometry["pins"][pin.name])
                self.assertIn(f"PIN {pin.lef_name()}", lef)

    def test_user_lef_must_pass_physical_validation(self):
        macro = load_macro_definition(MACRO_PATH)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bad_lef = root / "user.lef"
            bad_lef.write_text("USER LEF\n", encoding="utf-8")
            views = dict(macro.views)
            views["lef"] = str(bad_lef)
            invalid_macro = replace(macro, views=views)
            with self.assertRaises(ValueError) as caught:
                prepare_views(invalid_macro, macro.source_root, root / "out")
            self.assertIn("BLOCKED", str(caught.exception))
            self.assertIn("PHY-001", str(caught.exception))
