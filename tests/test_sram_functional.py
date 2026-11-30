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
    """The cocotb harnesses must tie A_DLY=1, all BIST pins to 0, and gate
    the read-only ROM so it never asserts A_WEN."""

    def _harness_text(self, kind, read_only, tmp):
        harness = _load_harness_module()
        return harness.harness_verilog(
            kind, read_only=read_only, build_dir=tmp).read_text()

    def test_single_harness_ties(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = self._harness_text("single", False, tmp)
        self.assertRegex(text, r"\.A_DLY\s*\(\s*1'd1\s*\)")
        for pin in ("A_BIST_CLK", "A_BIST_EN", "A_BIST_MEN", "A_BIST_WEN", "A_BIST_REN"):
            self.assertRegex(text, rf"\.{pin}\s*\(\s*1'd0\s*\)", pin)
        self.assertRegex(text, r"\.A_BIST_ADDR\s*\(\s*10'd0\s*\)")
        self.assertRegex(text, r"\.A_BIST_DIN\s*\(\s*32'd0\s*\)")
        self.assertRegex(text, r"\.A_BIST_BM\s*\(\s*32'd0\s*\)")
        self.assertIn("RM_IHPSG13_1P_1024x32_c2_bm_bist u_sram(", text)
        # the RTL master fixture and the observation ports are present
        self.assertIn("sram_pending", text)
        for port in ("cmd_valid", "cmd_ready", "cmd_abort", "done", "resp_dat",
                     "obs_ack", "obs_cyc", "obs_dat_r"):
            self.assertIn(port, text)

    def test_read_only_harness_never_asserts_wen(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = self._harness_text("single", True, tmp)
        self.assertRegex(text, r"\.A_WEN\s*\(\s*1'd0\s*\)")
        self.assertRegex(text, r"\.A_DLY\s*\(\s*1'd1\s*\)")

    def test_soc_harness_binds_decoder_slaves(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = self._harness_text("soc", False, tmp)
        self.assertIn("RM_IHPSG13_1P_1024x32_c2_bm_bist u_rom(", text)
        self.assertIn("RM_IHPSG13_1P_1024x32_c2_bm_bist u_ram(", text)
        # the LiteX wishbone.Decoder selection network is instantiated
        self.assertIn("slave_sel", text)
        self.assertIn("u_rom", text)


class SRAMCocotbTest(unittest.TestCase):
    """Run the cocotb sims of WishboneSRAM against the IHP behavioral model."""

    def test_cocotb_against_ihp_model(self):
        if shutil.which("iverilog") is None:
            self.skipTest("iverilog not available")
        try:
            import cocotb  # noqa: F401
        except ImportError:
            self.skipTest("cocotb not installed (pip install cocotb)")
        result = subprocess.run(
            [sys.executable, "sim/sram/run_sram_tb.py"],
            cwd=ROOT, text=True, capture_output=True, check=False, timeout=1800,
            env=os.environ.copy(),
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output[-6000:])
        for sim in ("rw", "ro", "soc"):
            self.assertIn(f"sim {sim}: PASS", result.stdout)


if __name__ == "__main__":
    unittest.main()
