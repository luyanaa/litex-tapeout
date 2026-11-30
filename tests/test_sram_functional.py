import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SIM_SRAM = ROOT / "sim" / "sram"


def _load_harness_module():
    sys.path.insert(0, str(SIM_SRAM))
    try:
        import harness
    finally:
        sys.path.remove(str(SIM_SRAM))
    return harness


class SRAMHarnessElaborationTest(unittest.TestCase):
    """The cocotb harness must tie A_DLY=1 and all BIST pins to 0."""

    def _harness_text(self, read_only, tmp):
        harness = _load_harness_module()
        return harness.harness_verilog(read_only=read_only, build_dir=tmp).read_text()

    def test_rw_harness_ties(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = self._harness_text(False, tmp)
        self.assertRegex(text, r"\.A_DLY\s*\(\s*1'd1\s*\)")
        for pin in ("A_BIST_CLK", "A_BIST_EN", "A_BIST_MEN", "A_BIST_WEN",
                    "A_BIST_REN", "A_BIST_ADDR", "A_BIST_DIN", "A_BIST_BM"):
            self.assertRegex(text, rf"\.{pin}\s*\(\s*1'd0\s*\)", pin)
        self.assertIn("RM_IHPSG13_1P_1024x32_c2_bm_bist u_sram(", text)

    def test_ro_harness_never_asserts_wen(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = self._harness_text(True, tmp)
        self.assertRegex(text, r"\.A_WEN\s*\(\s*1'd0\s*\)")
        self.assertRegex(text, r"\.A_DLY\s*\(\s*1'd1\s*\)")


class SRAMCocotbTest(unittest.TestCase):
    """Run the cocotb sim of WishboneSRAM against the IHP behavioral model."""

    def test_cocotb_against_ihp_model(self):
        if shutil.which("iverilog") is None:
            self.skipTest("iverilog not available")
        try:
            import cocotb  # noqa: F401
        except ImportError:
            self.skipTest("cocotb not installed (pip install cocotb)")
        result = subprocess.run(
            [sys.executable, "sim/sram/run_sram_tb.py", "--mode", "all"],
            cwd=ROOT, text=True, capture_output=True, check=False, timeout=1800,
            env=os.environ.copy(),
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output[-6000:])
        self.assertIn("PASS", output)


if __name__ == "__main__":
    unittest.main()
