"""The sky130A variant of the generated VexRiscv SoC.

The IHP sibling (tests/test_vexriscv_soc.py) pins the DFT-capable design;
this file pins what the non-DFT sky130 port must look like: banked OpenRAM
macros instead of the IHP single-port macro, sky130 clock-gate cells in the
netlist and stubs, the per-process transition policy, and loud refusals for
the IHP-only test-access features.
"""

import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


def load_generator(env):
    with mock.patch.dict(os.environ, env, clear=False):
        spec = importlib.util.spec_from_file_location(
            "gen_vexriscv_soc_sky130_test",
            ROOT / "examples/gen_vexriscv_soc.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class Sky130VexRiscvSoCTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temporary = tempfile.TemporaryDirectory()
        cls.build_dir = Path(cls._temporary.name) / "vexriscv"
        env = os.environ.copy()
        env["LITEX_TAPEOUT_PDK"] = "sky130A"
        env["LITEX_TAPEOUT_VEXRISCV_DIR"] = str(cls.build_dir)
        for key in ("LITEX_TAPEOUT_WITH_MBIST", "LITEX_TAPEOUT_WITH_DFT",
                    "LITEX_TAPEOUT_WITH_ASIC_JTAG"):
            env.pop(key, None)
        result = subprocess.run(
            [sys.executable, "examples/gen_vexriscv_soc.py"],
            cwd=ROOT, text=True, capture_output=True, check=False, env=env,
        )
        if result.returncode != 0:
            cls._temporary.cleanup()
            raise AssertionError(result.stdout + result.stderr)

    @classmethod
    def tearDownClass(cls):
        cls._temporary.cleanup()

    def test_the_soc_banks_two_openram_macros_per_window(self):
        verilog = (self.build_dir / "vexriscv.v").read_text(encoding="utf-8")
        self.assertIn("VexRiscv VexRiscv(", verilog)
        for instance in ("u_rom_bank0", "u_rom_bank1", "u_ram_bank0", "u_ram_bank1"):
            self.assertIn(
                f"sky130_sram_2kbyte_1rw1r_32x512_8 {instance}(", verilog)
        # The IHP macro and its BIST port must not leak into the sky130 build.
        self.assertNotIn("RM_IHPSG13", verilog)
        self.assertNotIn("A_BIST", verilog)
        self.assertIn("serial_tx", verilog)
        self.assertNotIn("$readmemh", verilog)

    def test_the_unused_read_port_is_tied_off(self):
        verilog = (self.build_dir / "vexriscv.v").read_text(encoding="utf-8")
        # Port 1 is read-only on the macro and unused by the adapter: it must
        # be deselected, not floating.
        self.assertIn(".csb1   (1'd1)", verilog)
        self.assertIn(".clk1   (1'd0)", verilog)

    def test_sky130_cells_and_blackboxes_are_present(self):
        verilog = (self.build_dir / "vexriscv.v").read_text(encoding="utf-8")
        self.assertIn("sky130_fd_sc_hd__sdlclkp_", verilog)
        blackbox = (self.build_dir / "sram_bb.v").read_text(encoding="utf-8")
        self.assertIn("module sky130_sram_2kbyte_1rw1r_32x512_8", blackbox)
        self.assertNotIn("vccd1", blackbox)
        cells = (self.build_dir / "cells_bb.v").read_text(encoding="utf-8")
        self.assertIn("module sky130_fd_sc_hd__sdlclkp_2 (", cells)
        self.assertNotIn("sg13cmos5l", cells)

    def test_the_transition_limit_follows_the_sky130_policy(self):
        sdc = (self.build_dir / "vexriscv.sdc").read_text(encoding="utf-8")
        self.assertIn("set_max_transition 0.750 [current_design]", sdc)
        import yaml
        profile = yaml.safe_load(
            (ROOT / "flow/sky130/vexriscv/config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(float(profile["MAX_TRANSITION_CONSTRAINT"]), 0.75)

    def test_yosys_maps_the_soc_and_keeps_all_four_banks(self):
        result = subprocess.run(
            [
                "yosys", "-p",
                "read_verilog -sv sram_bb.v; "
                "read_verilog -sv cells_bb.v; "
                "read_verilog VexRiscv_Min.v; "
                "read_verilog -sv vexriscv.v; "
                "synth -top vexriscv; stat",
            ],
            cwd=self.build_dir, text=True, capture_output=True, check=False,
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output[-4000:])
        # yosys <= 0.5x prints "name count", yosys >= 0.6x prints "count name"
        # in the stat cell table; accept either ordering so the test does not
        # depend on which yosys the environment resolves.
        self.assertTrue(
            re.search(r"sky130_sram_2kbyte_1rw1r_32x512_8\s+4(?:\s|$)", output, re.M)
            or re.search(r"(?:^|\s)4\s+sky130_sram_2kbyte_1rw1r_32x512_8(?:\s|$)", output, re.M),
            "stat output must show exactly four 2 KiB SRAM macro instances")


class Sky130VexRiscvPolicyTest(unittest.TestCase):
    def test_the_transition_range_is_the_sky130_characterised_range(self):
        for key in ("LITEX_TAPEOUT_MAX_TRANSITION_NS", "LITEX_TAPEOUT_PDK"):
            os.environ.pop(key, None)
        env = {"LITEX_TAPEOUT_PDK": "sky130A"}
        self.assertEqual(load_generator(env).MAX_TRANSITION_NS, 0.75)
        self.assertEqual(load_generator(
            {**env, "LITEX_TAPEOUT_MAX_TRANSITION_NS": "1.5"}).MAX_TRANSITION_NS, 1.5)
        # 1.5 ns is valid on IHP but outside the sky130 table range.
        for bad in ("1.6", "0.001"):
            with self.assertRaises(SystemExit):
                load_generator({**env, "LITEX_TAPEOUT_MAX_TRANSITION_NS": bad})

    def test_dft_mbist_and_jtag_flags_are_refused_loudly(self):
        for flag in ("LITEX_TAPEOUT_WITH_DFT", "LITEX_TAPEOUT_WITH_MBIST",
                     "LITEX_TAPEOUT_WITH_ASIC_JTAG"):
            env = os.environ.copy()
            env["LITEX_TAPEOUT_PDK"] = "sky130A"
            env[flag] = "1"
            with tempfile.TemporaryDirectory() as temporary:
                env["LITEX_TAPEOUT_VEXRISCV_DIR"] = str(Path(temporary) / "v")
                result = subprocess.run(
                    [sys.executable, "examples/gen_vexriscv_soc.py"],
                    cwd=ROOT, text=True, capture_output=True, check=False, env=env,
                )
            self.assertNotEqual(result.returncode, 0, flag)
            self.assertIn("IHP-only", result.stderr, flag)

    def test_default_process_is_unchanged(self):
        for key in ("LITEX_TAPEOUT_PDK", "LITEX_TAPEOUT_MAX_TRANSITION_NS"):
            os.environ.pop(key, None)
        module = load_generator({})
        self.assertEqual(module.MAX_TRANSITION_NS, 0.5)


if __name__ == "__main__":
    unittest.main()
