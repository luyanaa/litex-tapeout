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


class _KeptSignals(Module):
    """Signals with no consumer, which is exactly the case ``keep`` exists for."""

    def __init__(self, extra=None):
        self.clock_domains.cd_sys = ClockDomain()
        self.clk = Signal(name="clk")
        self.i = Signal(name="i")
        self.o = Signal(name="o")
        self.dangling = Signal(name="dangling")
        self.dangling.attr.add("keep")
        meta = Signal(name="meta")
        meta.attr.add("async_reg")
        meta.attr.add("keep")
        if extra is not None:
            meta.attr.add(extra)
        self.comb += [
            self.cd_sys.clk.eq(self.clk),
            self.cd_sys.rst.eq(0),
            self.o.eq(self.i),
            self.dangling.eq(self.i),
        ]
        self.sync += meta.eq(self.i)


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
        platform = ASICPlatform(memories={
            "rom": {
                "kind": "rom",
                "implementation": "synthesized_rom",
                "image": "memory_top_rom.init",
            },
        })
        dut = _InitializedMemory()
        output = platform.get_verilog(dut, name="memory_top")

        self.assertNotIn("$readmemh", output.main_source)
        self.assertIn("rom_dat0", output.main_source)
        self.assertIn("ASIC_MEMORY_INIT", output.main_source)
        filename, content, words, memory = output.memory_init[0]
        self.assertEqual(memory, "rom")
        self.assertTrue(filename.endswith(".init"))
        self.assertEqual(words, 4)
        self.assertEqual(["00000010", "00000020", "00000030", "00000040"],
                         [line.strip() for line in content.splitlines() if line.strip()])
        self.assertIn(filename, output.data_files)
        self.assertEqual(platform.legalize_memories(), [])
        with tempfile.TemporaryDirectory() as build_dir:
            built = ASICPlatform(memories=platform.memories)
            built.build(_InitializedMemory(), build_dir=build_dir, build_name="memory_top", run=False)
            image = os.path.join(build_dir, filename)
            with open(image, encoding="utf-8") as source:
                self.assertIn("00000010", source.read())

    def test_memory_block_does_not_eat_the_next_statement(self):
        from litex_tapeout.build.asic import _externalize_memory_init

        class Output:
            main_source = "initial begin\n\t$readmemh(\"a.init\", rom);\nend\nreg [31:0] rom_dat0;\ninitial begin\n\tkeep = 1;\nend\n"
            data_files = {"a.init": "00000010\n"}

        output = Output()
        verilog, manifest = _externalize_memory_init(output)
        self.assertIn("reg [31:0] rom_dat0;", verilog)
        self.assertIn("keep = 1;", verilog)
        self.assertNotIn("$readmemh", verilog)
        self.assertIn("a.init", output.data_files)
        self.assertEqual(manifest[0][3], "rom")

    def test_rom_without_an_implementation_is_illegal(self):
        platform = ASICPlatform()
        platform.get_verilog(_InitializedMemory(), name="memory_top")
        errors = platform.legalize_memories()
        self.assertTrue(any("no ASIC memory implementation" in error for error in errors))
        with tempfile.TemporaryDirectory() as build_dir:
            with self.assertRaises(RuntimeError):
                ASICPlatform().build(_InitializedMemory(), build_dir=build_dir, build_name="memory_top", run=False)

    def test_generated_clock_is_emitted(self):
        io = [("sys_clk", 0, Pins(1))]
        platform = ASICPlatform(io=io)
        sys_clk = platform.request("sys_clk")
        platform.add_period_constraint(sys_clk, 10, name="sys")
        platform.add_generated_clock("clk_div", "sys", "clk_div", 2)
        dut = Module()
        dut.clock_domains.cd_sys = ClockDomain()
        dut.comb += dut.cd_sys.clk.eq(sys_clk)
        with tempfile.TemporaryDirectory() as build_dir:
            platform.build(dut, build_dir=build_dir, build_name="clocks", run=False)
            with open(os.path.join(build_dir, "clocks.sdc"), encoding="utf-8") as source:
                sdc = source.read()
        self.assertIn("create_generated_clock -name clk_div -source [get_clocks {sys}] -divide_by 2 [get_nets {clk_div}]", sdc)
        self.assertIn("set_false_path is a timing exception, not CDC or RDC evidence", sdc)

    def test_generated_clock_can_be_sourced_from_a_port_and_inverted(self):
        io = [("sys_clk", 0, Pins(1))]
        platform = ASICPlatform(io=io)
        sys_clk = platform.request("sys_clk")
        platform.add_period_constraint(sys_clk, 10, name="sys")
        platform.add_generated_clock(
            "clk_inv", sys_clk, "clk_inv", 1, invert=True)
        dut = Module()
        dut.clock_domains.cd_sys = ClockDomain()
        dut.comb += dut.cd_sys.clk.eq(sys_clk)
        with tempfile.TemporaryDirectory() as build_dir:
            platform.build(dut, build_dir=build_dir, build_name="clocks", run=False)
            with open(os.path.join(build_dir, "clocks.sdc"), encoding="utf-8") as source:
                sdc = source.read()
        self.assertIn(
            "create_generated_clock -name clk_inv "
            "-source [get_ports {sys_clk}] -invert -divide_by 1 "
            "[get_nets {clk_inv}]", sdc)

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

    def test_synthesis_attributes_reach_the_verilog(self):
        """``attr_translate`` defaults to an empty table, and LiteX's writer
        drops any attribute it cannot resolve.  Every ``attr.add("keep")`` and
        ``attr.add("async_reg")`` in this repository used to vanish, which let
        ``opt_clean`` delete the nets DFT insertion binds to."""

        platform = ASICPlatform()
        dut = _KeptSignals()
        verilog = platform.get_verilog(dut, name="kept").main_source

        self.assertIn('(* keep = "true" *)', verilog)
        self.assertRegex(
            verilog,
            r'\(\*[^)]*async_reg\s*=\s*"true"[^)]*\)[\s\n]*reg\s+meta;')
        self.assertRegex(verilog, r'\(\*[^)]*keep[^)]*\)[\s\n]*wire\s+dangling;')

    def test_an_unlisted_attribute_is_not_invented(self):
        """The table is a whitelist: an unknown name stays invisible rather than
        being emitted as a Verilog attribute no tool understands."""

        platform = ASICPlatform()
        dut = _KeptSignals(extra="not_a_real_directive")
        verilog = platform.get_verilog(dut, name="kept").main_source
        self.assertNotIn("not_a_real_directive", verilog)


from litex.build.generic_platform import Pins  # noqa: E402
