import dataclasses
import re
import unittest
from pathlib import Path

from litex_tapeout.flow.views import prepare_views
from litex_tapeout.ip.macro import load_macro_definition, resolve_view_path
from litex_tapeout.verify import check_macro
from litex_tapeout.verify.connectivity import connectivity_errors
from litex_tapeout.verify.crossview import physical_errors


ROOT = Path(__file__).resolve().parents[1]
CONTRACT = load_macro_definition(ROOT / "flow/analog/sg13cmos5l-bandgap.json")
SOURCE = CONTRACT.source_root


class MacroLegalityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.views = prepare_views(
            CONTRACT,
            SOURCE,
            ROOT / "build/analog/sg13cmos5l-bandgap-check",
        )
        cls.schematic = resolve_view_path(CONTRACT, "schematic_spice").read_text(
            encoding="utf-8"
        )
        cls.pex = resolve_view_path(CONTRACT, "pex_spice").read_text(
            encoding="utf-8"
        )
        cls.lef = cls.views["lef"].read_text(encoding="utf-8")
        cls.liberty = cls.views["liberty"].read_text(encoding="utf-8")

    def test_real_bandgap_is_blocked_only_by_the_pex_inventory(self):
        errors = self._check()
        self.assertTrue(
            any(error.startswith("PEX-001") and "pnpMPA" in error for error in errors)
        )
        self.assertFalse(any(error.startswith("PHY-001") for error in errors))
        self.assertFalse(any(error.startswith("IP-005") for error in errors))
        self.assertIn("pg_pin(vdd)", self.liberty)
        self.assertIn("is_analog : true", self.liberty)
        self.assertNotIn("area : 1;", self.liberty)

    def test_moving_a_pin_ten_microns_fails(self):
        name = CONTRACT.pins[0].lef_name()
        start = self.lef.find(f"PIN {name}")
        end = self.lef.find(f"END {name}", start)

        def shift(match):
            values = [float(match.group(index)) + 10 for index in range(1, 5)]
            return "RECT " + " ".join(f"{value:.3f}" for value in values) + " ;"

        shifted = re.sub(
            r"RECT\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s*;",
            shift,
            self.lef[start:end],
        )
        errors = physical_errors(
            self.lef[:start] + shifted + self.lef[end:],
            self.views["geometry"],
            pins=CONTRACT.pins,
            cell=CONTRACT.cell,
            gds_cell=CONTRACT.gds_cell,
        )
        self.assertTrue(any(error.startswith("PHY-005") for error in errors))

    def test_wrong_pdk_timing_and_source_hash_fail(self):
        wrong_pdk = dataclasses.replace(CONTRACT, pdk="ihp-sg13g2")
        errors = self._check(wrong_pdk, target_pdk=CONTRACT.pdk)
        self.assertTrue(any(error.startswith("IP-001") for error in errors))

        timed = dataclasses.replace(CONTRACT, timing_paths=True)
        errors = self._check(timed)
        self.assertTrue(any(error.startswith("TIM-001") for error in errors))

        evidence = tuple(
            dataclasses.replace(
                record,
                expected={**record.expected, "sha256": "0" * 64},
            )
            if record.artifact_view == "gds"
            else record
            for record in CONTRACT.evidence
        )
        altered = dataclasses.replace(CONTRACT, evidence=evidence)
        errors = self._check(altered)
        self.assertTrue(any(error.startswith("EVD-001") for error in errors))

    def test_pex_port_order_and_missing_device_fail(self):
        interfaces = dict(CONTRACT.view_interfaces)
        interfaces["pex_spice"] = {
            **interfaces["pex_spice"],
            "pins": ["vdd", "vss", "vref"],
        }
        swapped = dataclasses.replace(CONTRACT, view_interfaces=interfaces)
        errors = self._check(swapped)
        self.assertTrue(any(error.startswith("IP-005") for error in errors))

        incomplete_pex = "XQ1 a b c pnpMPA\nXQ2 a b c pnpMPA\n"
        errors = connectivity_errors(CONTRACT, self.schematic, incomplete_pex)
        self.assertTrue(
            any(error.startswith("PEX-001") and "pnpMPA" in error for error in errors)
        )

    def _check(self, macro=CONTRACT, target_pdk=None):
        return check_macro(
            macro,
            stage="integrate",
            source_root=SOURCE,
            target_pdk=target_pdk or macro.pdk,
            geometry=self.views["geometry"],
            lef=self.lef,
            schematic=self.schematic,
            pex=self.pex,
            liberty=self.liberty,
        )
