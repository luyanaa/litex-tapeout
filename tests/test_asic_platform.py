import os
import re
import subprocess
import tempfile
import unittest

from migen import ClockDomain, Memory, Module, Signal

from litex_tapeout.build.asic import ASICPlatform


class _ResetRegister(Module):
    def __init__(self):
        self.clock_domains.cd_sys = ClockDomain()
        self.clk = Signal(name="clk")
        self.rst = Signal(name="rst")
        self.i = Signal(name="i")
        self.o = Signal(name="o", reset=1)
        self.comb += [
            self.cd_sys.clk.eq(self.clk),
            self.cd_sys.rst.eq(self.rst),
        ]
        self.sync += self.o.eq(self.i)


class _InitializedMemory(Module):
    def __init__(self):
        self.clock_domains.cd_sys = ClockDomain()
        self.specials.mem = Memory(32, 4, init=[0x10, 0x20, 0x30, 0x40], name="rom")
        port = self.mem.get_port()
        self.specials += port
        self.adr = Signal(2, name="adr")
        self.dat = Signal(32, name="dat")
        self.comb += [
            self.cd_sys.clk.eq(Signal(name="clk")),
            port.adr.eq(self.adr),
            self.dat.eq(port.dat_r),
        ]


class ASICPlatformTest(unittest.TestCase):
    def test_register_reset_is_explicit_and_has_no_initializer(self):
        platform = ASICPlatform()
        dut = _ResetRegister()
        verilog = platform.get_verilog(dut, name="reset_reg").main_source

        self.assertRegex(verilog, r"(?m)^reg\s+o;$")
        self.assertNotRegex(verilog, r"(?m)^reg\s+o\s*=")
        self.assertIn("if (sys_rst) begin", verilog)
        self.assertIn("o <= 1'd1;", verilog)

    def test_memory_image_is_externalized(self):
        platform = ASICPlatform()
        dut = _InitializedMemory()
        output = platform.get_verilog(dut, name="memory_top")

        self.assertNotIn("$readmemh", output.main_source)
        self.assertIn("ASIC_MEMORY_INIT", output.main_source)
        filename, content, words = output.memory_init[0]
        self.assertTrue(filename.endswith(".init"))
        self.assertEqual(words, 4)
        self.assertEqual(["00000010", "00000020", "00000030", "00000040"],
                         [line.strip() for line in content.splitlines() if line.strip()])
        self.assertNotIn(filename, output.data_files)

    def test_sdc_uses_ports_and_false_paths(self):
        io = [("sys_clk", 0, Pins(1)), ("aux_clk", 0, Pins(1))]
        platform = ASICPlatform(io=io)
        sys_clk = platform.request("sys_clk")
        aux_clk = platform.request("aux_clk")
        platform.add_period_constraint(sys_clk, 10, name="sys")
        platform.add_period_constraint(aux_clk, 25, name="aux")
        platform.add_false_path_constraint(sys_clk, aux_clk)

        dut = Module()
        dut.clock_domains.cd_sys = ClockDomain()
        dut.comb += dut.cd_sys.clk.eq(sys_clk)
        with tempfile.TemporaryDirectory() as build_dir:
            platform.build(dut, build_dir=build_dir, build_name="clocks", run=False)
            with open(os.path.join(build_dir, "clocks.sdc"), encoding="utf-8") as source:
                sdc = source.read()

        self.assertIn("create_clock -name sys -period 10.000 [get_ports {sys_clk}]", sdc)
        self.assertIn("create_clock -name aux -period 25.000 [get_ports {aux_clk}]", sdc)
        self.assertIn("set_false_path -from [get_clocks {sys}] -to [get_clocks {aux}]", sdc)

    def test_generated_verilog_passes_yosys(self):
        platform = ASICPlatform()
        dut = _ResetRegister()
        with tempfile.TemporaryDirectory() as build_dir:
            platform.build(dut, build_dir=build_dir, build_name="reset_reg", run=False)
            verilog = os.path.join(build_dir, "reset_reg.v")
            subprocess.check_call([
                "yosys", "-p", "read_verilog -sv reset_reg.v; synth -top reset_reg; stat",
            ], cwd=build_dir, stdout=subprocess.DEVNULL)
            self.assertTrue(os.path.exists(verilog))


from litex.build.generic_platform import Pins  # noqa: E402
