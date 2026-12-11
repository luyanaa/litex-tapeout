import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class VexRiscvSoCTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temporary = tempfile.TemporaryDirectory()
        cls.build_dir = Path(cls._temporary.name) / "vexriscv"
        env = os.environ.copy()
        env["LITEX_TAPEOUT_VEXRISCV_DIR"] = str(cls.build_dir)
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

    def test_generated_soc_has_cpu_bridge_and_two_macros(self):
        verilog = (self.build_dir / "vexriscv.v").read_text(encoding="utf-8")
        self.assertIn("VexRiscv VexRiscv(", verilog)
        self.assertIn("RM_IHPSG13_1P_1024x32_c2_bm_bist u_rom(", verilog)
        self.assertIn("RM_IHPSG13_1P_1024x32_c2_bm_bist u_ram(", verilog)
        self.assertIn(".externalResetVector    (32'd0)", verilog)
        self.assertIn("serial_tx", verilog)
        self.assertNotIn("$readmemh", verilog)

    def test_generated_netlist_and_blackbox_are_present(self):
        cpu = (self.build_dir / "VexRiscv_Min.v").read_text(encoding="utf-8")
        self.assertIn(
            "wire                IBusSimplePlugin_rspJoin_fetchRsp_isRvc = 1'b0;",
            cpu,
        )
        blackbox = (self.build_dir / "sram_bb.v").read_text(encoding="utf-8")
        self.assertIn("(* blackbox *)", blackbox)
        self.assertIn("module RM_IHPSG13_1P_1024x32_c2_bm_bist", blackbox)
        self.assertIn("output wire [31:0] A_DOUT", blackbox)
        # The SoC gated its UART and DFT domains onto a real library cell, so
        # the build has to emit a stub for a flow without the cell library.
        cells = (self.build_dir / "cells_bb.v").read_text(encoding="utf-8")
        self.assertIn("(* blackbox *)", cells)
        self.assertIn("module sg13cmos5l_slgcp_1 (", cells)
        self.assertIn("output wire GCLK", cells)

    def test_the_transition_limit_reaches_the_generated_sdc(self):
        # LibreLane applies MAX_TRANSITION_CONSTRAINT only inside its fallback
        # SDC, and this design ships its own, so the limit has to be in the
        # generated file or the resizer silently works to the Liberty maximum
        # (2.5074 ns for sg13cmos5l) again.
        sdc = (self.build_dir / "vexriscv.sdc").read_text(encoding="utf-8")
        self.assertIn("set_max_transition 0.500 [current_design]", sdc)
        # The flow configuration feeds the chip-level STA script and synthesis;
        # it must not drift away from the value the SDC applies.
        import yaml
        profile = yaml.safe_load(
            (ROOT / "flow/ihp130/vexriscv/config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(float(profile["MAX_TRANSITION_CONSTRAINT"]), 0.5)

    def test_the_transition_limit_can_be_swept_from_the_environment(self):
        """One generator, one commit, different flag: the A-D sweep contract.

        The sweep only means something if the limit that the resizer sees and
        the limit in the SDC are the same number, so both come from
        ``LITEX_TAPEOUT_MAX_TRANSITION_NS``.  The range is the cell library's
        characterised index range, not a taste question.
        """
        import importlib.util
        from unittest import mock

        def load(env):
            with mock.patch.dict(os.environ, env, clear=False):
                spec = importlib.util.spec_from_file_location(
                    "gen_vexriscv_soc_sweep",
                    ROOT / "examples/gen_vexriscv_soc.py")
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
            return module.MAX_TRANSITION_NS

        for key in ("LITEX_TAPEOUT_MAX_TRANSITION_NS",):
            os.environ.pop(key, None)
        self.assertEqual(load({}), 0.5)
        self.assertEqual(load({"LITEX_TAPEOUT_MAX_TRANSITION_NS": "0.75"}), 0.75)
        self.assertEqual(load({"LITEX_TAPEOUT_MAX_TRANSITION_NS": "1.5"}), 1.5)
        for bad in ("0.001", "3.0", "abc"):
            with self.assertRaises(SystemExit):
                load({"LITEX_TAPEOUT_MAX_TRANSITION_NS": bad})

    def test_the_flow_configuration_follows_the_same_sweep_flag(self):
        """The resizer and the SDC must not disagree during a sweep.

        The SDC comes from the generator, the flow configuration (and through it
        the chip-level STA script) comes from ``_vexriscv_base``; one environment
        flag drives both, and unset means the checked-in 0.5 ns.
        """
        from unittest import mock

        from litex_tapeout.flow import harden

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LITEX_TAPEOUT_MAX_TRANSITION_NS", None)
            self.assertEqual(
                harden._vexriscv_base(ROOT / "build")["MAX_TRANSITION_CONSTRAINT"],
                0.5)
        with mock.patch.dict(
                os.environ, {"LITEX_TAPEOUT_MAX_TRANSITION_NS": "1.0"}):
            self.assertEqual(
                harden._vexriscv_base(ROOT / "build")["MAX_TRANSITION_CONSTRAINT"],
                1.0)

    def test_yosys_maps_the_soc_and_keeps_both_macros(self):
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
        self.assertRegex(output, r"RM_IHPSG13_1P_1024x32_c2_bm_bist\s+2")
        self.assertNotIn("Warning: Wire", output)


class VexRiscvFlowTest(unittest.TestCase):
    def test_plan_targets_cmos5l_without_claiming_software_boot(self):
        result = subprocess.run(
            [sys.executable, "-m", "litex_tapeout.flow.harden", "vexriscv"],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pdk: ihp-sg13cmos5l", result.stdout)
        self.assertIn("no SiGe HBT", result.stdout)
        self.assertIn("two 1024x32 SRAM macros", result.stdout)
        self.assertIn("no BIOS or Linux image", result.stdout)
        self.assertIn("config.dft.yaml", result.stdout)
        self.assertIn("JTAG TAP", result.stdout)
        self.assertIn("status: implemented", result.stdout)

    def test_chip_plan_includes_padring(self):
        result = subprocess.run(
            [sys.executable, "-m", "litex_tapeout.flow.harden", "vexriscv_chip"],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pad ring", result.stdout)
        self.assertIn("IO cells", result.stdout)
        self.assertIn("signal pads: 19", result.stdout)
        self.assertIn("pad_contract.yaml", result.stdout)
        self.assertIn("status: implemented", result.stdout)


if __name__ == "__main__":
    unittest.main()
