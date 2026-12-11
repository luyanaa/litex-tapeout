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
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from litex_tapeout.pdk import DEFAULT_PROCESS, pdk_root

ROOT = Path(__file__).resolve().parents[1]
STDCELL_LIB = (pdk_root() / DEFAULT_PROCESS / "libs.ref/sg13cmos5l_stdcell/lib"
               / "sg13cmos5l_stdcell_typ_1p20V_25C.lib")


def _simulatable_icg_model(libraries, build_dir):
    """Write a stdcell model whose clock gate Icarus can simulate.

    The sg13cmos5l Verilog of ``sg13cmos5l_slgcp_1`` leaves its ``delayed_*``
    wires to the specify block (``$setuphold (posedge CLK, ... delayed_CLK,
    ...)``).  Icarus does not implement that idiom, so the internal latch sees
    undriven inputs, ``GCLK`` stays X and the gated domain never clocks -- the
    CPU then hangs in reset before the first fetch.  The three assigns below
    are what the timing block drives in a simulator that supports it; they
    change no logic, and only this cell is touched.
    """
    source = libraries / "sg13cmos5l_stdcell/verilog/sg13cmos5l_stdcell.v"
    text = source.read_text(encoding="utf-8")
    start = text.index("module sg13cmos5l_slgcp_1 (")
    end = text.index("endmodule", start)
    declaration = "\twire delayed_GATE, delayed_SCE, delayed_CLK;\n"
    block = text[start:end]
    if declaration not in block:
        raise AssertionError("sg13cmos5l_slgcp_1 model changed; re-check the "
                             "Icarus workaround")
    block = block.replace(declaration, declaration + (
        "\tassign delayed_GATE = GATE;\n"
        "\tassign delayed_SCE = SCE;\n"
        "\tassign delayed_CLK = CLK;\n"))
    patched = build_dir / "sg13cmos5l_stdcell_icg.v"
    patched.write_text(text[:start] + block + text[end:], encoding="utf-8")
    return patched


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

    def test_raw_cpu_boot_sram_execution_and_posted_store_progress(self):
        if not shutil.which("iverilog") or not shutil.which("vvp"):
            self.skipTest("Icarus Verilog is required")
        libraries = pdk_root() / DEFAULT_PROCESS / "libs.ref"
        sources = [
            libraries / "sg13cmos5l_sram/verilog/RM_IHPSG13_1P_1024x32_c2_bm_bist.v",
            libraries / "sg13cmos5l_sram/verilog/RM_IHPSG13_1P_core_behavioral_bm_bist.v",
            _simulatable_icg_model(libraries, self.build_dir),
            libraries / "sg13cmos5l_stdcell/verilog/sg13cmos5l_udp.v",
        ]
        for path in sources:
            self.assertTrue(path.is_file(), str(path))
        boot = [
            0x100000b7, 0x20000113, 0x00008193, 0x01800213,
            0x00012283, 0x0051a023, 0x00410113, 0x00418193,
            0xfff20213, 0xfe0216e3, 0x00008067,
        ]
        body = [
            0x10000537, 0x10002583, 0x00000613, 0x02000693,
            0x00b60633, 0x00158593, 0xfff68693, 0xfe069ae3,
            0x30c52023, 0x30052703, 0x02e61663, 0x05a00793,
            0x30f500a3, 0x30154803, 0x01079e63, 0xf00008b7,
            0x0008a903, 0x600d09b7, 0x12398993, 0x3f352823,
            0x0000006f, 0xfff00993, 0x3f352823, 0x0000006f,
        ]
        # No readback/fence between the posted signature store and the tight JAL loop.
        self.assertEqual(body[19:21], [0x3f352823, 0x0000006f])
        image = [0x00000013] * 1024
        image[:len(boot)] = boot
        image[64] = 0x12345678
        image[128:128 + len(body)] = body
        (self.build_dir / "firmware.hex").write_text(
            "".join(f"{word:08x}\n" for word in image))
        (self.build_dir / "cpu_tb.v").write_text(r"""
`timescale 1ns/1ps
module tb;
  reg clk = 0, rst = 1, tck = 0, trst_n = 0;
  always #10 clk = ~clk;
  always #50 tck = ~tck;
  vexriscv dut (
    .sys_clk(clk), .sys_rst(rst), .bist_clk(1'b0),
    .jtag_tck(tck), .jtag_tms(1'b1), .jtag_tdi(1'b0), .jtag_trst_n(trst_n),
    .jtag_tdo(), .jtag_tdo_oe(),
    .test_mode(1'b0), .test_reset(1'b0), .mbist_start(1'b0),
    .scan_capture(1'b0), .scan_enable(1'b0), .scan_in(1'b0), .scan_out(),
    .serial_rx(1'b1), .serial_tx(), .serial_loader_rx(1'b1), .serial_loader_tx()
  );
  integer cycles = 0, retired = 0, started = 0;
  integer done_seen = 0, signature_seen = 0, signature_wait = 0;
  integer ibus_rom = 0, ibus_sram = 0, dbus_rom = 0, dbus_sram = 0, dbus_csr = 0;
  integer index;
  reg [31:0] expected_rom [0:1023];
  initial begin
    $readmemh("firmware.hex", expected_rom);
    $readmemh("firmware.hex", dut.u_rom.i_SRAM_1P_behavioral_bm_bist.memory);
    repeat (12) @(negedge clk);
    rst = 0;
    trst_n = 1;
  end
  always @(posedge clk) begin
    if (!rst) begin
      if (dut.ibus_ack && dut.ibus_cyc && dut.ibus_stb) begin
        if ((^dut.ibus_dat_r) === 1'bx) $fatal(1, "Unknown instruction response");
        if (dut.ibus_adr < 1024) ibus_rom = ibus_rom + 1;
        if (dut.ibus_adr >= 30'h04000000 && dut.ibus_adr < 30'h04000400) ibus_sram = ibus_sram + 1;
      end
      if (dut.dbus_ack && dut.dbus_cyc && dut.dbus_stb) begin
        if (!dut.dbus_we && (^dut.dbus_dat_r) === 1'bx) $fatal(1, "Unknown data response");
        if (dut.dbus_adr < 1024) dbus_rom = dbus_rom + 1;
        if (dut.dbus_adr >= 30'h04000000 && dut.dbus_adr < 30'h04000400) dbus_sram = dbus_sram + 1;
        if (dut.dbus_adr >= 30'h3c000000) dbus_csr = dbus_csr + 1;
      end
      if (dut.dbus_we && dut.dbus_cyc && dut.dbus_stb && dut.dbus_adr == 30'h040000fc) begin
        signature_wait = signature_wait + 1;
        if (signature_wait > 32) $fatal(1, "Posted DBus store starved by instruction fetch");
        if (dut.dbus_ack) begin
          if (dut.dbus_dat_w !== 32'h600d0123 || dut.dbus_sel !== 4'hf) $fatal(1, "Bad signature transaction");
          signature_seen = 1;
        end
      end
      if (dut.ibus_err || dut.dbus_err) $fatal(1, "Unexpected CPU bus error");
      if (!done_seen && dut.VexRiscv.writeBack_arbitration_isFiring) begin
        if (!started) begin
          if (dut.VexRiscv.writeBack_PC !== 0) $fatal(1, "Unexpected reset vector");
          started = 1;
        end
        retired = retired + 1;
        if (dut.VexRiscv.writeBack_PC == 32'h10000050) done_seen = 1;
      end
      if (started) cycles = cycles + 1;
    end
  end
  always @(negedge clk) begin
    if (done_seen && signature_seen) begin
      if (dut.u_ram.i_SRAM_1P_behavioral_bm_bist.memory[252] !== 32'h600d0123) $fatal(1, "Bad signature");
      if (dut.u_ram.i_SRAM_1P_behavioral_bm_bist.memory[192] !== 32'h468a5af0) $fatal(1, "Bad arithmetic/byte-store result");
      for (index = 0; index < 24; index = index + 1)
        if (dut.u_ram.i_SRAM_1P_behavioral_bm_bist.memory[index] !== expected_rom[128 + index]) $fatal(1, "CPU code copy mismatch");
      if (!ibus_rom || !ibus_sram || !dbus_rom || !dbus_sram || !dbus_csr) $fatal(1, "Missing access path");
      if (retired != 294) $fatal(1, "Wrong retired instruction count %0d", retired);
      $display("CPU_RAW_PASS cycles=%0d retired=%0d signature_wait=%0d", cycles, retired, signature_wait);
      $finish;
    end
  end
  initial begin
    repeat (20000) @(negedge clk);
    $fatal(1, "CPU simulated-time timeout");
  end
endmodule
""")
        result = subprocess.run(
            ["iverilog", "-g2012", "-DFUNCTIONAL", "-s", "tb", "-o", "cpu.vvp",
             "cpu_tb.v", "vexriscv.v", "VexRiscv_Min.v", *map(str, sources)],
            cwd=self.build_dir, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = subprocess.run(
            ["vvp", "-n", "cpu.vvp"], cwd=self.build_dir,
            text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("CPU_RAW_PASS", result.stdout)
        print(result.stdout.strip())

    def test_the_uart_clock_gate_survives_a_transmit_burst(self):
        """Four back-to-back CSR writes must not let the UART gate close early.

        ``uart_activity`` is level based (``uart.source`` is the *transmit*
        stream: LiteX wires ``tx_fifo.source`` to it and on to ``phy.sink``), so
        the FIFO being non-empty is what holds the gate open; the hold window
        only has to cover the frame the PHY is still shifting afterwards.  This
        test closes that argument with a simulation instead of a comment: the
        firmware writes A/B/C/D into ``uart.rxtx`` without ever polling
        ``txfull``, then spins, while the testbench decodes ``serial_tx`` at the
        nominal 434-cycle bit period (50 MHz / 115200) and checks that

          * all four frames arrive intact and in order,
          * the gate falls only after the last frame has left the PHY, and
          * it does fall, within the 13-bit hold window plus one frame.
        """
        if not shutil.which("iverilog") or not shutil.which("vvp"):
            self.skipTest("Icarus Verilog is required")
        libraries = pdk_root() / DEFAULT_PROCESS / "libs.ref"
        sources = [
            libraries / "sg13cmos5l_sram/verilog/RM_IHPSG13_1P_1024x32_c2_bm_bist.v",
            libraries / "sg13cmos5l_sram/verilog/RM_IHPSG13_1P_core_behavioral_bm_bist.v",
            _simulatable_icg_model(libraries, self.build_dir),
            libraries / "sg13cmos5l_stdcell/verilog/sg13cmos5l_udp.v",
        ]
        for path in sources:
            self.assertTrue(path.is_file(), str(path))
        # Straight-line code in ROM: point x5 at the uart CSR bank (0xf000_2800),
        # write four bytes with a byte store each, read one CSR (the read path
        # through the bridge), spin ~24k cycles (the CPU needs ~12 cycles per
        # loop iteration here), then store a marker in SRAM so the testbench
        # knows the firmware got past the burst.
        program = [
            (0x000, 0xF00032B7),   # lui   x5, 0xf0003
            (0x004, 0x80028293),   # addi  x5, x5, -2048     -> 0xf000_2800
            (0x008, 0x04100313),   # addi  x6, x0, 0x41      'A'
            (0x00C, 0x00628023),   # sb    x6, 0(x5)
            (0x010, 0x04200313),   # addi  x6, x0, 0x42      'B'
            (0x014, 0x00628023),   # sb    x6, 0(x5)
            (0x018, 0x04300313),   # addi  x6, x0, 0x43      'C'
            (0x01C, 0x00628023),   # sb    x6, 0(x5)
            (0x020, 0x04400313),   # addi  x6, x0, 0x44      'D'
            (0x024, 0x00628023),   # sb    x6, 0(x5)
            (0x028, 0x0042A503),   # lw    x10, 4(x5)        CSR read
            (0x02C, 0x000015B7),   # lui   x11, 0x1          4096
            (0x030, 0x80058593),   # addi  x11, x11, -2048   -> 2048 iterations
            (0x034, 0xFFF58593),   # addi  x11, x11, -1
            (0x038, 0xFE059EE3),   # bne   x11, x0, -4        ~25k cycles
            (0x03C, 0x100004B7),   # lui   x9, 0x10000       SRAM
            (0x040, 0x5A500513),   # addi  x10, x0, 0x5a5
            (0x044, 0x00A4A023),   # sw    x10, 0(x9)        drained marker
            (0x048, 0x0000006F),   # jal   x0, 0
        ]
        image = [0x00000013] * 1024
        for address, word in program:
            image[address // 4] = word
        (self.build_dir / "firmware.hex").write_text(
            "".join(f"{word:08x}\n" for word in image))
        (self.build_dir / "uart_tb.v").write_text(r"""
`timescale 1ns/1ps
module tb;
  reg clk = 0, rst = 1, tck = 0, trst_n = 0;
  always #10 clk = ~clk;
  always #50 tck = ~tck;
  wire serial_tx;
  vexriscv dut (
    .sys_clk(clk), .sys_rst(rst), .bist_clk(1'b0),
    .jtag_tck(tck), .jtag_tms(1'b1), .jtag_tdi(1'b0), .jtag_trst_n(trst_n),
    .jtag_tdo(), .jtag_tdo_oe(),
    .test_mode(1'b0), .test_reset(1'b0), .mbist_start(1'b0),
    .scan_capture(1'b0), .scan_enable(1'b0), .scan_in(1'b0), .scan_out(),
    .serial_rx(1'b1), .serial_tx(serial_tx),
    .serial_loader_rx(1'b1), .serial_loader_tx());

  localparam integer BIT   = 434;        // 50 MHz / 115200
  localparam integer HOLD  = 8191;       // 13-bit activity-hold window

  integer cycles = 0, frames = 0, last_frame_end = 0, i;
  integer marker_cycle = -1, gate_fell_cycle = -1;
  reg [7:0] decoded [0:7];
  reg [7:0] rx_byte;
  reg marker_seen = 0;

  initial begin
    $readmemh("firmware.hex", dut.u_rom.i_SRAM_1P_behavioral_bm_bist.memory);
    repeat (12) @(negedge clk);
    rst = 0;
    trst_n = 1;
  end

  always @(posedge clk) begin
    if (!rst) cycles = cycles + 1;
    if (!marker_seen && dut.u_ram.i_SRAM_1P_behavioral_bm_bist.memory[0] === 32'h5a5) begin
      marker_seen = 1;
      marker_cycle = cycles;
    end
    if (marker_seen && gate_fell_cycle < 0 && !dut.uart_gate_enable)
      gate_fell_cycle = cycles;
  end

  // 8N1 receiver: sample mid-bit at the nominal 434-cycle bit period.  A gate
  // that closes inside a frame shows up as a wrong byte or a low stop bit.
  initial begin : uart_monitor
    forever begin
      @(negedge serial_tx);
      repeat (BIT + BIT/2) @(posedge clk);
      for (i = 0; i < 8; i = i + 1) begin
        rx_byte[i] = serial_tx;
        repeat (BIT) @(posedge clk);
      end
      if (serial_tx !== 1'b1) $fatal(1, "UART stop bit low: frame truncated");
      decoded[frames] = rx_byte;
      frames = frames + 1;
      last_frame_end = cycles;
      $display("UART_FRAME %0d byte=%02x cycle=%0d", frames, rx_byte, cycles);
    end
  end

  initial begin
    repeat (90000) @(negedge clk);
    $fatal(1, "timeout: frames=%0d marker=%0d gate_fell=%0d",
           frames, marker_cycle, gate_fell_cycle);
  end

  always @(negedge clk) begin
    if (marker_seen && frames >= 4 && gate_fell_cycle > 0) begin
      if (gate_fell_cycle < last_frame_end)
        $fatal(1, "gate closed at %0d, before the last frame ended at %0d",
               gate_fell_cycle, last_frame_end);
      if (gate_fell_cycle > last_frame_end + HOLD + 2 * BIT)
        $fatal(1, "gate stayed open %0d cycles past the last frame",
               gate_fell_cycle - last_frame_end);
      if (frames != 4) $fatal(1, "expected 4 frames, saw %0d", frames);
      if (decoded[0] !== 8'h41 || decoded[1] !== 8'h42 ||
          decoded[2] !== 8'h43 || decoded[3] !== 8'h44)
        $fatal(1, "bad bytes %02x %02x %02x %02x",
               decoded[0], decoded[1], decoded[2], decoded[3]);
      $display("UART_GATE_PASS frames=%0d last_frame_end=%0d gate_fell=%0d hold=%0d",
               frames, last_frame_end, gate_fell_cycle,
               gate_fell_cycle - last_frame_end);
      $finish;
    end
  end
endmodule
""")
        result = subprocess.run(
            ["iverilog", "-g2012", "-DFUNCTIONAL", "-s", "tb", "-o", "uart.vvp",
             "uart_tb.v", "vexriscv.v", "VexRiscv_Min.v", *map(str, sources)],
            cwd=self.build_dir, text=True, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = subprocess.run(
            ["vvp", "-n", "uart.vvp"], cwd=self.build_dir,
            text=True, capture_output=True, timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("UART_GATE_PASS", result.stdout)
        print(result.stdout.strip())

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

    def test_the_tck_wake_sampler_hold_exception_waives_hold_only(self):
        # TCK is unrelated to sys, and the clock-gate wake sampler samples it
        # through a 2-FF synchroniser: the first stage is a deliberate
        # asynchronous capture, so a hold time against the sys edge is not a
        # protocol requirement (metastability is the second stage's job).  A
        # net-scoped selector would be tighter but does not survive synthesis
        # (the alias wire is merged into the launching net and the net at the
        # register input is renamed), so the exception names the clock pair --
        # and then it must waive hold only, never the setup check.
        self.assertIn(
            "set_false_path -hold -from [get_clocks {tck}] "
            "-to [get_clocks {sys}]\n", self.sdc)
        self.assertNotIn("set_false_path -from [get_clocks {tck}]", self.sdc)
        # The JTAG bone's own crossing and the scan inputs are bist/sys and
        # sys-domain paths; no other pair may be waived.
        self.assertNotIn("set_false_path -hold -from [get_clocks {sys}]", self.sdc)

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
