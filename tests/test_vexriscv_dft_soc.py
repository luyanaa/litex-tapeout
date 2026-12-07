"""The DFT endpoint actually wired into a VexRiscv SoC.

``ASICDftEndpoint`` used to be a set of reserved ports that the generator never
instantiated.  This test builds the SoC with both MBIST and DFT enabled and
checks the generated netlist: the endpoint is present, the CPU reset uses the
TestModeController hold, the scan reset is *not* the same signal as the CPU
hold, and the MBIST session/start come from the controller's ownership logic
rather than the raw pad.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from litex_tapeout.pdk import DEFAULT_PROCESS, pdk_root

ROOT = Path(__file__).resolve().parents[1]
STDCELL_LIB = (pdk_root() / DEFAULT_PROCESS / "libs.ref/sg13cmos5l_stdcell/lib"
               / "sg13cmos5l_stdcell_typ_1p20V_25C.lib")


class VexRiscvDftSoCTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temporary = tempfile.TemporaryDirectory()
        cls.build_dir = Path(cls._temporary.name) / "vexriscv_dft"
        env = os.environ.copy()
        env["LITEX_TAPEOUT_VEXRISCV_DIR"] = str(cls.build_dir)
        env["LITEX_TAPEOUT_WITH_MBIST"] = "1"
        env["LITEX_TAPEOUT_WITH_DFT"] = "1"
        env["LITEX_TAPEOUT_WITH_ASIC_JTAG"] = "1"
        result = subprocess.run(
            [sys.executable, "examples/gen_vexriscv_soc.py"],
            cwd=ROOT, text=True, capture_output=True, check=False, env=env,
        )
        if result.returncode != 0:
            cls._temporary.cleanup()
            raise AssertionError(result.stdout + result.stderr)
        cls.verilog = (cls.build_dir / "vexriscv.v").read_text(encoding="utf-8")
        cls.sdc = (cls.build_dir / "vexriscv.sdc").read_text(encoding="utf-8")
        cls.summary = json.loads(
            (cls.build_dir / "mbist.json").read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        cls._temporary.cleanup()

    def test_the_jtag_command_cdc_samples_the_shift_register(self):
        # Update-DR and update_value are updated on the same TCK edge; the
        # CDC must take the stable shift payload, not the register that is
        # still one command behind.
        self.assertIn(
            "control_cdc_test_control_command_hold <= "
            "tap_test_control_jtagdataregister_shift_value;", self.verilog)
        self.assertNotIn(
            "control_cdc_test_control_command_hold <= "
            "tap_test_control_jtagdataregister_update_value;", self.verilog)

    def test_transport_requests_are_selected_whole(self):
        self.assertIn("test_transport_owner", self.verilog)
        self.assertIn("test_mode_owner_transport <= test_transport_owner", self.verilog)
        # A field-wise OR could combine JTAG mode with a direct-pad SCE.
        self.assertNotIn("pad_test_request_test_mode | "
                         "jtag_request_test_mode", self.verilog)
        self.assertIn("test_request_test_mode = jtag_request_test_mode;",
                      self.verilog)
        self.assertIn("test_request_test_mode = "
                      "pad_test_request_test_mode;", self.verilog)

    def test_mbist_done_requires_both_sram_macros(self):
        self.assertIn(
            "assign test_mode_mbist_done = "
            "(mbist_ram_mbist_done_sticky & mbist_rom_mbist_done_sticky);",
            self.verilog)

    def test_the_mbist_busy_uses_the_sys_handshake_not_the_bist_level(self):
        # `busy` is a BIST-domain level.  Routing it into the test-mode policy
        # block would be a second bist -> sys crossing whose combinational cone
        # reaches the CPU pipeline.  `run_active` is asserted before the engine
        # can start and dropped only after completion/abort/timeout has crossed
        # back, so it is the sys-side view the policy block should use.
        matches = re.findall(r"^assign test_mode_mbist_busy = (.*?);$",
                             self.verilog, re.MULTILINE)
        self.assertEqual(len(matches), 1, matches)
        self.assertIn("run_active", matches[0], matches[0])
        self.assertNotIn("_busy", matches[0], matches[0])

    def test_the_mbist_snapshot_hold_exception_is_scoped_to_the_bus(self):
        # The bundled-data result bus is static after run_done crosses its
        # synchroniser, so its hold check is not a protocol requirement.  The
        # exception must be scoped through the source nets, never a blanket
        # clock-pair false path that would also hide synchroniser hold checks.
        self.assertIn("set_false_path -hold", self.sdc)
        self.assertIn("mbist_ram_mbist_first_fail_phase[*]", self.sdc)
        self.assertIn("mbist_ram_mbist_errors[*]", self.sdc)
        self.assertIn("get_pins -of_objects [get_nets", self.sdc)
        line = next(
            line for line in self.sdc.splitlines()
            if line.startswith("set_false_path -hold"))
        self.assertIn("mbist_ram_mbist_failed", line)
        # The timeout counters live in sys, not in the bist result snapshot.
        self.assertNotIn("timeout_count", line)
        self.assertNotIn(
            "set_false_path -hold -from [get_clocks {bist}] "
            "-to [get_clocks {sys}]\n", self.sdc)

    def test_the_tester_pads_reach_the_endpoint(self):
        for pad in ("test_mode", "test_reset", "scan_enable",
                    "scan_capture"):
            self.assertIn(f"input  wire          {pad}", self.verilog, pad)
        self.assertNotIn("scan_clk", self.verilog)
        self.assertIn("input  wire          scan_in", self.verilog)
        self.assertIn("output wire          scan_out", self.verilog)
        self.assertIn("wire          dft_dft_cpu_hold;", self.verilog)
        self.assertIn("wire          dft_dft_scan_reset;", self.verilog)
        self.assertIn("assign dft_scan_in_0 = scan_in;", self.verilog)
        self.assertIn("assign scan_out = dft_scan_out_0;", self.verilog)

    def test_the_cpu_reset_uses_the_controller_hold_not_its_scan_reset(self):
        assignments = re.findall(r"^\s*reset = (.*?);", self.verilog, re.MULTILINE)
        self.assertTrue(assignments)
        final = assignments[-1]
        self.assertIn("test_mode_cpu_hold", final, final)
        self.assertIn("mbist_ram_cpu_hold", final, final)
        self.assertIn("mbist_rom_cpu_hold", final, final)
        self.assertNotIn("dft_dft_scan_reset", final, final)

    def test_the_mbist_session_uses_the_synchronised_test_mode(self):
        for controller in ("mbist_ram", "mbist_rom"):
            assignment = re.search(
                rf"assign {controller}_test_session = (\w+);", self.verilog)
            self.assertIsNotNone(assignment, controller)
            self.assertEqual(assignment.group(1), "test_mode_mbist_session",
                             "the MBIST session must come from the controller")

    def test_the_controller_start_is_the_only_mbist_start(self):
        self.assertIn("assign test_mode_mbist_start = "
                      "test_mode_ownership_mbist_start;", self.verilog)
        self.assertIn("assign test_mode_ownership_mbist_start = ", self.verilog)
        self.assertRegex(
            self.verilog,
            r"assign mbist_ram_external_start = test_mode_mbist_start;")
        self.assertRegex(
            self.verilog,
            r"assign mbist_rom_external_start = test_mode_mbist_start;")

    def test_the_sram_dft_collar_bypasses_and_observes_the_macro(self):
        # The macro is cut out of ATPG, so its read data must be controllable
        # from a scan-visible register and its inputs must be captured by a
        # scan-visible observation register.  The bypass select is the raw
        # test-mode pad, which the cutaway ties high; a scan flop would be
        # freely assigned by ATPG and could still fall back to A_DOUT.
        self.assertIn("assign sram_dft_shift = test_mode_scan_enable;",
                      self.verilog)
        self.assertIn("assign sram_dft_test_mode = test_mode;", self.verilog)
        for instance in ("rom", "ram"):
            self.assertNotIn(f"{instance}_u_{instance}_dft_bypass ",
                             self.verilog)
            self.assertIn(f"{instance}_u_{instance}_dft_bypass_data",
                          self.verilog)
            self.assertIn(f"{instance}_u_{instance}_dft_observe", self.verilog)
            self.assertIn(
                f"assign {instance}_u_{instance}_dft_read_data = "
                f"(sram_dft_test_mode ? "
                f"{instance}_u_{instance}_dft_bypass_data : "
                f"{instance}_dout);", self.verilog)
        self.assertIn("rom_u_rom_dft_bypass_data <= 1'd0", self.verilog)
        self.assertIn("ram_u_ram_dft_bypass_data <= 1'd0", self.verilog)
        self.assertIn("if ((sram_dft_shift & (~sram_dft_test_mode))",
                      self.verilog)

    def test_the_controller_scan_controls_are_owner_qualified(self):
        # The chain shifts on sys_clk; the controller gates SCE and the scan
        # reset by scan ownership and exposes no separate scan clock.
        self.assertIn("test_mode_fsm_state == 2'd3", self.verilog)
        self.assertIn("test_mode_ownership_scan_owner", self.verilog)
        self.assertIn("assign test_mode_scan_enable = ", self.verilog)
        self.assertIn("assign test_mode_scan_reset = ", self.verilog)
        self.assertIn("wire          test_mode_conflict;", self.verilog)

    def test_the_loader_is_a_bus_master_and_has_a_transport(self):
        self.assertIn("input  wire          serial_loader_rx", self.verilog)
        self.assertIn("output reg           serial_loader_tx", self.verilog)
        self.assertIn("test_mode_loader_bus_cyc", self.verilog)
        self.assertIn("request = {test_mode_loader_bus_cyc,", self.verilog)
        self.assertIn("test_mode_loader_state", self.verilog)
        self.assertIn("test_mode_loader_loader_active", self.verilog)

    def test_the_loader_window_is_the_sram_word_aperture(self):
        self.assertIn("assign test_mode_loader_adr_base = 27'h4000000;",
                      self.verilog)
        self.assertIn("assign test_mode_loader_adr_limit = 27'h40003ff;",
                      self.verilog)
        self.assertIn("test_mode_loader_adr < test_mode_loader_adr_base",
                      self.verilog)
        self.assertIn("test_mode_loader_adr > test_mode_loader_adr_limit",
                      self.verilog)

    def test_the_test_status_is_a_csr(self):
        self.assertIn("test_status_status_status", self.verilog)
        self.assertIn("test_status_clear", self.verilog)
        self.assertIn("test_status_test_status_done_sticky", self.verilog)
        self.assertIn("test_status_status_status = {", self.verilog)

    def test_the_endpoint_is_wired_into_the_soc(self):
        # scan_enable is synchronised and kept, and the reset is a separate
        # output; that is the part that keeps a shift from clearing the chain
        self.assertIn("dft_scan_enable_sync", self.verilog)
        self.assertIn("assign dft_dft_cpu_hold = dft_dft_test_mode_sync1;",
                      self.verilog)
        self.assertIn("assign dft_dft_scan_reset = dft_dft_test_reset_sync;",
                      self.verilog)

    def test_the_asic_tap_and_jtagbone_are_present(self):
        for pad in ("jtag_tck", "jtag_tms", "jtag_tdi", "jtag_trst_n"):
            self.assertIn(f"input  wire          {pad}", self.verilog, pad)
        for pad in ("jtag_tdo", "jtag_tdo_oe"):
            self.assertIn(f"output wire          {pad}", self.verilog, pad)
        # The TAP owns the rising-edge TCK domain; the PHY is nested below
        # the TAP through JTAGBone and reuses that one domain.  The TAP keeps
        # its own falling-edge domain.
        self.assertIn("tap (ASICJTAGTAP)", self.verilog)
        self.assertIn("jtagbone (UARTBone)", self.verilog)
        self.assertIn("phy (JTAGPHY)", self.verilog)
        self.assertIn("assign jtag_clk = jtag_tck;", self.verilog)
        self.assertRegex(
            self.verilog,
            r"sg13cmos5l_inv_1\s+\w+\s*\([^;]*"
            r"\.A\s*\(jtag_tck\),[^;]*\.Y\s*\(jtag_neg_clk\)\s*\);")
        self.assertNotIn("assign jtag_neg_clk = (~jtag_tck);", self.verilog)
        self.assertNotIn("jtag_tap_jtag_clk", self.verilog)
        self.assertNotIn("jtag_phy_jtag_clk", self.verilog)
        self.assertEqual(self.verilog.count("assign jtag_clk = jtag_tck;"), 1)
        self.assertNotIn(
            "create_generated_clock -name jtag_neg",
            self.sdc,
            "repair_clock_inverters deletes jtag_neg_clk; a generated clock "
            "bound to it crashes CTS with a stale net pointer",
        )
        self.assertIn(
            "create_clock -name tck -period 100.000 [get_ports {jtag_tck}]",
            self.sdc)

        # TEST_CONTROL/STATUS are bridged through request/ack CDC, not
        # wired directly across TCK/sys.
        self.assertIn("test_control_cdc (TestControlCDC)", self.verilog)
        self.assertIn("test_status_cdc (TestStatusCDC)", self.verilog)
        self.assertIn("control_cdc_test_control_command_hold", self.verilog)
        self.assertIn("test_status_req_sync", self.verilog)
        self.assertIn("assign teststatuscdc_status_ext = {16'd0, jtag_status_source};",
                      self.verilog)

    def test_the_summary_records_the_separate_reset_policy(self):
        self.assertEqual(self.summary["scan_reset"],
                         "dft_scan_reset is separate from dft_cpu_hold")
        self.assertIn("Wishbone ACK", self.summary["bist_ownership"])
        self.assertIn("TestModeController", self.summary["test_session"])
        self.assertIn("TestModeController", self.summary["test_mode_controller"])
        self.assertIn("Wishbone master", self.summary["loader"])
        self.assertIn("test_status_status", self.summary["test_status_csr"])

    def test_synthesis_has_no_conflicting_drivers(self):
        if not STDCELL_LIB.is_file():
            self.skipTest("the IHP standard cell library must be installed")
        result = subprocess.run(
            [
                "yosys", "-p",
                f'read_liberty -lib "{STDCELL_LIB}"; '
                "read_verilog -sv sram_bb.v; "
                "read_verilog VexRiscv_Min.v; "
                "read_verilog -sv vexriscv.v; "
                "synth -top vexriscv; stat",
            ],
            cwd=self.build_dir, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr[-3000:])
        log = result.stdout + result.stderr
        self.assertNotIn("multiple conflicting drivers", log)

    def test_synthesis_has_no_undriven_wires(self):
        """No net may be read without a driver.

        This is the check LibreLane's ``Checker.YosysSynthChecks`` runs, and it
        counts every ``used but has no driver`` line as an error and quits the
        flow.  It caught 50 of them in the first real PnR attempt: an undriven
        ``capture_value`` on the TEST_CONTROL data register, the TAP's unused
        instruction latch, optional Wishbone ``cti``/``bte`` on the JTAG bone
        and the loader, undriven stream ``first``/``last``/``replace``, and the
        scan-out insertion point.
        """
        if not STDCELL_LIB.is_file():
            self.skipTest("the IHP standard cell library must be installed")
        report = self.build_dir / "undriven.rpt"
        result = subprocess.run(
            [
                "yosys", "-p",
                f'read_liberty -lib "{STDCELL_LIB}"; '
                "read_verilog -sv sram_bb.v; "
                "read_verilog VexRiscv_Min.v; "
                "read_verilog -sv vexriscv.v; "
                "hierarchy -top vexriscv; proc; "
                f"tee -o {report} check",
            ],
            cwd=self.build_dir, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr[-3000:])
        text = report.read_text(encoding="utf-8")
        undriven = [line for line in text.splitlines()
                    if "has no driver" in line]
        self.assertEqual(undriven, [], "\n".join(undriven))


if __name__ == "__main__":
    unittest.main()
