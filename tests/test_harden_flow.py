import subprocess
import sys
import tempfile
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


    def test_the_chip_config_does_not_name_the_core_netlist(self):
        """The chip must not be able to place and route the RTL core by
        accident: the core comes from the scan-inserted DFT run, supplied as a
        separate configuration fragment."""

        import yaml

        config = yaml.safe_load(
            (ROOT / "flow/ihp130/vexriscv_chip/config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(config["VERILOG_FILES"], ["dir::chip_top.v"])
        self.assertNotIn("vexriscv.v", " ".join(config["VERILOG_FILES"]))

    def test_the_chip_run_refuses_without_a_scan_inserted_core(self):
        from litex_tapeout.flow import harden

        self.assertIsNone(harden._dft_core_netlist())

    def test_the_chip_fragments_override_the_core_netlist(self):
        from litex_tapeout.flow import harden

        with tempfile.TemporaryDirectory() as tmp:
            core = Path(tmp) / "vexriscv.nl.v"
            core.write_text("module vexriscv(); endmodule\n", encoding="utf-8")
            fragments = harden._write_chip_fragments(core)
            self.assertEqual(len(fragments), 2)
            self.assertEqual(fragments[1].name, "pad_ring.yaml")
            import yaml

            written = yaml.safe_load(fragments[0].read_text(encoding="utf-8"))
            self.assertIn(str(core), written["VERILOG_FILES"])
            self.assertTrue(any(path.endswith("chip_top.v")
                                for path in written["VERILOG_FILES"]))
