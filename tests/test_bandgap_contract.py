import subprocess
import sys
import unittest
from pathlib import Path

from litex_tapeout.ip.macro import load_macro_definition


ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "flow/analog/sg13cmos5l-bandgap.json"


class BandgapContractTest(unittest.TestCase):
    def test_contract_records_canonical_views_and_measured_failures(self):
        macro = load_macro_definition(CONTRACT)
        self.assertEqual([pin.name for pin in macro.pins], ["vdd", "vss", "vref"])
        self.assertEqual(macro.pdk, "ihp-sg13cmos5l")
        self.assertEqual(
            macro.view_interfaces["pex_spice"]["pins"],
            ["vdd", "vref", "vss"],
        )
        self.assertEqual(macro.provenance["commit"], "562e26b60f7667e02a587cfa08cde7b8f18ff2e0")
        gds_evidence = [item for item in macro.evidence if item.artifact_view == "gds"]
        pex_evidence = [item for item in macro.evidence if item.id == "PEX-001"]
        self.assertEqual(
            gds_evidence[0].expected["sha256"],
            "7222dd7e542cda16e0c62de1feef16a551aba3da01fe1244f4fb5aad8b29fc99",
        )
        self.assertEqual(pex_evidence[0].status, "failed")
        self.assertEqual(pex_evidence[0].expected["device_counts"], {"pnpMPA": 3})
        self.assertEqual(pex_evidence[0].observed["device_counts"], {"pnpMPA": 0})

    def test_checker_separates_physical_integration_from_device_pex(self):
        result = subprocess.run(
            [sys.executable, "-m", "litex_tapeout.flow.analog", str(CONTRACT)],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("physical integration: ready", result.stdout)
        self.assertIn("device PEX: failed", result.stdout)
        self.assertIn("PEX-001", result.stdout)
        self.assertNotIn("physical integration: blocked", result.stdout)
        output = ROOT / "build/analog/sg13cmos5l-bandgap"
        lef = (output / "bandgap_top.lef").read_text(encoding="utf-8")
        self.assertIn("USE POWER", lef)
        self.assertIn("USE GROUND", lef)
        self.assertIn("USE ANALOG", lef)
        self.assertTrue((output / "bandgap_top.lib").is_file())
