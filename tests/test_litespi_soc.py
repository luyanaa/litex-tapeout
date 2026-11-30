import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class LiteSPISoCTest(unittest.TestCase):
    """The XIP SoC must map SPI flash at the reset vector and keep the SRAM macro."""

    @classmethod
    def setUpClass(cls):
        cls._temporary = tempfile.TemporaryDirectory()
        cls.build_dir = Path(cls._temporary.name) / "litespi"
        env = os.environ.copy()
        env["LITEX_TAPEOUT_LITESPI_DIR"] = str(cls.build_dir)
        result = subprocess.run(
            [sys.executable, "examples/gen_litespi_soc.py"],
            cwd=ROOT, text=True, capture_output=True, check=False, env=env,
        )
        if result.returncode != 0:
            cls._temporary.cleanup()
            raise AssertionError(result.stdout + result.stderr)

    @classmethod
    def tearDownClass(cls):
        cls._temporary.cleanup()

    def _verilog(self):
        return (self.build_dir / "litespi.v").read_text(encoding="utf-8")

    def test_flash_is_memory_mapped_at_reset_vector(self):
        verilog = self._verilog()
        self.assertIn("LiteSPIMMAP", verilog)
        self.assertIn("LiteSPISDRPHYCore", verilog)
        # reset vector 0 -> flash, and no integrated ROM is instantiated
        self.assertIn(".externalResetVector    (32'd0)", verilog)
        for port in ("spiflash_clk", "spiflash_cs_n", "spiflash_mosi", "spiflash_miso"):
            self.assertIn(port, verilog)
        self.assertNotIn("u_rom(", verilog)

    def test_loader_is_a_wishbone_master_with_uart_frontend(self):
        verilog = self._verilog()
        self.assertIn("wishbonestreamloader_adr", verilog)
        self.assertIn("reply_fifo_level", verilog)
        # dedicated loader UART PHY (LiteX RS232PHY) drives the byte stream
        for port in ("serial_loader_rx", "serial_loader_tx"):
            self.assertIn(port, verilog)
        # the console UART stays independent of the loader
        self.assertIn("serial_tx", verilog)

    def test_sram_is_the_ihp_macro_and_no_readmemh_survives(self):
        verilog = self._verilog()
        self.assertIn("RM_IHPSG13_1P_1024x32_c2_bm_bist u_ram(", verilog)
        self.assertNotIn("$readmemh", verilog)

    def test_yosys_maps_the_soc_and_keeps_the_macro(self):
        result = subprocess.run(
            [
                "yosys", "-p",
                "read_verilog -sv sram_bb.v; "
                "read_verilog VexRiscv_Min.v; "
                "read_verilog -sv litespi.v; "
                "synth -top litespi; stat",
            ],
            cwd=self.build_dir, text=True, capture_output=True, check=False,
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output[-4000:])
        self.assertRegex(output, r"RM_IHPSG13_1P_1024x32_c2_bm_bist\s+1")


if __name__ == "__main__":
    unittest.main()
