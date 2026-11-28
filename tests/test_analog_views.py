import tempfile
import textwrap
import unittest
from pathlib import Path

from litex_tapeout.flow.views import prepare_views, preserve_text, uncovered_pins


class AnalogViewTest(unittest.TestCase):
    def test_generated_views_cover_every_spice_pin(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            spice = root / "macro.spice"
            gds = Path("deps/sg13cmos5l-bandgap/layout/sg13cmos5l-bandgap_top/sg13cmos5l-bandgap_top.gds")
            spice.write_text(".subckt macro vdd vss vref\n.ends\n", encoding="utf-8")
            contract = {
                "cell": "sg13cmos5l_bandgap_top",
                "pins": ["vdd", "vss", "vref"],
                "schematic_spice": spice,
                "gds": gds,
            }
            views = prepare_views(contract, root, root / "out")
            lef = views["lef"].read_text(encoding="utf-8")
            liberty = views["liberty"].read_text(encoding="utf-8")
            self.assertIn("MACRO sg13cmos5l_bandgap_top", lef)
            self.assertIn("SIZE 248.000 BY 135.514", lef)
            self.assertIn("RECT 98.000 67.710 114.000 68.710", lef)
            self.assertIn("RECT 243.250 80.960 243.750 81.460", lef)
            self.assertNotIn("RECT 0.000 1.000 1.000 2.000", lef)
            self.assertNotIn("SYMMETRY X", lef)
            self.assertNotIn("SYMMETRY Y", lef)
            self.assertIn("FOREIGN sg13cmos5l_bandgap_top", lef)
            self.assertIn("\n  OBS\n", lef)
            labels = views["geometry"]["labels"]
            self.assertEqual(labels["vdd"], [90.25, 65.0])
            self.assertEqual(labels["vss"], [165.25, 67.5])
            self.assertEqual(labels["vref"], [225.0, 78.0])
            self.assertEqual(uncovered_pins(lef, views["geometry"]["pins"]), [])
            for pin in contract["pins"]:
                self.assertIn(f"PIN {pin}", lef)
                self.assertIn(f"pin({pin})", liberty)

    def test_user_text_is_copied_but_not_accepted_as_a_view(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            lef = root / "user.lef"
            lef.write_text("USER LEF\n", encoding="utf-8")
            self.assertEqual(preserve_text(lef), "USER LEF\n")
            contract = {
                "cell": "sg13cmos5l_bandgap_top",
                "pins": ["vdd", "vss", "vref"],
                "schematic_spice": root / "macro.spice",
                "gds": Path("deps/sg13cmos5l-bandgap/layout/sg13cmos5l-bandgap_top/sg13cmos5l-bandgap_top.gds"),
                "lef": lef,
            }
            (root / "macro.spice").write_text(".subckt macro vdd vss vref\n.ends\n", encoding="utf-8")
            with self.assertRaises(ValueError) as caught:
                prepare_views(contract, root, root / "out")
            self.assertIn("BLOCKED", str(caught.exception))
            self.assertIn("PHY-001", str(caught.exception))
