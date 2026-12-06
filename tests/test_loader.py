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


class LoaderTieOffTest(unittest.TestCase):
    """Optional bus and stream signals must have drivers.

    ``cti``/``bte`` are read by the Wishbone interconnect and ``first``/``last``
    by the reply FIFO, but nothing in this master produces them.  An undriven
    net is not a synthesis detail on an ASIC: LibreLane's
    ``Checker.YosysSynthChecks`` counts every ``used but has no driver`` line
    as an error and quits the flow.
    """

    def _convert(self):
        from migen import ClockDomain, Module

        from litex.gen.fhdl import verilog
        from litex.soc.interconnect import wishbone

        from litex_tapeout.ip.loader import WishboneStreamLoader

        class Probe(Module):
            def __init__(self):
                self.clock_domains.cd_sys = ClockDomain("sys")
                self.bus = wishbone.Interface(data_width=32, address_width=32,
                                              addressing="word")
                self.submodules.loader = WishboneStreamLoader(self.bus)

        probe = Probe()
        loader = probe.loader
        ios = {loader.source.valid, loader.source.ready, loader.source.data,
               loader.sink.valid, loader.sink.ready, loader.sink.data,
               loader.loader_active, loader.flush,
               probe.bus.cyc, probe.bus.stb, probe.bus.we, probe.bus.adr,
               probe.bus.dat_w, probe.bus.dat_r, probe.bus.sel,
               probe.bus.cti, probe.bus.bte}
        return str(verilog.convert(probe, ios=ios, name="loader_probe"))

    def test_the_wishbone_cycle_type_is_driven(self):
        source = self._convert()
        self.assertIn("assign bus_cti = 3'd0", source)
        self.assertIn("assign bus_bte = 2'd0", source)

    def test_the_reply_fifo_framing_and_replace_are_driven(self):
        source = self._convert()
        for name in ("reply_fifo_sink_first", "reply_fifo_sink_last",
                     "reply_fifo_replace"):
            self.assertRegex(
                source,
                rf"assign \w*{name} = 1'd0;",
                f"{name} has no driver",
            )


if __name__ == "__main__":
    unittest.main()
