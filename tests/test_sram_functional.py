import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SIM_SRAM = ROOT / "sim" / "sram"


def _sim_names():
    """The sims ``run_sram_tb.py`` runs, without importing cocotb itself."""

    sys.path.insert(0, str(SIM_SRAM))
    try:
        import run_sram_tb
    finally:
        sys.path.remove(str(SIM_SRAM))
    return tuple(run_sram_tb.SIMS)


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

    def test_mbist_csr_harness_has_a_test_clock_and_a_csr_write_path(self):
        """Two clocks and a real CSR write path, both visible in the netlist.

        This harness is the one that starts March C- the way firmware does, so the
        two things that could silently make it not do that are checked here: the
        macro's BIST clock has to be the harness's second clock (not ``sys``), and
        the start register has to have a write branch (a register nobody writes
        would leave the run unstartable while all the ports look fine).
        """

        with tempfile.TemporaryDirectory() as tmp:
            text = self._harness_text("mbist_csr", False, tmp)
        self.assertIn("RM_IHPSG13_1P_1024x32_c2_bm_bist u_sram(", text)
        for port in ("bist_clk", "csr_start_wr", "csr_start_data", "obs_status",
                     "obs_errors", "obs_fail", "obs_fail_bits", "obs_cpu_hold",
                     "obs_bist_en"):
            self.assertIn(port, text)
        clock = re.search(r"\.A_BIST_CLK\s*\(\s*(\w+)\s*\)", text)
        self.assertIsNotNone(clock, "A_BIST_CLK is not connected")
        self.assertIn(f"assign {clock.group(1)} = bist_clk;", text,
                      "A_BIST_CLK does not come from the second clock")
        enable = re.search(r"\.A_BIST_EN\s*\(\s*(\w+)\s*\)", text)
        self.assertIsNotNone(enable)
        self.assertNotIn("1'd0", enable.group(1), "A_BIST_EN is tied off")
        # the signal the start edge is taken from is a register with a write path
        storage = re.search(r"assign mbist_start_req = \(\((\w+) &", text)
        self.assertIsNotNone(storage, "no start edge in the harness")
        self.assertRegex(text, rf"if \(\w+\)\s*begin\s+{storage.group(1)} <= ",
                         "the start register has no write path in the netlist")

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
        # every sim the runner knows about, not the three that happened to be
        # listed: a new one must not be able to pass by never being run
        for sim in _sim_names():
            self.assertIn(f"sim {sim}: PASS", result.stdout)


if __name__ == "__main__":
    unittest.main()
