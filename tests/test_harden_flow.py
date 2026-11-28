import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class HardenFlowTest(unittest.TestCase):
    def test_non_core_profiles_fail_closed(self):
        for profile in ("macro", "analog", "chip", "tinytapeout"):
            with self.subTest(profile=profile):
                result = subprocess.run(
                    [sys.executable, "-m", "litex_tapeout.flow.harden", profile],
                    cwd=ROOT, text=True, capture_output=True, check=False,
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn("blocked", result.stdout)

    def test_core_plan_does_not_invoke_tools(self):
        result = subprocess.run(
            [sys.executable, "-m", "litex_tapeout.flow.harden", "core"],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status: implemented", result.stdout)


    def test_analog_plan_requires_both_testbenches(self):
        result = subprocess.run(
            [sys.executable, "-m", "litex_tapeout.flow.harden", "analog"],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("digital-testbench", result.stdout)
        self.assertIn("analog-testbench", result.stdout)
