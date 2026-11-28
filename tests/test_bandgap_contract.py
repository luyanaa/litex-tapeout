import json
import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "flow/analog/sg13cmos5l-bandgap.json"


class BandgapContractTest(unittest.TestCase):
    def test_contract_records_the_known_gaps(self):
        contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
        self.assertEqual(contract["pins"], ["vdd", "vss", "vref"])
        self.assertEqual(contract["required_missing"], ["lef", "liberty"])
        self.assertIn("pnpMPA", contract["pex_gap"])

    def test_checker_blocks_incomplete_analog_macro(self):
        result = subprocess.run(
            [sys.executable, "-m", "litex_tapeout.flow.analog", str(CONTRACT)],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("digital-testbench: blocked", result.stdout)
        self.assertIn("analog-testbench: blocked", result.stdout)
