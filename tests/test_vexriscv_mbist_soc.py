"""The VexRiscv SoC with MBIST wired in: control, CPU hold, and no tied-off ports.

The point of these tests is DFT-009: MBIST must not depend on the CPU having
booted, and it must not fight the CPU for the array either.  So the SoC is
generated with MBIST enabled and the *generated artefact* is inspected -- the
BIST ports must be driven by real wires, the CSRs must exist, the core must be
held while a run is in progress, and synthesis must not report undriven or
multiply driven nets.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

MACROS = ("u_rom", "u_ram")


class VexRiscvMbistSoCTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temporary = tempfile.TemporaryDirectory()
        cls.build_dir = Path(cls._temporary.name) / "vexriscv_mbist"
        env = os.environ.copy()
        env["LITEX_TAPEOUT_VEXRISCV_DIR"] = str(cls.build_dir)
        env["LITEX_TAPEOUT_WITH_MBIST"] = "1"
        result = subprocess.run(
            [sys.executable, "examples/gen_vexriscv_soc.py"],
            cwd=ROOT, text=True, capture_output=True, check=False, env=env,
        )
        if result.returncode != 0:
            cls._temporary.cleanup()
            raise AssertionError(result.stdout + result.stderr)
        cls.verilog = (cls.build_dir / "vexriscv.v").read_text(encoding="utf-8")
        cls.summary = json.loads(
            (cls.build_dir / "mbist.json").read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        cls._temporary.cleanup()

    def _macro_ports(self, instance):
        """The port map of one SRAM instance, as {port: expression}."""

        lines = self.verilog.splitlines()
        header = next((index for index, line in enumerate(lines)
                       if f"RM_IHPSG13_1P_1024x32_c2_bm_bist {instance}(" in line),
                      None)
        if header is None:
            self.fail(f"{instance} not found in the netlist")
        ports = {}
        for line in lines[header + 1:]:
            if line.startswith(");"):
                break
            match = re.match(r"\s*\.(\w+)\s+\((.*?)\),?$", line)
            if match:
                expression = match.group(2).rstrip(",").strip()
                ports[match.group(1)] = expression
        return ports

    def test_both_macros_have_a_live_bist_port(self):
        for instance in MACROS:
            ports = self._macro_ports(instance)
            controller = "mbist_" + instance.removeprefix("u_")
            for port in ("A_BIST_CLK", "A_BIST_EN", "A_BIST_MEN", "A_BIST_WEN",
                         "A_BIST_REN", "A_BIST_ADDR", "A_BIST_DIN", "A_BIST_BM"):
                self.assertIn(port, ports, f"{instance} lost {port}")
                self.assertNotIn(ports[port], ("1'd0", "0", "1'b0"),
                                 f"{instance}.{port} is tied off: "
                                 f"{ports[port]}")
                self.assertTrue(ports[port].startswith(controller),
                                f"{instance}.{port} is {ports[port]}, "
                                f"expected a {controller}* signal")

    def test_the_summary_matches_the_generated_design(self):
        self.assertEqual(self.summary["macros"],
                         [{"controller": "mbist_ram", "macro": "ram"},
                          {"controller": "mbist_rom", "macro": "rom"}])
        self.assertEqual(len(self.summary["csrs"]), 8)
        # a CSRStorage has a storage register; a CSRStatus is a wire the design
        # drives, so the two kinds are checked differently
        for controller in ("mbist_ram", "mbist_rom"):
            self.assertIn(f"reg           {controller}_start_storage;",
                          self.verilog)
            for status in ("status", "errors", "fail"):
                self.assertRegex(
                    self.verilog,
                    rf"wire\s+\[\d+:0\] {controller}_{status}_status;")
        self.assertEqual(self.summary["external_start"],
                         "test_mode & mbist_start")

    def test_the_core_is_held_while_a_run_is_in_progress(self):
        # the last assignment to the CPU reset signal wins, so it has to carry
        # both the SoCController terms and the MBIST hold
        assignments = re.findall(r"^\s*reset = (.*?);", self.verilog, re.MULTILINE)
        self.assertTrue(assignments, "the CPU reset expression is not emitted")
        final = assignments[-1]
        for controller in ("mbist_ram", "mbist_rom"):
            self.assertIn(f"{controller}_cpu_hold", final, final)
        self.assertIn("soc_rst", final, final)
        self.assertIn("cpu_rst", final, final)
        self.assertNotIn("1'd0", final)

    def test_a_run_can_be_started_from_pads_without_firmware(self):
        self.assertIn("input  wire          test_mode", self.verilog)
        self.assertIn("input  wire          mbist_start", self.verilog)
        # the pad path feeds the controllers' external start, gated by test mode
        self.assertIn("test_mode", self.verilog)
        gate = re.search(
            r"assign mbist_(?:ram|rom)_external_start = ([^;]+);", self.verilog)
        self.assertIsNotNone(gate, "no external_start assignment found")
        self.assertIn("mbist_start", gate.group(1))
        self.assertIn("test_mode", gate.group(1))

    def test_synthesis_maps_the_soc_without_undriven_bist_nets(self):
        result = subprocess.run(
            [
                "yosys", "-p",
                "read_verilog -sv sram_bb.v; "
                "read_verilog VexRiscv_Min.v; "
                "read_verilog -sv vexriscv.v; "
                "synth -top vexriscv; stat",
            ],
            cwd=self.build_dir, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr[-3000:])
        log = result.stdout + result.stderr
        self.assertNotIn("Warning: Wire", log, "undriven or unused net in the SoC")
        self.assertNotIn("multiple conflicting drivers", log)
        self.assertRegex(log, r"RM_IHPSG13_1P_1024x32_c2_bm_bist\s+2",
                         "one or both SRAM macros did not survive synthesis")
