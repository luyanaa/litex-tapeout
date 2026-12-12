"""The PDK provider layer.

The framework has to be buildable on a second PDK without a second generator,
and the failure this file pins is the quiet one: a cell name copied from
another library (or a capability that does not exist) must stop the build with
an explanation instead of mapping into something that merely compiles.

Two kinds of assertion here:

* the IHP provider describes what the library actually ships (clock gate with a
  test bypass pin, the scan flop pairs, the macro views), so the table cannot
  drift away from the checkout;
* a provider that lacks a capability refuses to pretend -- ``gf180mcuD`` is
  declared today precisely to keep that path exercised.
"""

import unittest
from pathlib import Path

from litex_tapeout import pdk


PDK_AVAILABLE = (pdk.pdk_root() / pdk.DEFAULT_PROCESS).is_dir()


class ProviderTableTest(unittest.TestCase):
    def test_every_declared_provider_is_consistent_with_the_legacy_table(self):
        for name, chosen in pdk.PROVIDERS.items():
            self.assertEqual(chosen.name, name)
            self.assertIn(chosen.default_scl, chosen.scls, name)
            if not chosen.installed:
                self.assertNotIn(name, pdk.PROCESSES,
                                 "an uninstalled port must not enter PROCESSES")
                continue
            legacy = pdk.PROCESSES[name]
            self.assertEqual(legacy["scls"], chosen.scls, name)
            self.assertEqual(legacy["scl"], chosen.default_scl, name)
            self.assertEqual(legacy["hbt"], chosen.hbt, name)
            self.assertEqual(legacy["clock_inverter"], chosen.stdcell.inverter)

    def test_the_legacy_lookup_functions_delegate(self):
        chosen = pdk.provider(pdk.DEFAULT_PROCESS)
        self.assertEqual(pdk.clock_inverter_cell(), chosen.stdcell.inverter)
        self.assertEqual(pdk.clock_inverter_cell("ihp-sg13g2"),
                         ("sg13g2_inv_1", "A", "Y"))
        self.assertEqual(pdk.pdk_root(), chosen.install.root())
        with self.assertRaises(ValueError) as unknown:
            pdk.provider("nonsense")
        self.assertIn("unknown PDK", str(unknown.exception))

    def test_an_unknown_scl_names_the_process_variants(self):
        chosen = pdk.provider("ihp-sg13g2")
        self.assertEqual(chosen.scl("ez130_8t_v1p1"), "ez130_8t_v1p1")
        with self.assertRaises(ValueError) as wrong:
            chosen.scl("sg13cmos5l_stdcell")
        self.assertIn("not a standard-cell variant", str(wrong.exception))


class CapabilityGateTest(unittest.TestCase):
    def test_a_pdk_without_a_clock_gate_says_what_to_do_instead(self):
        gf = pdk.provider("gf180mcuD")
        with self.assertRaises(ValueError) as gate:
            gf.clocking.require_clock_gate("clock gating")
        message = str(gate.exception)
        self.assertIn("no integrated clock gate", message)
        self.assertIn("implemented and verified", message)
        with self.assertRaises(ValueError) as bypass:
            gf.clocking.require_test_bypass()
        self.assertIn("test bypass", str(bypass.exception))
        # declaring a port is not the same as having it: the build must stop
        with self.assertRaises(SystemExit) as missing:
            pdk.require_installed("gf180mcuD")
        self.assertIn("declared but not installed", str(missing.exception))

    def test_a_gate_without_a_test_bypass_is_refused_for_scan(self):
        gate = pdk.ClockingProvider(clock_gate="some_gate",
                                    clock_gate_ports=("CLK", "E", "Q"))
        self.assertEqual(gate.require_clock_gate(), "some_gate")
        with self.assertRaises(ValueError) as bypass:
            gate.require_test_bypass()
        self.assertIn("has to be implemented and verified", str(bypass.exception))


@unittest.skipUnless(PDK_AVAILABLE, "the IHP PDK is not installed")
class IhpCapabilityTest(unittest.TestCase):
    def test_the_clock_gate_the_design_uses_carries_a_test_bypass(self):
        chosen = pdk.provider("ihp-sg13cmos5l")
        self.assertTrue(chosen.clocking.test_bypass)
        self.assertEqual(chosen.clocking.clock_gate, "sg13cmos5l_slgcp_1")
        self.assertIn("SCE", chosen.clocking.clock_gate_ports)
        self.assertEqual(chosen.clocking.require_clock_gate(), "sg13cmos5l_slgcp_1")

        liberty = (chosen.pdk_dir() / "libs.ref/sg13cmos5l_stdcell/lib"
                   / "sg13cmos5l_stdcell_typ_1p20V_25C.lib")
        text = liberty.read_text(encoding="utf-8")
        start = text.index("cell (sg13cmos5l_slgcp_1)")
        block = text[start:text.index("\n  cell (", start)]
        self.assertIn("clock_gate_enable_pin", block)
        self.assertIn("clock_gate_test_pin", block)

    def test_the_scan_flops_exist_in_the_library(self):
        chosen = pdk.provider("ihp-sg13cmos5l")
        self.assertTrue(chosen.dft.scan_flops)
        liberty = (chosen.pdk_dir() / "libs.ref/sg13cmos5l_stdcell/lib"
                   / "sg13cmos5l_stdcell_typ_1p20V_25C.lib")
        text = liberty.read_text(encoding="utf-8")
        for plain, scan in chosen.dft.scan_flops.items():
            self.assertIn(f"cell ({plain})", text, plain)
            self.assertIn(f"cell ({scan})", text, scan)

    def test_the_transition_range_matches_the_delay_tables(self):
        chosen = pdk.provider("ihp-sg13cmos5l")
        low, high = chosen.transition_range()
        self.assertLess(low, high)
        liberty = (chosen.pdk_dir() / "libs.ref/sg13cmos5l_stdcell/lib"
                   / "sg13cmos5l_stdcell_typ_1p20V_25C.lib")
        text = liberty.read_text(encoding="utf-8")
        start = text.index("cell (sg13cmos5l_buf_1)")
        block = text[start:text.index("\n  cell (", start)]
        index = block[block.index("index_1"):]
        table = index[index.index("(") + 1:index.index(")")].replace('"', "")
        numbers = [float(value) for value in table.split(",")]
        self.assertAlmostEqual(numbers[0], low, places=4)
        self.assertAlmostEqual(numbers[-1], high, places=4)

    def test_the_sram_macro_views_are_where_the_provider_says(self):
        chosen = pdk.provider("ihp-sg13cmos5l")
        macro = chosen.macro()
        self.assertEqual(macro.depth, 1024)
        self.assertEqual(macro.width, 32)
        self.assertTrue(macro.bist)
        reference = chosen.pdk_dir() / "libs.ref" / macro.library
        self.assertTrue((reference / "lef" / macro.lef).is_file())
        self.assertTrue((reference / "lib" / macro.liberty.format(
            corner="slow_1p08V_125C")).is_file())
        self.assertTrue((reference / "verilog" / macro.verilog).is_file())
        self.assertIs(chosen.macro(macro.name), macro)
        with self.assertRaises(ValueError) as missing:
            chosen.macro("RM_THAT_DOES_NOT_EXIST")
        self.assertIn("has no SRAM macro", str(missing.exception))

    def test_resolve_carries_the_provider(self):
        chosen = pdk.resolve()
        self.assertIs(chosen.provider, pdk.provider("ihp-sg13cmos5l"))
        self.assertEqual(chosen.process, chosen.provider.name)
        self.assertEqual(chosen.scl, chosen.provider.default_scl)
        self.assertEqual(chosen.pdk_dir, chosen.provider.pdk_dir())
        self.assertIn(chosen.provider.timing.default_corner,
                      ("nom_typ_1p20V_25C",))


if __name__ == "__main__":
    unittest.main()
