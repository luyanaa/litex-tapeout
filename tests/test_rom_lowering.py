import os
import re
import tempfile
import unittest

from migen import ClockDomain, Memory, Module, Signal

from litex_tapeout.build.asic import ASICPlatform
from litex_tapeout.build.rom_lowering import emit_case_function, parse_init_words
from litex_tapeout.verify.rom import check_netlist, check_rtl, extract_roms, verify_rom


WORDS = [(0x1000 + i * 7) & 0xFFFFFFFF for i in range(64)]


class _RomDesign(Module):
    """A read-only memory with an initialization image, like a LiteX boot ROM."""

    def __init__(self, words=WORDS, name="rom"):
        self.clock_domains.cd_sys = ClockDomain()
        self.adr = Signal(max=len(words))
        self.dat = Signal(32)
        self.cnt = Signal(4)
        self.sync += self.cnt.eq(self.cnt + 1)
        self.specials.mem = Memory(32, len(words), init=list(words), name=name)
        port = self.mem.get_port()
        port.clock = self.cd_sys.clk
        self.specials += port
        self.comb += [port.adr.eq(self.adr), self.dat.eq(port.dat_r)]


class _RamDesign(Module):
    """A writable memory with an image: not a ROM, must not be lowered."""

    def __init__(self):
        self.clock_domains.cd_sys = ClockDomain()
        self.adr = Signal(3)
        self.dat = Signal(32)
        self.we = Signal()
        self.dat_w = Signal(32)
        self.cnt = Signal(4)
        self.sync += self.cnt.eq(self.cnt + 1)
        self.specials.mem = Memory(32, 8, init=[1, 2, 3, 4, 5, 6, 7, 8], name="ram")
        port = self.mem.get_port(write_capable=True)
        port.clock = self.cd_sys.clk
        self.specials += port
        self.comb += [
            port.adr.eq(self.adr),
            port.we.eq(self.we),
            port.dat_w.eq(self.dat_w),
            self.dat.eq(port.dat_r),
        ]


class RomLoweringTest(unittest.TestCase):
    def _lowered(self, design=None, memories=None):
        platform = ASICPlatform(memory_init="lower", memories=memories)
        output = platform.get_verilog(design or _RomDesign(), name="rom_top")
        return platform, output.main_source

    def test_image_becomes_case_logic(self):
        platform, verilog = self._lowered()

        self.assertNotIn("$readmemh", verilog)
        self.assertNotRegex(verilog, r"reg \[31:0\] rom\s*\[0:63\]")
        self.assertIn("function [31:0] rom_rom_read;", verilog)
        self.assertIn("case (a)", verilog)
        self.assertIn("rom_dat0 <= rom_rom_read(", verilog)
        # every word appears as a literal constant
        for adr, word in enumerate(WORDS[:4]):
            self.assertIn(f"6'd{adr}: rom_rom_read = 32'h{word:08x};", verilog)

        roms = platform.toolchain.lowered_memories
        self.assertEqual(len(roms), 1)
        rom = roms[0]
        self.assertEqual((rom.name, rom.width, rom.depth), ("rom", 32, 64))
        self.assertEqual(list(rom.words), WORDS)

    def test_sdc_records_the_lowered_rom(self):
        platform = ASICPlatform(memory_init="lower")
        with tempfile.TemporaryDirectory() as build_dir:
            platform.build(_RomDesign(), build_dir=build_dir, build_name="rom_top", run=False)
            with open(os.path.join(build_dir, "rom_top.sdc"), encoding="utf-8") as source:
                sdc = source.read()
            with open(os.path.join(build_dir, "rom_top.v"), encoding="utf-8") as source:
                verilog = source.read()
        rom = platform.toolchain.lowered_memories[0]
        self.assertIn(f"# rom-lowered name=rom depth=64 width=32 sha256={rom.sha256}", sdc)
        self.assertNotIn("$readmemh", verilog)
        self.assertEqual(platform.legalize_memories(), [])

    def test_three_level_equivalence(self):
        platform, verilog = self._lowered()

        report = platform.verify_roms()

        self.assertEqual(report[0]["name"], "rom")
        self.assertEqual(report[0]["addresses"], 64)
        self.assertTrue(report[0]["rtl_matches_image"])
        self.assertTrue(report[0]["netlist_matches_image"])
        # the emitted function is the one that was checked
        self.assertIn("rom", extract_roms(verilog))

    def test_single_corrupted_rtl_word_is_rejected(self):
        _, verilog = self._lowered()
        correct = f"{WORDS[42]:08x}"
        corrupted = f"{WORDS[42] ^ 0x1:08x}"
        self.assertIn(correct, verilog)
        broken = verilog.replace(correct, corrupted, 1)

        with self.assertRaises(RuntimeError) as raised:
            verify_rom(broken, "rom", WORDS)
        self.assertIn("ROM_RTL != ROM_firmware at 42", str(raised.exception))

    def test_corrupted_image_is_rejected_by_the_netlist_proof(self):
        _, verilog = self._lowered()
        wrong = list(WORDS)
        wrong[7] ^= 0xDEAD
        # the SAT proof compares the synthesized ROM against the given image,
        # so a wrong image can never pass ...
        with self.assertRaises(RuntimeError):
            check_netlist(verilog, "rom", wrong)
        # ... and the RTL check exposes the real contents, not the given image
        observed = check_rtl(verilog, "rom", wrong)
        self.assertEqual(observed[7], WORDS[7])
        self.assertNotEqual(observed[7], wrong[7])
        with self.assertRaises(RuntimeError):
            verify_rom(verilog, "rom", wrong)

    def test_large_rom_is_exhaustively_checked(self):
        words = [(0xC0DE0000 | i) & 0xFFFFFFFF for i in range(256)]

        platform, verilog = self._lowered(design=_RomDesign(words, name="rom"),
                                          memories={"rom": {"kind": "rom",
                                                            "implementation": "synthesized_rom"}})

        observed = check_rtl(verilog, "rom", words)
        self.assertEqual(observed, dict(enumerate(words)))
        self.assertEqual(platform.legalize_memories(), [])

    def test_writable_memory_is_not_lowered(self):
        platform = ASICPlatform(memory_init="lower")
        output = platform.get_verilog(_RamDesign(), name="ram_top")

        self.assertNotIn("ram_rom_read", output.main_source)
        self.assertNotIn("$readmemh", output.main_source)
        self.assertIn("ASIC_MEMORY_INIT", output.main_source)
        self.assertEqual(platform.toolchain.lowered_memories, [])
        self.assertEqual([entry[3] for entry in platform.toolchain.memory_manifest], ["ram"])

        errors = platform.legalize_memories()
        self.assertTrue(any("was not lowered" in error for error in errors))
        with tempfile.TemporaryDirectory() as build_dir:
            with self.assertRaises(RuntimeError):
                ASICPlatform(memory_init="lower").build(
                    _RamDesign(), build_dir=build_dir, build_name="ram_top", run=False)

    def test_declared_implementation_must_not_contradict_lowering(self):
        platform, _ = self._lowered(memories={
            "rom": {"kind": "rom", "implementation": "external_rom", "image": "rom.init"}})

        errors = platform.legalize_memories()
        self.assertTrue(any("contradicts ROM lowering" in error for error in errors))

    def test_emit_case_function_is_deterministic(self):
        first = emit_case_function("rom", 32, 64, WORDS)
        second = emit_case_function("rom", 32, 64, WORDS)
        self.assertEqual(first, second)
        self.assertIn("default: rom_rom_read = {32{1'bx}};", first)
        self.assertEqual(parse_init_words("00000010\n00000020\n"), [0x10, 0x20])


if __name__ == "__main__":
    unittest.main()
