import json
import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "flow/analog/sg13cmos5l-bandgap.json"


class BandgapContractTest(unittest.TestCase):
    def test_contract_requires_only_spice_and_gds(self):
        contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
        self.assertEqual(contract["pins"], ["vdd", "vss", "vref"])
        self.assertIn("schematic_spice", contract)
        self.assertIn("gds", contract)
        self.assertNotIn("required_missing", contract)

    def test_checker_generates_views_and_reports_pex_gap(self):
        result = subprocess.run(
            [sys.executable, "-m", "litex_tapeout.flow.analog", str(CONTRACT)],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("analog-testbench: blocked", result.stdout)
        contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
        output = ROOT / "build/analog/sg13cmos5l-bandgap"
        lef = (output / f"{contract['cell']}.lef").read_text(encoding="utf-8")
        self.assertIn("USE POWER", lef)
        self.assertIn("USE GROUND", lef)
        self.assertIn("USE ANALOG", lef)
        self.assertTrue((output / f"{contract['cell']}.lib").is_file())
