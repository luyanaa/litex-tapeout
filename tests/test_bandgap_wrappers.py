import unittest
from pathlib import Path

from litex_tapeout.flow.bandgap import write_wrappers


class BandgapWrapperTest(unittest.TestCase):
    def test_wrappers_share_the_three_pins(self):
        output = Path("build/analog/bandgap")
        write_wrappers(output)
        verilog = (output / "bandgap_blackbox.v").read_text(encoding="utf-8")
        spice = (output / "bandgap_analog_tb.spice").read_text(encoding="utf-8")
        for pin in ("vdd", "vss", "vref"):
            self.assertIn(pin, verilog)
            self.assertIn(pin, spice)
        self.assertIn("sg13cmos5l_bandgap_top", spice)
