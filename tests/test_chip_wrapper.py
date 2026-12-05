import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "flow/ihp130/vexriscv_chip/pad_contract.yaml"
WRAPPER = ROOT / "flow/ihp130/vexriscv_chip/chip_top.v"


class ChipWrapperTest(unittest.TestCase):
    def test_the_signal_pad_contract_has_one_entry_per_core_port(self):
        contract = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
        pads = contract["pads"]
        self.assertEqual(len(pads), 20)
        self.assertEqual(len({entry["name"] for entry in pads}), 20)
        self.assertEqual(
            len({entry["port"] for entry in pads}), 20,
            "a core port must not be connected to two different pads",
        )
        self.assertIn("jtag_tdo_oe", {entry.get("enable") for entry in pads})

    def test_the_checked_in_wrapper_is_reproducible(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "chip_top.v"
            result = subprocess.run(
                [sys.executable, "scripts/gen_chip_wrapper.py",
                 "--contract", str(CONTRACT), "--output", str(output)],
                cwd=ROOT, text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(output.read_text(), WRAPPER.read_text())

    def test_every_contract_pad_is_a_wrapper_port_and_cell(self):
        contract = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
        wrapper = WRAPPER.read_text(encoding="utf-8")
        for entry in contract["pads"]:
            with self.subTest(pad=entry["name"]):
                instance = entry["name"]
                port = instance[:-4] + "_PAD"
                self.assertIn(f"inout wire {port}", wrapper)
                self.assertIn(f"{entry['cell']} {instance}", wrapper)
                self.assertIn(f".{entry['port']}", wrapper)
        self.assertIn("sg13cmos5l_IOPadTriOut4mA jtag_tdo_pad", wrapper)
        self.assertIn(".c2p_en(sig_jtag_tdo_oe)", wrapper)


    def test_chip_sdc_references_each_io_domain(self):
        sdc = (ROOT / "flow/ihp130/vexriscv_chip/chip_top.sdc").read_text(
            encoding="utf-8")
        self.assertIn("set scan_clocks [get_clocks scan_clk_PAD]", sdc)
        self.assertIn("set jtag_clocks [get_clocks jtag_tck_PAD]", sdc)
        self.assertIn("set_input_delay -max $input_delay_value -clock $jtag_clocks $jtag_inputs", sdc)
        self.assertIn("set_output_delay $output_delay_value -clock $jtag_clocks -clock_fall $jtag_outputs", sdc)
        self.assertIn("set_input_delay -max $input_delay_value -clock $scan_clocks $scan_inputs", sdc)
        self.assertNotIn("set_clock_groups -asynchronous -group [get_clocks {clk_PAD}]", sdc)
        self.assertNotIn("set_input_delay -min 0 -clock $clocks $input_ports", sdc)

    def test_the_wrapper_elaborates_against_a_stub_core_and_pad_library(self):
        yosys = shutil.which("yosys")
        if yosys is None:
            self.skipTest("yosys is not installed")
        contract = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
        ports = []
        for entry in contract["pads"]:
            direction = "output" if entry["direction"] in ("output", "tri") else "input"
            ports.append(f"    {direction} wire {entry['port']}")
        ports.append("    output wire jtag_tdo_oe")
        core = "module vexriscv (\n" + ",\n".join(ports) + "\n);\nendmodule\n"
        stubs = """module sg13cmos5l_IOPadIn(input pad, output p2c); assign p2c=pad; endmodule
module sg13cmos5l_IOPadOut4mA(input c2p, output pad); assign pad=c2p; endmodule
module sg13cmos5l_IOPadTriOut4mA(input c2p, input c2p_en, output pad); assign pad=c2p_en?c2p:1'bz; endmodule
module sg13cmos5l_IOPadIOVdd(); endmodule
module sg13cmos5l_IOPadIOVss(); endmodule
module sg13cmos5l_IOPadVdd(); endmodule
module sg13cmos5l_IOPadVss(); endmodule
"""
        with tempfile.TemporaryDirectory() as tmp:
            core_path = Path(tmp) / "core.v"
            stub_path = Path(tmp) / "pads.v"
            core_path.write_text(core)
            stub_path.write_text(stubs)
            result = subprocess.run(
                [yosys, "-q", "-p",
                 f"read_verilog -lib {stub_path}; "
                 f"read_verilog {core_path} {WRAPPER}; "
                 "hierarchy -top chip_top; check"],
                cwd=ROOT, text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
