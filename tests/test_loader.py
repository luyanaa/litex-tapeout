import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SIM_LOADER = ROOT / "sim" / "loader"


def _load_harness_module():
    sys.path.insert(0, str(SIM_LOADER))
    try:
        import loader_harness as harness
    finally:
        sys.path.remove(str(SIM_LOADER))
    return harness


class LoaderHarnessTest(unittest.TestCase):
    """The loader harnesses must drive the IHP macro and expose the FSM state."""

    def test_stream_harness_drives_ihp_macro(self):
        harness = _load_harness_module()
        with tempfile.TemporaryDirectory() as tmp:
            text = harness.harness_verilog("stream", build_dir=tmp).read_text()
        self.assertIn("RM_IHPSG13_1P_1024x32_c2_bm_bist u_sram(", text)
        self.assertRegex(text, r"\.A_DLY\s*\(\s*1'd1\s*\)")
        for pin in ("A_BIST_CLK", "A_BIST_EN", "A_BIST_MEN", "A_BIST_WEN", "A_BIST_REN"):
            self.assertRegex(text, rf"\.{pin}\s*\(\s*1'd0\s*\)", pin)
        # the loader is a Wishbone master and its reply FIFO is instantiated
        self.assertIn("bus_bus_adr", text)  # loader drives a Wishbone master
        self.assertIn("reply_fifo_level", text)
        for port in ("in_valid", "in_data", "in_ready", "out_valid", "out_data",
                     "out_ready", "obs_state", "obs_cyc", "obs_ack"):
            self.assertIn(port, text)

    def test_spi_harness_has_pin_level_frontend(self):
        harness = _load_harness_module()
        with tempfile.TemporaryDirectory() as tmp:
            text = harness.harness_verilog("spi", build_dir=tmp).read_text()
        self.assertIn("RM_IHPSG13_1P_1024x32_c2_bm_bist u_sram(", text)
        for port in ("sck", "cs_n", "mosi", "miso", "miso_oe"):
            self.assertIn(port, text)
        # the chip-select window is wired to the loader frame abort
        self.assertIn("cs_fall", text)

    def test_runner_parses_results_through_testcases(self):
        """The runner must not trust JUnit summary attributes or empty runs."""
        source = (SIM_LOADER / "run_loader_tb.py").read_text(encoding="utf-8")
        self.assertIn('root.iter("testcase")', source)
        self.assertIn("no cocotb testcases executed", source)
        self.assertIn("every cocotb testcase was skipped", source)


class LoaderCocotbTest(unittest.TestCase):
    """Run the loader regression against the official IHP SRAM model."""

    def test_cocotb_stream_and_spi(self):
        if shutil.which("iverilog") is None:
            self.skipTest("iverilog not available")
        try:
            import cocotb  # noqa: F401
        except ImportError:
            self.skipTest("cocotb not installed (pip install cocotb)")
        result = subprocess.run(
            [sys.executable, "sim/loader/run_loader_tb.py"],
            cwd=ROOT, text=True, capture_output=True, check=False, timeout=3600,
            env=os.environ.copy(),
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output[-6000:])
        for mode in ("stream", "spi"):
            self.assertIn(f"sim {mode}: PASS", result.stdout)


if __name__ == "__main__":
    unittest.main()
