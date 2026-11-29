import subprocess
import sys
import unittest
from pathlib import Path



ROOT = Path(__file__).resolve().parents[1]


class HardenFlowTest(unittest.TestCase):
    def test_ip_kinds_are_not_integration_targets(self):
        for profile in ("macro", "analog"):
            with self.subTest(profile=profile):
                result = subprocess.run(
                    [sys.executable, "-m", "litex_tapeout.flow.harden", profile],
                    cwd=ROOT, text=True, capture_output=True, check=False,
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn("IP kind", result.stdout)

    def test_chip_composes_macros_and_stays_blocked(self):
        result = subprocess.run(
            [sys.executable, "-m", "litex_tapeout.flow.harden", "chip"],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("digital macro", result.stdout)
        self.assertIn("analog macro", result.stdout)
        self.assertIn("blocked", result.stdout)

    def test_default_core_plan_reports_mixed_flow_without_running_tools(self):
        result = subprocess.run(
            [sys.executable, "-m", "litex_tapeout.flow.harden", "core"],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pdk: ihp-sg13cmos5l", result.stdout)
        self.assertIn("flow: LitexAnalog", result.stdout)
        self.assertIn("bandgap_top u_bandgap fixed at (50, 60) R0", result.stdout)
        self.assertIn("config: flow/ihp130/config.yaml + build/ihp130/core_analog/analog-config.json", result.stdout)
        self.assertIn("device PEX: FAILED", result.stdout)
        self.assertIn("pnpMPA omission", result.stdout)
        self.assertIn("status: integration experiment; device PEX signoff failed", result.stdout)
        self.assertNotIn("--overwrite", result.stdout)

    def test_sg13g2_remains_a_digital_core(self):
        result = subprocess.run(
            [sys.executable, "-m", "litex_tapeout.flow.harden", "core", "--pdk", "ihp-sg13g2", "--scl", "ez130_8t_v1p1"],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pdk: ihp-sg13g2", result.stdout)
        self.assertIn("scl: ez130_8t_v1p1", result.stdout)
        self.assertIn("SiGe HBT enabled", result.stdout)
        self.assertIn("flow: Classic", result.stdout)
        self.assertIn("target: standard-cell CSR peripheral", result.stdout)
        self.assertNotIn("LitexAnalog", result.stdout)
        self.assertNotIn("analog-config.json", result.stdout)

