"""The VexRiscv SoC with MBIST wired in: control, CPU hold, and no tied-off ports.

The point of these tests is DFT-009: MBIST must not depend on the CPU having
booted, and it must not fight the CPU for the array either.  So the SoC is
generated with MBIST enabled and the *generated artefact* is inspected -- the
BIST ports must be driven by real wires, the CSRs must exist, the core must be
held while a run is in progress, and synthesis must not report undriven or
multiply driven nets.

The second half is the test clock: ``A_BIST_CLK`` has to come from the
``bist_clk`` pad, the March engine has to be registered in that clock's domain
(with the CSR side and the handshake left in ``sys``), and the only signals the
two domains share have to be the toggle handshake.  A design that keeps the
engine on ``sys`` while the macro is clocked by the pad would still synthesize
and would still pass the port test above, which is why the clock of each
register is checked here rather than assumed.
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

    def _collar_sources(self, net):
        """What drives a macro pin, looking through the pin collar.

        Every macro pin goes through an ``sg13cmos5l_buf_4`` placed against the
        macro (``litex_tapeout/ip/ihp_sram.py``), so a port that used to be
        driven by a controller net is now driven by ``<port>_collar`` (or, for a
        vector, by one buffer per bit).  The buffer is part of the SoC, not of
        the controller, so the assertion looks through it instead of being
        relaxed.
        """
        pattern = re.compile(
            r"sg13cmos5l_buf_4 \w+\s*\(\s*// Inputs\.\s*\.A \((?P<source>[^)]*)\)"
            r"[^;]*?\.X \((?P<target>[^)]*)\)")
        sources = []
        for match in pattern.finditer(self.verilog):
            target = match.group("target").strip()
            if target == net or target.startswith(net + "["):
                sources.append(match.group("source").strip())
        return sources

    def test_both_macros_have_a_live_bist_port(self):
        for instance in MACROS:
            ports = self._macro_ports(instance)
            controller = "mbist_" + instance.removeprefix("u_")
            read_only = instance == "u_rom"
            for port in ("A_BIST_CLK", "A_BIST_EN", "A_BIST_MEN", "A_BIST_WEN",
                         "A_BIST_REN", "A_BIST_ADDR", "A_BIST_DIN", "A_BIST_BM"):
                self.assertIn(port, ports, f"{instance} lost {port}")
                expression = ports[port]
                sources = self._collar_sources(expression) or [expression]
                if read_only and port in ("A_BIST_DIN", "A_BIST_BM"):
                    # A read-only macro cannot take a BIST write: the pattern
                    # bus stays tied off and costs neither a buffer nor a net.
                    for source in sources:
                        self.assertIn(source, ("1'd0", "0", "1'b0", "32'd0"),
                                      f"{instance}.{port} is {expression}")
                    continue
                for source in sources:
                    self.assertNotIn(source, ("1'd0", "0", "1'b0"),
                                     f"{instance}.{port} is tied off: {expression}")
                    self.assertIn(controller, source,
                                  f"{instance}.{port} is {expression}, driven by "
                                  f"{source}, expected a {controller}* signal")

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

    # ---- the test clock ---------------------------------------------------

    def _clocked_blocks(self):
        """``{clock net: {register names}}`` for every ``always @(posedge ...)``."""

        blocks = {}
        for chunk in self.verilog.split("always @(posedge ")[1:]:
            clock, _, body = chunk.partition(")")
            blocks.setdefault(clock.strip(), set()).update(
                re.findall(r"^\s+(\w+)\s*<=", body, re.MULTILINE))
        return blocks

    def _alias_of(self, name, hops=4):
        """Follow ``assign name = other;`` chains used for pad aliases."""

        for _ in range(hops):
            match = re.search(rf"^assign {name} = (\w+);$", self.verilog,
                              re.MULTILINE)
            if match is None:
                return name
            name = match.group(1)
        return name

    ENGINE = ("mbist_errors", "mbist_done", "mbist_failed",
              "mbist_first_fail_addr", "mbist_first_fail_phase",
              "mbist_fail_bits_latched")
    # named `mbist_*` inside `MbistCSR`, so the instance adds a second prefix.
    # The sending side of each direction sits with the domain that owns the event.
    SYSTEM_HANDSHAKE = ("mbist_run_active", "mbist_done_sticky",
                        "mbist_start_level", "mbist_start_ack_meta",
                        "mbist_start_ack_sync", "mbist_start_ack_prev",
                        "mbist_start_reject_meta",
                        "mbist_start_reject_sync", "mbist_start_reject_prev",
                        "mbist_start_rejected",
                        "mbist_start_timeout", "mbist_timeout_count",
                        "mbist_abort_ack_meta", "mbist_abort_ack_sync",
                        "mbist_abort_ack_prev",
                        "mbist_done_meta", "mbist_done_sync",
                        "mbist_done_sync_prev",
                        "mbist_errors_csr", "mbist_fail_csr",
                        "mbist_fail_bits_csr", "mbist_failed_csr")
    BIST_HANDSHAKE = ("mbist_start_sync", "mbist_start_sync_prev",
                      "mbist_start_seen", "mbist_start_ack",
                      "mbist_start_reject", "mbist_grant_sync",
                      "mbist_grant_sync_prev", "mbist_abort_sync",
                      "mbist_abort_sync_prev", "mbist_done_toggle")

    def test_the_test_clock_is_a_pad_and_reaches_a_bist_clk_port(self):
        self.assertIn("input  wire          bist_clk", self.verilog)
        for instance in MACROS:
            clock = self._macro_ports(instance)["A_BIST_CLK"]
            self.assertEqual(self._alias_of(clock), "bist_clk",
                             f"{instance}.A_BIST_CLK does not reach the pad")

    def test_the_march_engine_is_registered_on_the_test_clock(self):
        for clock, names in self._clocked_blocks().items():
            if self._alias_of(clock) != "bist_clk":
                continue
            for controller in ("mbist_ram", "mbist_rom"):
                for register in self.ENGINE:
                    self.assertIn(f"{controller}_{register}", names,
                                  f"{controller}_{register} is not on {clock}")

    def test_the_engine_is_not_left_behind_on_the_system_clock(self):
        for clock, names in self._clocked_blocks().items():
            if self._alias_of(clock) == "bist_clk":
                continue
            for controller in ("mbist_ram", "mbist_rom"):
                for register in self.ENGINE:
                    self.assertNotIn(
                        f"{controller}_{register}", names,
                        f"{controller}_{register} is still registered on {clock}")

    def _split_clocks(self):
        """``(system-domain registers, test-clock registers)``."""

        system, test_clock = set(), set()
        for clock, names in self._clocked_blocks().items():
            target = test_clock if self._alias_of(clock) == "bist_clk" else system
            target |= names
        return system, test_clock

    def test_only_the_handshake_crosses(self):
        system, test_clock = self._split_clocks()
        controllers = ("mbist_ram", "mbist_rom")
        for controller in controllers:
            for register in self.SYSTEM_HANDSHAKE:
                self.assertIn(f"{controller}_{register}", system,
                              f"{controller}_{register} missing from the system side")
            for register in self.BIST_HANDSHAKE:
                self.assertIn(f"{controller}_{register}", test_clock,
                              f"{controller}_{register} missing from the BIST side")

        # And nothing else of a controller is on the test clock: the engine's own
        # registers, the addressing, the receiving end of the handshake, and one
        # state register per FSM.  A register that appears here without being
        # listed is a register that was left on the wrong clock.
        allowed = {f"{controller}_{suffix}" for controller in controllers
                   for suffix in ("addr", "phase") + self.ENGINE + self.BIST_HANDSHAKE}
        states = {name for name in test_clock if name.endswith("_state")}
        self.assertEqual(len(states), len(controllers),
                         f"one state register per engine expected: {states}")
        remaining = test_clock - allowed - states
        self.assertEqual(remaining, set(), remaining)

    def test_the_bist_domain_reset_is_synchronised(self):
        # The test clock may be stopped when sys_rst is released; a direct
        # cd_bist.rst would never sample the deassert edge.
        self.assertIn("litex_tapeout_reset_sync", self.verilog)
        self.assertIn("module litex_tapeout_reset_sync", self.verilog)
        self.assertIn(".arst (sys_rst)", self.verilog)
        self.assertIn("assign bist_rst = rst;", self.verilog)

    def test_the_cpu_hold_uses_the_handshake_not_a_bist_domain_level(self):
        holds = re.findall(r"^assign mbist_(?:ram|rom)_cpu_hold = (.*?);$",
                           self.verilog, re.MULTILINE)
        self.assertEqual(len(holds), 2, holds)
        for expression in holds:
            # `busy` lives in the BIST domain; synchronising a level would be the
            # bug this checks for
            self.assertIn("run_active", expression, expression)
            self.assertNotIn("_busy", expression, expression)

    def test_the_summary_and_the_sdc_describe_the_test_clock(self):
        self.assertEqual(self.summary["bist_clock_domain"], "bist")
        self.assertIn("bist_clk", self.summary["bist_clock"])
        self.assertIn("request level", self.summary["bist_handshake"])
        self.assertIn("accept/reject", self.summary["bist_handshake"])
        sdc = (self.build_dir / "vexriscv.sdc").read_text(encoding="utf-8")
        self.assertIn("create_clock -name bist -period 40.000", sdc)
        # A blanket bidirectional false path is not CDC evidence.  The SoC
        # constrains the crossing as a data path.
        #
        # The flag has to be one OpenSTA accepts: ``-datapath_only`` is not a
        # keyword there, and an unknown flag aborts ``read_sdc`` and the whole
        # PnR run rather than being ignored.  ``-ignore_clock_latency`` is
        # OpenSTA's data-path-only form.
        self.assertIn("set_max_delay -ignore_clock_latency 2.500 "
                      "-from [get_clocks {sys}] -to [get_clocks {bist}]", sdc)
        # The result snapshot is quasi-static: it is copied after run_done has
        # crossed the 2-FF synchroniser, so the bus has a whole sys period.
        self.assertIn("set_max_delay -ignore_clock_latency 15.000 "
                      "-from [get_clocks {bist}] -to [get_clocks {sys}]", sdc)
        self.assertIn(
            "set_false_path -from [get_pins {u_ram/A_CLK u_rom/A_CLK}] "
            "-to [get_clocks {bist}]", sdc)
        self.assertNotIn("-datapath_only", sdc)
        # OpenSTA has no ``set_bus_skew`` at all, so the bundled-data skew
        # budget cannot be a constraint here.  It must still be recorded, and
        # the record must say that it is not checked.
        self.assertIn("# bus-skew budget 2.000 bist -> sys: NOT CHECKED", sdc)
        executed = "\n".join(line for line in sdc.splitlines()
                             if not line.lstrip().startswith("#"))
        self.assertNotIn("set_bus_skew", executed)

    def test_synthesis_maps_the_soc_without_undriven_bist_nets(self):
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
        self.assertEqual(result.returncode, 0, result.stderr[-3000:])
        log = result.stdout + result.stderr
        self.assertNotIn("Warning: Wire", log, "undriven or unused net in the SoC")
        self.assertNotIn("multiple conflicting drivers", log)
        self.assertRegex(log, r"RM_IHPSG13_1P_1024x32_c2_bm_bist\s+2",
                         "one or both SRAM macros did not survive synthesis")
