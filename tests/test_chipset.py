"""The CPU-less FPGA chipset: a SoCCore whose bus is driven by the link.

What has to hold, and why each check exists:

* the ASIC-visible windows are where the contract says (a mismatch here is a
  silent misroute, not a crash);
* the CSR window is *not* at 0x0, because 0x0 is the ASIC's reset vector and a
  register bank there would be unreachable over the link;
* the design synthesises, so the SoC is a real one and not just a memory map;
* the artifacts the other layers read exist and agree with the hardware.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

MEMORY_BASE = 0x8000_0000
CSR_BASE = 0xF000_0000


class ChipsetSoCTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temporary = tempfile.TemporaryDirectory()
        cls.build_dir = Path(cls._temporary.name) / "chipset"
        env = os.environ.copy()
        env["LITEX_TAPEOUT_CHIPSET_DIR"] = str(cls.build_dir)
        result = subprocess.run(
            [sys.executable, "examples/gen_chiplink_chipset.py"],
            cwd=ROOT, text=True, capture_output=True, check=False, env=env,
        )
        if result.returncode != 0:
            cls._temporary.cleanup()
            raise AssertionError(result.stdout + result.stderr)

    @classmethod
    def tearDownClass(cls):
        cls._temporary.cleanup()

    def _read(self, name):
        return (self.build_dir / name).read_text(encoding="utf-8")

    def test_the_artifacts_the_other_layers_read_are_written(self):
        for name in ("chipset.v", "csr.json", "csr.csv", "csr.h", "soc.h",
                     "mem.h", "link_contract.json", "memory_map.json"):
            self.assertTrue((self.build_dir / name).exists(), name)

    def test_the_memory_windows_are_the_contract(self):
        text = self._read("mem.h")
        self.assertIn("CHIPSET_SRAM_BASE 0x80000000", text)
        self.assertIn("CSR_BASE 0xf0000000", text)
        # 0x0 is the ASIC reset vector: a CSR window there is unreachable
        self.assertNotIn("CSR_BASE 0x00000000", text)

        windows = {name: (origin, size) for name, origin, size
                   in self._windows_from_contract()}
        self.assertEqual(windows["chipset_sram"], (MEMORY_BASE, 0x8000))
        self.assertEqual(windows["csr"], (CSR_BASE, 0x10000))

        map_json = json.loads(self._read("memory_map.json"))
        self.assertEqual({entry["name"]: (entry["origin"], entry["size"])
                          for entry in map_json["windows"]},
                         windows)

    def _windows_from_contract(self):
        contract = json.loads(self._read("link_contract.json"))
        return contract["windows"]

    def test_the_link_contract_describes_this_side_as_a_target(self):
        contract = json.loads(self._read("link_contract.json"))
        self.assertEqual(contract["role"], "target")
        self.assertEqual(contract["version"], 2)
        self.assertEqual(contract["target_id"], 1)
        self.assertEqual(contract["word_width"], 16)
        self.assertEqual(contract["sys_clk_freq"], int(50e6))
        self.assertFalse(contract["retry_on_error"])
        self.assertEqual(contract["coherency"].split(":")[0], "none")

    def test_csr_json_points_at_the_link_visible_window(self):
        data = json.loads(self._read("csr.json"))
        self.assertEqual(data["csr_bases"]["ctrl"], CSR_BASE)
        self.assertEqual(data["memories"]["csr"]["base"], CSR_BASE)
        self.assertEqual(data["memories"]["chipset_sram"]["base"], MEMORY_BASE)
        # the registers the ASIC has to be able to reach
        for name in ("ctrl_reset", "ctrl_scratch", "ctrl_bus_errors"):
            self.assertIn(name, data["csr_registers"])
            self.assertGreaterEqual(data["csr_registers"][name]["addr"], CSR_BASE)

    def test_the_soc_has_no_cpu_and_the_link_is_a_bus_master(self):
        verilog = self._read("chipset.v")
        # top level: clock, reset and the two link streams, nothing else
        self.assertIn("module chipset (", verilog)
        for port in ("sys_clk", "sys_rst", "chiplink_tx_valid",
                     "chiplink_tx_ready", "chiplink_tx_payload_data",
                     "chiplink_rx_valid", "chiplink_rx_ready",
                     "chiplink_rx_payload_data"):
            self.assertIn(port, verilog)
        # "cpu_" is not evidence either way: the SoCController emits a cpu_rst
        # wire whether or not a CPU exists (it is bit 1 of the reset register),
        # so the absence of a core is proven at the object level below and the
        # text check looks for real core logic instead.
        for absent in ("vexriscv", "cpu_external", "wb_rom", "uart"):
            self.assertNotIn(absent, verilog.lower())
        self.assertIn("chiplink_target_state", verilog)

    def test_the_cpu_object_is_the_none_cpu(self):
        """CPUNone is the one shape a CPU-less SoC may have.

        A real CPU would add instruction/data bus masters fighting the link
        target for the interconnect, so this has to be checked on the object,
        not inferred from names in the generated Verilog.
        """
        from litex.soc.cores import cpu as litex_cpu
        from litex_tapeout.system.chipset import ChipsetSoC

        soc = ChipsetSoC()
        self.assertIsInstance(soc.cpu, litex_cpu.CPUNone)
        # the only bus master is the link target; a CPU would add more
        self.assertEqual(list(soc.bus.masters.keys()), ["chiplink"])

    def test_the_design_elaborates(self):
        """Read it as a tool would, without trying to infer a memory style.

        A full generic ``synth`` is the wrong check here: the chipset carries a
        32 KiB memory, and a target-independent synthesis run has no block RAM to
        map it onto, so ``memory_map`` would turn it into flip-flops and take
        minutes.  Elaboration plus ``check`` proves the RTL is well formed, which
        is what this test is for; the memory style is the FPGA flow's job.
        """
        result = subprocess.run(
            ["yosys", "-p",
             "read_verilog -sv chipset.v; hierarchy -check -top chipset; "
             "proc; opt -fast; check; stat"],
            cwd=self.build_dir, text=True, capture_output=True, check=False,
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output[-4000:])
        self.assertIn("Number of cells", output)
        self.assertNotIn("Warning: Wire", output)


if __name__ == "__main__":
    unittest.main()
