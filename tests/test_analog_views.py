import tempfile
import textwrap
import unittest
from pathlib import Path

from litex_tapeout.flow.views import prepare_views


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
            for pin in contract["pins"]:
                self.assertIn(f"PIN {pin}", lef)
                self.assertIn(f"pin({pin})", liberty)

    def test_user_views_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            spice = root / "macro.spice"
            spice.write_text(".subckt macro vdd vss vref\n.ends\n", encoding="utf-8")
            lef = root / "user.lef"
            liberty = root / "user.lib"
            lef.write_text("USER LEF\n", encoding="utf-8")
            liberty.write_text("USER LIB\n", encoding="utf-8")
            contract = {
                "cell": "unused",
                "pins": ["vdd", "vss", "vref"],
                "schematic_spice": spice,
                "gds": Path("unused.gds"),
                "lef": lef,
                "liberty": liberty,
            }
            views = prepare_views(contract, root, root / "out")
            self.assertEqual(views["lef"].read_text(encoding="utf-8"), "USER LEF\n")
            self.assertEqual(views["liberty"].read_text(encoding="utf-8"), "USER LIB\n")
