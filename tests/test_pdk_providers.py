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

import tempfile
import unittest
from pathlib import Path

from litex_tapeout import pdk


PDK_AVAILABLE = (pdk.pdk_root() / pdk.DEFAULT_PROCESS).is_dir()
SKY130_AVAILABLE = pdk.provider("sky130A").pdk_dir().is_dir()

# Exact CELL_LIBS syntax from sky130A/libs.tech/librelane/config.tcl, copied
# into fixtures so tests never modify the installed PDK.
SKY130_CELL_LIBS_CONFIG = r'''# Liberty
set ::env(CELL_LIBS) [dict create]
dict set ::env(CELL_LIBS) "*_tt_025C_1v80" "\
    $::env(PDK_ROOT)/$::env(PDK)/libs.ref/$::env(STD_CELL_LIBRARY)/lib/$::env(STD_CELL_LIBRARY)__tt_025C_1v80.lib\
"
dict set ::env(CELL_LIBS) "*_ff_n40C_1v95" "\
    $::env(PDK_ROOT)/$::env(PDK)/libs.ref/$::env(STD_CELL_LIBRARY)/lib/$::env(STD_CELL_LIBRARY)__ff_n40C_1v95.lib\
"
dict set ::env(CELL_LIBS) "*_ss_100C_1v60" "\
    $::env(PDK_ROOT)/$::env(PDK)/libs.ref/$::env(STD_CELL_LIBRARY)/lib/$::env(STD_CELL_LIBRARY)__ss_100C_1v60.lib\
"
'''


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
        self.assertEqual(pdk.clock_inverter_cell("sky130A"),
                         ("sky130_fd_sc_hd__inv_1", "A", "Y"))
        self.assertEqual(pdk.pdk_root(), chosen.install.root())
        with self.assertRaises(ValueError) as unknown:
            pdk.provider("nonsense")
        self.assertIn("unknown PDK", str(unknown.exception))

    def test_the_ihp_tie_fields_keep_their_values(self):
        ihp = pdk.provider("ihp-sg13cmos5l").stdcell
        self.assertEqual(ihp.tie_high, "sg13cmos5l_tiehi")
        self.assertEqual(ihp.tie_low, "sg13cmos5l_tielo")
        self.assertEqual(ihp.tie_high_pin, "")
        self.assertEqual(ihp.tie_low_pin, "")
        self.assertEqual(ihp.antenna_diode, "sg13cmos5l_antennanp")
        self.assertEqual(ihp.antenna_diode_pin, "")
        self.assertEqual(ihp.transition_range, (0.0186, 2.5074))
        self.assertEqual(ihp.max_fanout, 8)
        macro = pdk.provider("ihp-sg13cmos5l").macro()
        self.assertEqual(macro.power_pins, ("VDD!",))
        self.assertEqual(macro.ground_pins, ("VSS!",))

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


class Sky130ProviderRegistrationTest(unittest.TestCase):
    def test_provider_registration_facts(self):
        chosen = pdk.provider("sky130A")
        self.assertTrue(chosen.installed)
        self.assertFalse(chosen.hbt)
        self.assertIsNone(chosen.analog)
        self.assertEqual(chosen.scls, ("sky130_fd_sc_hd",))
        self.assertEqual(chosen.default_scl, "sky130_fd_sc_hd")
        self.assertEqual(chosen.install.family, "ciel")
        self.assertEqual(chosen.install.library, "sky130")
        self.assertEqual(chosen.install.revision, pdk.SKY130_REVISION)
        self.assertEqual(chosen.pdk_dir().name, "sky130A")
        self.assertIn("sky130A", pdk.PROCESSES)

        sc = chosen.stdcell
        self.assertEqual(sc.library, "sky130_fd_sc_hd")
        self.assertEqual(sc.inverter, ("sky130_fd_sc_hd__inv_1", "A", "Y"))
        self.assertEqual(sc.buffer, "sky130_fd_sc_hd__buf_2")
        self.assertEqual(sc.buffer_pin, ("A", "X"))
        self.assertEqual(sc.tie_high, "sky130_fd_sc_hd__conb_1")
        self.assertEqual(sc.tie_low, "sky130_fd_sc_hd__conb_1")
        self.assertEqual(sc.tie_high_pin, "HI")
        self.assertEqual(sc.tie_low_pin, "LO")
        self.assertEqual(sc.antenna_diode, "sky130_fd_sc_hd__diode_2")
        self.assertEqual(sc.antenna_diode_pin, "DIODE")
        self.assertEqual(sc.fill, ("sky130_fd_sc_hd__fill_1",
                                   "sky130_fd_sc_hd__fill_2",
                                   "sky130_fd_sc_hd__fill_4",
                                   "sky130_fd_sc_hd__fill_8"))
        self.assertEqual(sc.decap, ("sky130_fd_sc_hd__decap_3",
                                    "sky130_fd_sc_hd__decap_4",
                                    "sky130_fd_sc_hd__decap_6",
                                    "sky130_fd_sc_hd__decap_8"))
        self.assertEqual(sc.transition_range, (0.01, 1.5))
        self.assertEqual(sc.max_fanout, 10)
        self.assertEqual(chosen.transition_range(), (0.01, 1.5))

        gate = chosen.clocking
        self.assertTrue(gate.test_bypass)
        self.assertEqual(gate.clock_gate, "sky130_fd_sc_hd__sdlclkp_2")
        self.assertEqual(gate.clock_gate_ports, ("CLK", "GATE", "SCE", "GCLK"))
        self.assertEqual(gate.require_clock_gate(), "sky130_fd_sc_hd__sdlclkp_2")
        self.assertEqual(gate.require_test_bypass(),
                         "sky130_fd_sc_hd__sdlclkp_2")

        self.assertEqual(chosen.dft.scan_flops, {
            "sky130_fd_sc_hd__dfrtp_1": "sky130_fd_sc_hd__sdfrtp_1",
            "sky130_fd_sc_hd__dfrtp_2": "sky130_fd_sc_hd__sdfrtp_2",
            "sky130_fd_sc_hd__dfrtp_4": "sky130_fd_sc_hd__sdfrtp_4",
        })

        self.assertEqual(chosen.physical.routing_layers,
                         ("met1", "met2", "met3", "met4", "met5"))
        self.assertEqual(chosen.physical.clock_layers,
                         ("met3", "met4", "met5"))
        self.assertEqual(chosen.physical.die_default, (1000, 1000))
        self.assertEqual(chosen.timing.corners,
                         ("tt_025C_1v80", "ss_100C_1v60", "ff_n40C_1v95"))
        self.assertEqual(chosen.timing.voltages, ("1v80",))
        self.assertEqual(chosen.timing.default_corner, "tt_025C_1v80")

    def test_the_sram_macros_are_declared_with_sky130_power_pins(self):
        chosen = pdk.provider("sky130A")
        self.assertEqual([macro.name for macro in chosen.sram], [
            "sky130_sram_1kbyte_1rw1r_32x256_8",
            "sky130_sram_2kbyte_1rw1r_32x512_8",
        ])
        for name, depth in (("sky130_sram_1kbyte_1rw1r_32x256_8", 256),
                            ("sky130_sram_2kbyte_1rw1r_32x512_8", 512)):
            macro = chosen.macro(name)
            self.assertEqual((macro.depth, macro.width), (depth, 32))
            self.assertEqual(macro.ports, "1rw1r")
            self.assertTrue(macro.mask)
            self.assertFalse(macro.bist)
            self.assertEqual(macro.latency, 1)
            self.assertEqual(macro.library, "sky130_sram_macros")
            self.assertEqual(macro.power_pins, ("vccd1",))
            self.assertEqual(macro.ground_pins, ("vssd1",))
            # Single TT corner view only: the name must not imply templating.
            self.assertNotIn("{corner}", macro.liberty)
        self.assertIs(chosen.macro("sky130_sram_2kbyte_1rw1r_32x512_8"),
                      chosen.sram[1])

    def test_ensure_timing_libs_converts_the_sky130_cell_libs_dict(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.tcl"
            config.write_text(SKY130_CELL_LIBS_CONFIG, encoding="utf-8")
            pdk._ensure_timing_libs(config)
            text = config.read_text(encoding="utf-8")
            self.assertIn("set ::env(LIB)", text)
            for corner in ("*_tt_025C_1v80", "*_ff_n40C_1v95",
                           "*_ss_100C_1v60"):
                self.assertIn(f'"{corner}"', text)
            self.assertIn("__tt_025C_1v80.lib", text)
            # Idempotent: a second call leaves the file untouched.
            pdk._ensure_timing_libs(config)
            self.assertEqual(config.read_text(encoding="utf-8"), text)

    def test_the_sky130_fixup_writes_the_process_level_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            librelane = Path(tmp) / "libs.tech/librelane"
            scl = librelane / "sky130_fd_sc_hd"
            scl.mkdir(parents=True)
            scl_config = scl / "config.tcl"
            scl_config.write_text('set ::env(PLACE_SITE) "unithd"\n',
                                  encoding="utf-8")
            process_config = librelane / "config.tcl"
            process_config.write_text(SKY130_CELL_LIBS_CONFIG,
                                      encoding="utf-8")
            chosen = pdk.provider("sky130A")
            chosen.install.apply_fixups(scl_config)
            process_text = process_config.read_text(encoding="utf-8")
            self.assertIn("set ::env(LIB)", process_text)
            self.assertIn("*_tt_025C_1v80", process_text)
            # The SCL config itself had no CELL_LIBS and is left alone.
            self.assertEqual(scl_config.read_text(encoding="utf-8"),
                             'set ::env(PLACE_SITE) "unithd"\n')


@unittest.skipUnless(SKY130_AVAILABLE, "the sky130A PDK is not installed")
class Sky130CapabilityTest(unittest.TestCase):
    def test_the_clock_gate_and_scan_flops_exist_in_the_library(self):
        chosen = pdk.provider("sky130A")
        reference = chosen.pdk_dir() / "libs.ref/sky130_fd_sc_hd"
        lef = (reference / "lef/sky130_fd_sc_hd.lef").read_text(
            encoding="utf-8")
        gate = chosen.clocking.clock_gate
        start = lef.index(f"MACRO {gate}")
        block = lef[start:lef.index(f"\nEND {gate}", start)]
        for pin in chosen.clocking.clock_gate_ports:
            self.assertIn(f"PIN {pin}", block)
        for plain, scan in chosen.dft.scan_flops.items():
            self.assertIn(f"MACRO {plain}\n", lef)
            self.assertIn(f"MACRO {scan}\n", lef)
        liberty = (reference / "lib/sky130_fd_sc_hd__tt_025C_1v80.lib").read_text(
            encoding="utf-8")
        self.assertIn(f'cell ("{gate}")', liberty)
        for scan in chosen.dft.scan_flops.values():
            self.assertIn(f'cell ("{scan}")', liberty)

    def test_the_transition_range_matches_the_delay_tables(self):
        chosen = pdk.provider("sky130A")
        low, high = chosen.transition_range()
        self.assertLess(low, high)
        liberty = (chosen.pdk_dir() / "libs.ref/sky130_fd_sc_hd/lib"
                   / "sky130_fd_sc_hd__tt_025C_1v80.lib").read_text(
                       encoding="utf-8")
        start = liberty.index('cell ("sky130_fd_sc_hd__buf_2")')
        block = liberty[start:liberty.index("\n    cell (", start)]
        rise = block[block.index('cell_rise ("del_1_7_7")'):]
        index = rise[rise.index("index_1"):]
        table = index[index.index("(") + 1:index.index(")")].replace('"', "")
        numbers = [float(value) for value in table.split(",")]
        self.assertAlmostEqual(numbers[0], low, places=4)
        self.assertAlmostEqual(numbers[-1], high, places=4)

    def test_the_sram_macro_views_and_pins_are_where_the_provider_says(self):
        chosen = pdk.provider("sky130A")
        for macro in chosen.sram:
            reference = chosen.pdk_dir() / "libs.ref" / macro.library
            self.assertTrue((reference / "lef" / macro.lef).is_file())
            self.assertTrue((reference / "lib" / macro.liberty).is_file())
            self.assertTrue((reference / "verilog" / macro.verilog).is_file())
            lef = (reference / "lef" / macro.lef).read_text(encoding="utf-8")
            for pin in macro.power_pins + macro.ground_pins:
                self.assertIn(f"PIN {pin}", lef)

    def test_resolve_carries_the_sky130_provider_without_hbt(self):
        chosen = pdk.provider("sky130A")
        process_config = (chosen.pdk_dir()
                          / "libs.tech/librelane/config.tcl")
        original = process_config.read_bytes()
        try:
            resolved = pdk.resolve("sky130A")
            self.assertIs(resolved.provider, chosen)
            self.assertEqual(resolved.process, "sky130A")
            self.assertEqual(resolved.scl, "sky130_fd_sc_hd")
            self.assertEqual(resolved.root, chosen.install.root())
            self.assertEqual(resolved.pdk_dir, chosen.pdk_dir())
            self.assertFalse(resolved.hbt)
            self.assertIn("1v80", resolved.configured_voltages)
            self.assertNotIn("1p20V", resolved.configured_voltages)
            self.assertFalse(
                (resolved.pdk_dir
                 / "libs.tech/ngspice/models/cornerHBT.lib").is_file())
            with self.assertRaises(ValueError) as hbt:
                pdk.resolve("sky130A", devices=("npn13g2",))
            self.assertIn("no SiGe HBT", str(hbt.exception))
        finally:
            # resolve() applies the LIB fixup to the installed config; restore
            # it so the test never leaves the real PDK modified.
            process_config.write_bytes(original)


if __name__ == "__main__":
    unittest.main()
