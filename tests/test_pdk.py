import unittest

from litex_tapeout.pdk import G2_ONLY_REVISION, pdk_root, resolve


class PdkVariantTest(unittest.TestCase):
    def test_default_is_cmos5l_without_hbt(self):
        chosen = resolve()
        self.assertEqual(chosen.process, "ihp-sg13cmos5l")
        self.assertEqual(chosen.scl, "sg13cmos5l_stdcell")
        self.assertFalse(chosen.hbt)
        self.assertIn("1p20V", chosen.configured_voltages)
        self.assertNotIn("1p50V", chosen.configured_voltages)
        self.assertTrue((chosen.pdk_dir / "libs.ref/sg13cmos5l_stdcell/lib/sg13cmos5l_stdcell_typ_1p20V_25C.lib").is_file())
        self.assertFalse((chosen.pdk_dir / "libs.tech/ngspice/models/cornerHBT.lib").is_file())
        selected = (chosen.pdk_dir / "libs.tech/librelane/sg13cmos5l_stdcell/config.tcl").read_text(encoding="utf-8")
        self.assertIn("set ::env(LIB)", selected)
        self.assertIn("sg13cmos5l_stdcell_typ_1p20V_25C.lib", selected)
        self.assertNotIn("1p50V", selected)
        self.assertTrue((chosen.pdk_dir / "libs.ref/sg13cmos5l_stdcell/lib/sg13cmos5l_stdcell_typ_1p50V_25C.lib").is_file())

    def test_sg13g2_keeps_the_hbt_and_its_other_scl(self):
        digital = resolve("ihp-sg13g2")
        self.assertTrue(digital.hbt)
        self.assertTrue((digital.pdk_dir / "libs.tech/ngspice/models/cornerHBT.lib").is_file())
        thick = resolve("ihp-sg13g2", scl="ez130_8t_v1p1")
        self.assertEqual(thick.scl, "ez130_8t_v1p1")
        self.assertEqual(resolve("ihp-sg13g2", devices=("npn13g2",)).process, "ihp-sg13g2")

    def test_cmos5l_refuses_hbt_devices_and_foreign_variants(self):
        with self.assertRaises(ValueError) as hbt:
            resolve(devices=("npn13g2",))
        self.assertIn("no SiGe HBT", str(hbt.exception))
        with self.assertRaises(ValueError) as scl:
            resolve(scl="ez130_8t_v1p1")
        self.assertIn("not a standard-cell variant", str(scl.exception))
        with self.assertRaises(ValueError) as voltage:
            resolve(voltage="1p50V")
        self.assertIn("not configured for 1p50V", str(voltage.exception))

    def test_g2_only_checkout_cannot_host_cmos5l(self):
        if not pdk_root(G2_ONLY_REVISION).is_dir():
            self.skipTest(f"the g2-only checkout {G2_ONLY_REVISION} is not installed")
        with self.assertRaises(ValueError) as missing:
            resolve(root=pdk_root(G2_ONLY_REVISION))
        self.assertIn("not installed", str(missing.exception))
        still_g2 = resolve("ihp-sg13g2", root=pdk_root(G2_ONLY_REVISION))
        self.assertTrue(still_g2.hbt)
