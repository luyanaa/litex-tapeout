import json
import re
import unittest
from pathlib import Path

from litex_tapeout.flow.views import prepare_views
from litex_tapeout.ip.views.spice import model_counts, tracked_devices
from litex_tapeout.verify import check_macro
from litex_tapeout.verify.crossview import physical_errors


ROOT = Path(__file__).resolve().parents[1]
CONTRACT = json.loads((ROOT / "flow/analog/sg13cmos5l-bandgap.json").read_text(encoding="utf-8"))
SOURCE = ROOT / "deps/sg13cmos5l-bandgap"


class MacroLegalityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.views = prepare_views(CONTRACT, ROOT, ROOT / "build/analog/sg13cmos5l-bandgap-check")
        cls.schematic = (SOURCE / CONTRACT["schematic_spice"]).read_text(encoding="utf-8")
        cls.pex = (SOURCE / CONTRACT["pex_spice"]).read_text(encoding="utf-8")
        cls.lef = cls.views["lef"].read_text(encoding="utf-8")
        cls.liberty = cls.views["liberty"].read_text(encoding="utf-8")

    def test_real_bandgap_is_blocked_only_by_the_pex_inventory(self):
        errors = self._check()
        self.assertTrue(any(error.startswith("PEX-001") and "pnpMPA" in error for error in errors))
        self.assertFalse(any(error.startswith("PHY-001") or error.startswith("IP-005") for error in errors))
        self.assertEqual(tracked_devices(model_counts(self.schematic))["pnpMPA"], 3)
        self.assertNotIn("pg_pin(vref)", self.liberty)
        self.assertIn("pg_pin(vdd)", self.liberty)
        self.assertIn("is_analog : true", self.liberty)
        self.assertNotIn("area : 1;", self.liberty)

    def test_moving_a_pin_ten_microns_fails(self):
        start = self.lef.find("PIN vdd")
        end = self.lef.find("END vdd", start)
        def shift(match):
            values = [float(match.group(index)) + 10 for index in range(1, 5)]
            return "RECT " + " ".join(f"{value:.3f}" for value in values) + " ;"
        block = re.sub(r"RECT\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s*;", shift, self.lef[start:end])
        errors = physical_errors(self.lef[:start] + block + self.lef[end:], self.views["geometry"], CONTRACT["pin_class"])
        self.assertTrue(any(error.startswith("PHY-001") and "vdd" in error for error in errors))

    def test_swapped_pex_order_wrong_pdk_and_missing_timing_fail(self):
        swapped = json.loads(json.dumps(CONTRACT))
        swapped["views"]["pex"]["pins"] = ["vdd", "vss", "vref"]
        errors = check_macro(
            swapped, ROOT, "ihp-sg13cmos5l", self.views["geometry"], self.lef,
            self.schematic, self.pex, self.liberty,
        )
        self.assertTrue(any(error.startswith("IP-005") for error in errors))

        wrong_pdk = json.loads(json.dumps(CONTRACT))
        errors = check_macro(
            wrong_pdk, ROOT, "ihp-sg13g2", self.views["geometry"], self.lef,
            self.schematic, self.pex, self.liberty,
        )
        self.assertTrue(any(error.startswith("IP-001") for error in errors))

        timed = json.loads(json.dumps(CONTRACT))
        timed["timing_paths"] = True
        errors = check_macro(
            timed, ROOT, "ihp-sg13cmos5l", self.views["geometry"], self.lef,
            self.schematic, self.pex, self.liberty,
        )
        self.assertTrue(any(error.startswith("TIM-001") for error in errors))

        hashed = json.loads(json.dumps(CONTRACT))
        hashed["gds_sha256"] = "0" * 64
        errors = check_macro(
            hashed, ROOT, "ihp-sg13cmos5l", self.views["geometry"], self.lef,
            self.schematic, self.pex, self.liberty,
        )
        self.assertTrue(any(error.startswith("EVD-001") for error in errors))

    def test_dropping_one_pnp_fails_the_inventory(self):
        schematic = "XQ1 a b c pnpMPA\nXQ2 a b c pnpMPA\n"
        pex = "XQ1 a b c pnpMPA\n"
        contract = {
            "pins": ["vdd", "vss", "vref"],
            "views": {},
            "pdk": "ihp-sg13cmos5l",
            "gds_sha256": CONTRACT["gds_sha256"],
            "schematic_spice": CONTRACT["schematic_spice"],
            "pex_spice": CONTRACT["pex_spice"],
            "gds": CONTRACT["gds"],
            "source_root": CONTRACT["source_root"],
        }
        from litex_tapeout.verify.connectivity import connectivity_errors
        errors = connectivity_errors(contract, schematic, pex)
        self.assertTrue(any(error.startswith("PEX-001") and "pnpMPA" in error for error in errors))

    def _check(self):
        return check_macro(
            CONTRACT, ROOT, "ihp-sg13cmos5l", self.views["geometry"], self.lef,
            self.schematic, self.pex, self.liberty,
        )
