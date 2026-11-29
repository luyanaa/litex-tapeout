import unittest
from pathlib import Path

from litex_tapeout.flow.bandgap import CONTRACT, write_wrappers
from litex_tapeout.ip.views.spice import statements, subckt


class BandgapWrapperTest(unittest.TestCase):
    def test_pex_pin_order_is_not_the_canonical_order(self):
        output = Path("build/analog/bandgap")
        vref = next(pin for pin in CONTRACT.pins if pin.name == "vref")
        self.assertEqual((vref.electrical_type, vref.role), ("analog", "reference"))
        self.assertEqual(vref.policies, {"no_buffer", "no_tie"})
        self.assertEqual(
            CONTRACT.view_interfaces["pex_spice"]["pins"],
            ["vdd", "vref", "vss"],
        )
        write_wrappers(output)
        schematic = (output / "bandgap_schematic_tb.spice").read_text(encoding="utf-8")
        pex = (output / "bandgap_pex_tb.spice").read_text(encoding="utf-8")
        verilog = (output / "bandgap_blackbox.v").read_text(encoding="utf-8")
        self.assertNotIn("Xschematic", schematic)
        self.assertIn("Xpex vdd vref vss sg13cmos5l_bandgap_top", pex)
        self.assertNotIn("Xpex vdd vss vref", pex)
        self.assertIn("output vref", verilog)
        self.assertNotEqual(schematic, pex)

    def test_commented_subckt_is_not_a_port_list(self):
        text = "**.subckt bandgap_top vdd vss vref\n.SUBCKT other a b\n+ c\n.ENDS\n"
        self.assertIsNone(subckt(text, "bandgap_top"))
        parsed = subckt(text, "other")
        self.assertEqual(parsed["pins"], ["a", "b", "c"])
        self.assertTrue(all(not line.startswith("*") for line in statements(text)))
