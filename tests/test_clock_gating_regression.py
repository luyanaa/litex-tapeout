"""Regression matrix for the two sg13cmos5l_slgcp_1 gates.

The gate is only worth its area if every way of waking it is proven, so this
file walks the rows of the acceptance table that the RTL can answer:

* the receiver wakes a closed gate without losing the first byte, and the bytes
  it already stored survive the gate closing again before the CPU reads them;
* the first CSR access to a gated bank after a long idle is not lost;
* ``SCE`` (the scan bypass) clocks the gated domain with ``GATE`` low, which is
  what makes shift and capture independent of the functional enable;
* the reset pad opens the gate while it is asserted, so a gated domain can
  release a synchronous reset;
* a TCK edge wakes the gated test logic and the hold window closes it again.

What is *not* here, and why:

* ``GATE``/``SCE`` setup and hold live in the routed design, not in the RTL;
  :func:`test_the_recorded_gate_checks_are_met_at_the_slow_corner` reads the
  numbers a post-route query wrote to ``docs/ppa/gating_sta.json`` (recipe:
  ``sim/physical/gating_check.py``).
* MBIST timeout recovery is a ``MbistCSR`` property on the sys/bist boundary and
  is covered by ``tests/test_mbist_clock_domain.py`` and
  ``tests/test_vexriscv_mbist_soc.py``.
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

from test_vexriscv_dft_soc import _simulatable_icg_model

ROOT = Path(__file__).resolve().parents[1]
BIT_CYCLES = 434          # 50 MHz / 115200
HOLD_CYCLES = 8191        # 13-bit ActivityHold


class ClockGatingRegressionTest(unittest.TestCase):
    """Build one SoC image and drive it through the wake-up sources."""

    @classmethod
    def setUpClass(cls):
        cls._temporary = tempfile.TemporaryDirectory()
        cls.build_dir = Path(cls._temporary.name) / "vexriscv_icg"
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

    @classmethod
    def tearDownClass(cls):
        cls._temporary.cleanup()

    # ---- harness ---------------------------------------------------------

    def _sources(self):
        libraries = pdk_root() / DEFAULT_PROCESS / "libs.ref"
        sources = [
            libraries / "sg13cmos5l_sram/verilog/RM_IHPSG13_1P_1024x32_c2_bm_bist.v",
            libraries / "sg13cmos5l_sram/verilog/RM_IHPSG13_1P_core_behavioral_bm_bist.v",
            _simulatable_icg_model(libraries, self.build_dir),
            libraries / "sg13cmos5l_stdcell/verilog/sg13cmos5l_udp.v",
        ]
        for path in sources:
            self.assertTrue(path.is_file(), str(path))
        return sources

    def _run(self, name, testbench, program, timeout=300):
        """Compile one testbench against the generated SoC and run it."""

        if not shutil.which("iverilog") or not shutil.which("vvp"):
            self.skipTest("Icarus Verilog is required")
        image = [0x00000013] * 1024
        for address, word in program:
            image[address // 4] = word
        (self.build_dir / "firmware.hex").write_text(
            "".join(f"{word:08x}\n" for word in image), encoding="utf-8")
        (self.build_dir / f"{name}_tb.v").write_text(testbench, encoding="utf-8")
        result = subprocess.run(
            ["iverilog", "-g2012", "-DFUNCTIONAL", "-s", "tb",
             "-o", f"{name}.vvp", f"{name}_tb.v", "vexriscv.v", "VexRiscv_Min.v",
             *map(str, self._sources())],
            cwd=self.build_dir, text=True, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = subprocess.run(
            ["vvp", "-n", f"{name}.vvp"], cwd=self.build_dir,
            text=True, capture_output=True, timeout=timeout)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        print(result.stdout.strip())
        return result.stdout

    @staticmethod
    def _tb(head, body):
        top = r"""
`timescale 1ns/1ps
module tb;
  reg clk = 0, rst = 1, tck = 0, trst_n = 0;
  always #10 clk = ~clk;
  // TCK is driven from the test, not a free-running clock: the JTAG row of the
  // matrix is exactly "does a *burst* of TCK edges wake the gate".
  wire serial_tx;
  vexriscv dut (
    .sys_clk(clk), .sys_rst(rst), .bist_clk(1'b0),
    .jtag_tck(tck), .jtag_tms(1'b1), .jtag_tdi(1'b0), .jtag_trst_n(trst_n),
    .jtag_tdo(), .jtag_tdo_oe(),
    .test_mode(%(test_mode)s), .test_reset(1'b0), .mbist_start(%(mbist_start)s),
    .scan_capture(1'b0), .scan_enable(1'b0), .scan_in(1'b0), .scan_out(),
    .serial_rx(serial_rx), .serial_tx(serial_tx),
    .serial_loader_rx(1'b1), .serial_loader_tx());
  integer cycles = 0;
  reg serial_rx = 1'b1;
  initial begin
    $readmemh("firmware.hex", dut.u_rom.i_SRAM_1P_behavioral_bm_bist.memory);
    repeat (%(reset_cycles)d) @(negedge clk);
    rst = 0;
    trst_n = 1;
  end
  always @(posedge clk) if (!rst) cycles = cycles + 1;
""" % head + body.replace("%(bit)d", str(BIT_CYCLES)) + "\nendmodule\n"
        return top

    # ---- the receiver wakes a closed gate --------------------------------

    def test_the_first_received_byte_survives_a_closed_gate(self):
        """Two bytes arrive while the gate is shut; both come back intact.

        The wake path is ``~uart_rx_sync`` -- a synchroniser on the *ungated*
        system clock, so it sees the start bit while the PHY's own clock is
        stopped.  The bytes are then stored by the gated PHY, the gate closes
        again when the line goes idle, and the CPU reads them out afterwards:
        a receive FIFO that loses state across a gate closure fails here.
        """
        program = [
            (0x000, 0xF00032B7),   # lui   x5, 0xf0003     -> uart base-2048
            (0x004, 0x80028293),   # addi  x5, x5, -2048   -> 0xf000_2800
            (0x008, 0x100004B7),   # lui   x9, 0x10000     -> SRAM
            (0x00C, 0x00200393),   # addi  x7, x0, 2       ev_pending.rx
            (0x010, 0x000015B7),   # lui   x11, 0x1
            (0x014, 0x80058593),   # addi  x11, x11, -2048
            (0x018, 0xFFF58593),   # addi  x11, x11, -1
            (0x01C, 0xFE059EE3),   # bne   x11, x0, -4     spin ~24k cycles
            (0x020, 0x0082A503),   # lw    x10, 8(x5)      rxempty
            (0x024, 0xFE051EE3),   # bne   x10, x0, -4     poll first byte
            (0x028, 0x0002A603),   # lw    x12, 0(x5)      rxtx
            (0x02C, 0x00C4A023),   # sw    x12, 0(x9)
            (0x030, 0x0072A823),   # sw    x7, 0x10(x5)    ev_pending clear: pops
            (0x034, 0x0082A503),   # lw    x10, 8(x5)      rxempty
            (0x038, 0xFE051EE3),   # bne   x10, x0, -4     poll second byte
            (0x03C, 0x0002A603),   # lw    x12, 0(x5)
            (0x040, 0x00C4A223),   # sw    x12, 4(x9)
            (0x044, 0x0072A823),   # sw    x7, 0x10(x5)    pop the second byte
            (0x048, 0x5A500513),   # addi  x10, x0, 0x5a5
            (0x04C, 0x00A4A423),   # sw    x10, 8(x9)      done marker
            (0x050, 0x0000006F),   # jal   x0, 0
        ]
        head = {"test_mode": "1'b0", "mbist_start": "1'b0", "reset_cycles": 12}
        body = r"""
  integer gate_closed_at = -1, gate_opened_at = -1, start_at = -1;
  integer i, idle_seen = 0;
  reg [7:0] sent [0:1];

  task send_byte(input [7:0] value);
    begin
      if (start_at < 0) start_at = cycles;   // the wake we care about
      serial_rx = 1'b0;                  // start bit
      repeat (%(bit)d) @(posedge clk);
      for (i = 0; i < 8; i = i + 1) begin
        serial_rx = value[i];
        repeat (%(bit)d) @(posedge clk);
      end
      serial_rx = 1'b1;                  // stop bit
      repeat (%(bit)d) @(posedge clk);
    end
  endtask

  initial begin
    sent[0] = 8'h41; sent[1] = 8'h42;
    // The gate shuts a cycle or two after reset: nothing in the UART is active.
    // The hold counter reloads once while the PHY comes out of reset, so wait
    // for the full window to expire rather than for a fixed short delay.
    repeat (12000) @(posedge clk);
    if (dut.uart_gate_enable !== 1'b0)
      $fatal(1, "uart gate did not close after reset");
    gate_closed_at = cycles;
    repeat (200) @(posedge clk);
    send_byte(sent[0]);
    repeat (2 * %(bit)d) @(posedge clk);   // two idle bit times between frames
    send_byte(sent[1]);
    repeat (30000) @(posedge clk);
    $fatal(1, "timeout: marker missing (bytes %02x %02x)",
           dut.u_ram.i_SRAM_1P_behavioral_bm_bist.memory[0],
           dut.u_ram.i_SRAM_1P_behavioral_bm_bist.memory[1]);
  end

  // The gate has to open on the start bit, through the ungated synchroniser.
  always @(posedge clk) begin
    if (start_at >= 0 && gate_opened_at < 0 && dut.uart_gate_enable)
      gate_opened_at = cycles;
    if (!rst && gate_closed_at >= 0 && start_at >= 0 && cycles == start_at &&
        dut.uart_rx_sync !== 1'b1)
      $display("UART_RX_WAKE_EDGE cycle=%0d", cycles);
  end

  always @(negedge clk) begin
    if (dut.u_ram.i_SRAM_1P_behavioral_bm_bist.memory[2] === 32'h5a5) begin
      if (dut.u_ram.i_SRAM_1P_behavioral_bm_bist.memory[0] !== 32'h41 ||
          dut.u_ram.i_SRAM_1P_behavioral_bm_bist.memory[1] !== 32'h42)
        $fatal(1, "received bytes were %02x %02x, expected 41 42",
               dut.u_ram.i_SRAM_1P_behavioral_bm_bist.memory[0],
               dut.u_ram.i_SRAM_1P_behavioral_bm_bist.memory[1]);
      if (gate_opened_at < 0) $fatal(1, "the gate never reopened for the frame");
      if (gate_opened_at - start_at > 16)
        $fatal(1, "gate took %0d cycles to open after the start bit",
               gate_opened_at - start_at);
      $display("UART_RX_WAKE_PASS closed=%0d start=%0d open=%0d delay=%0d",
               gate_closed_at, start_at, gate_opened_at,
               gate_opened_at - start_at);
      $finish;
    end
  end
"""
        self._run("rx_wake", self._tb(head, body), program)

    # ---- the first gated CSR access after idle ---------------------------

    def test_the_first_gated_csr_write_after_idle_is_not_lost(self):
        """``uart.ev_enable`` written once, long after the gate closed.

        A write to a gated bank has to open that bank's gate in the same bus
        transaction; if the enable only arrives after the write strobe, the
        register keeps its reset value and the read-back disagrees.
        """
        program = [
            (0x000, 0xF00032B7),   # lui   x5, 0xf0003
            (0x004, 0x80028293),   # addi  x5, x5, -2048
            (0x008, 0x100004B7),   # lui   x9, 0x10000
            (0x00C, 0x000015B7),   # lui   x11, 0x1
            (0x010, 0x80058593),   # addi  x11, x11, -2048
            (0x014, 0xFFF58593),   # addi  x11, x11, -1
            (0x018, 0xFE059EE3),   # bne   x11, x0, -4     spin ~24k cycles
            (0x01C, 0x00300313),   # addi  x6, x0, 3       ev_enable = rx|tx
            (0x020, 0x0062AA23),   # sw    x6, 0x14(x5)    first touch after idle
            (0x024, 0x0142A603),   # lw    x12, 0x14(x5)   read back
            (0x028, 0x00C4A023),   # sw    x12, 0(x9)
            (0x02C, 0x5A500513),   # addi  x10, x0, 0x5a5
            (0x030, 0x00A4A223),   # sw    x10, 4(x9)      done marker
            (0x034, 0x0000006F),   # jal   x0, 0
        ]
        head = {"test_mode": "1'b0", "mbist_start": "1'b0", "reset_cycles": 12}
        body = r"""
  integer closed_at = -1, wrote_at = -1;
  initial begin
    repeat (12000) @(posedge clk);   // the reset wake has to expire first
    if (dut.uart_gate_enable !== 1'b0) $fatal(1, "gate did not close");
    closed_at = cycles;
    repeat (60000) @(posedge clk);
    $fatal(1, "timeout: marker missing, ev_enable=%0d", 
           dut.u_ram.i_SRAM_1P_behavioral_bm_bist.memory[0]);
  end

  always @(negedge clk) begin
    if (dut.u_ram.i_SRAM_1P_behavioral_bm_bist.memory[1] === 32'h5a5) begin
      if (dut.u_ram.i_SRAM_1P_behavioral_bm_bist.memory[0] !== 3)
        $fatal(1, "first gated CSR write after idle read back %0d",
               dut.u_ram.i_SRAM_1P_behavioral_bm_bist.memory[0]);
      $display("CSR_WAKE_PASS closed=%0d readback=%0d", closed_at,
               dut.u_ram.i_SRAM_1P_behavioral_bm_bist.memory[0]);
      $finish;
    end
  end
"""
        # A write to 0x14 must be the first CSR traffic after the spin.  The
        # store encoding depends on x6/x12 being free; both are unused here.
        self._run("csr_wake", self._tb(head, body), program)

    # ---- the scan bypass -------------------------------------------------

    def test_the_scan_bypass_clocks_the_gated_domain_with_the_enable_low(self):
        """``SCE`` high and ``GATE`` low must still produce a clock.

        That is the whole scan contract: shift and capture cannot depend on the
        functional enable, and the two gates sit on two different enables, so
        both are counted here.  ``test_mode`` drives ``SCE`` for both cells.
        """
        program = [(0x000, 0x0000006F)]        # jal x0, 0
        head = {"test_mode": "1'b1", "mbist_start": "1'b0", "reset_cycles": 12}
        body = r"""
  // The gated clocks are counted on their own edges: sampling them from the
  // sys_clk edge they are derived from would alias to a constant.
  integer dft_edges = 0, uart_edges = 0, gate_high = 0;
  reg measuring = 0;
  always @(posedge dut.icg_uart_gclk) if (measuring) uart_edges = uart_edges + 1;
  always @(posedge dut.dft_clk) if (measuring) dft_edges = dft_edges + 1;

  initial begin
    repeat (20000) @(posedge clk);      // past the hold window
    if (dut.uart_gate_enable !== 1'b0)
      $fatal(1, "uart gate should be shut with test_mode as the only activity");
    measuring = 1;
    repeat (1000) begin
      @(posedge clk);
      if (dut.uart_gate_enable) gate_high = gate_high + 1;
    end
    measuring = 0;
    if (uart_edges < 900)
      $fatal(1, "uart gated clock produced %0d edges with GATE low", uart_edges);
    if (dft_edges < 900)
      $fatal(1, "dft gated clock produced %0d edges with GATE low", dft_edges);
    if (gate_high != 0)
      $fatal(1, "the uart enable was high for %0d of 1000 cycles", gate_high);
    $display("SCAN_BYPASS_PASS uart_edges=%0d dft_edges=%0d gate_high=%0d",
             uart_edges, dft_edges, gate_high);
    $finish;
  end
"""
        self._run("scan_bypass", self._tb(head, body), program)

    # ---- reset -----------------------------------------------------------

    def test_the_reset_pad_opens_the_gate_and_the_domain_boots_after_it(self):
        """A gated domain cannot leave reset without an edge.

        The enable is ``active | rst``, so the gate is open for as long as the
        reset pad is asserted.  This asserts reset *while the gate is shut* and
        then checks that the CPU boots and reaches SRAM afterwards.
        """
        program = [
            (0x000, 0x100004B7),   # lui   x9, 0x10000
            (0x004, 0x5A500513),   # addi  x10, x0, 0x5a5
            (0x008, 0x00A4A023),   # sw    x10, 0(x9)
            (0x00C, 0x0000006F),   # jal   x0, 0
        ]
        head = {"test_mode": "1'b0", "mbist_start": "1'b0", "reset_cycles": 12}
        body = r"""
  integer resumed = 0;
  initial begin
    repeat (12000) @(posedge clk);         // gate is shut by now
    if (dut.uart_gate_enable !== 1'b0) $fatal(1, "gate did not close");
    rst = 1;
    repeat (4) @(posedge clk);
    if (dut.uart_gate_enable !== 1'b1)
      $fatal(1, "reset did not open the gate");
    if (dut.uart_activity_hold_active !== 1'b0)
      $fatal(1, "the gate opened on activity instead of on reset");
    repeat (8) @(posedge clk);
    rst = 0;
    repeat (20000) @(posedge clk);
    $fatal(1, "CPU never reached SRAM after a gated reset");
  end

  always @(negedge clk) begin
    if (dut.u_ram.i_SRAM_1P_behavioral_bm_bist.memory[0] === 32'h5a5 && !resumed) begin
      resumed = 1;
      $display("RESET_WAKE_PASS");
      $finish;
    end
  end
"""
        self._run("reset_wake", self._tb(head, body), program)

    # ---- JTAG ------------------------------------------------------------

    def test_a_tck_edge_wakes_the_gated_test_logic(self):
        """JTAGBone runs in functional mode, so TCK -- not test mode -- wakes it.

        TCK is unrelated to the system clock: the wake is taken from the
        ``tck_sync ^ tck_prev`` edge detector, and the hold window has to close
        the gate again once TCK stops.
        """
        program = [(0x000, 0x0000006F)]
        head = {"test_mode": "1'b0", "mbist_start": "1'b0", "reset_cycles": 12}
        body = r"""
  integer woke_at = -1, quiet_at = -1;
  reg watching = 0;
  initial begin
    repeat (20000) @(posedge clk);
    if (dut.dft_gate_enable !== 1'b0) $fatal(1, "dft gate did not close");
    watching = 1;                        // from here the gate starts shut
    repeat (40) begin
      tck = 1; #50; tck = 0; #50;        // 40 TCK periods = 200 sys cycles
    end
    #4000;
    if (woke_at < 0) $fatal(1, "a TCK burst did not wake the dft gate");
    if (dut.dft_gate_enable !== 1'b1)
      $fatal(1, "the hold window did not keep the gate open after the burst");
    repeat (20000) @(posedge clk);
    if (quiet_at < 0) $fatal(1, "the dft gate never closed after TCK stopped");
    if (quiet_at - woke_at < 8000 || quiet_at - woke_at > 8400)
      $fatal(1, "the gate stayed open %0d cycles, expected the 8191-cycle hold",
             quiet_at - woke_at);
    $display("JTAG_WAKE_PASS woke=%0d quiet=%0d open=%0d",
             woke_at, quiet_at, quiet_at - woke_at);
    $finish;
  end

  always @(posedge clk) begin
    if (watching && woke_at < 0 && dut.dft_gate_enable) woke_at = cycles;
    if (watching && woke_at >= 0 && quiet_at < 0 && !dut.dft_gate_enable)
      quiet_at = cycles;
  end
"""
        self._run("jtag_wake", self._tb(head, body), program)

    # ---- the recorded post-route checks ----------------------------------

    def test_the_recorded_gate_checks_are_met_at_the_slow_corner(self):
        """Read back the post-route GATE setup/hold query.

        The flow's own ``max.rpt``/``min.rpt`` print one gating endpoint and cut
        the second at the report boundary, so the numbers come from
        ``sim/physical/gating_check.py``, which queries both gates directly on
        the routed database plus its SPEF.
        """
        record = ROOT / "docs/ppa/gating_sta.json"
        self.assertTrue(record.is_file(), "run sim/physical/gating_check.py")
        data = json.loads(record.read_text(encoding="utf-8"))
        slow = data["corners"]["nom_slow_1p08V_125C"]
        for gate in ("sg13cmos5l_slgcp_1", "sg13cmos5l_slgcp_1_1"):
            checks = slow[gate]
            self.assertEqual(checks["setup"]["status"], "MET", gate)
            self.assertEqual(checks["hold"]["status"], "MET", gate)
            self.assertGreater(checks["setup"]["slack"], 10.0, gate)
            self.assertGreater(checks["hold"]["slack"], 1.0, gate)
        # SCE has no check because its driver is a pad without an input delay;
        # the query records that instead of inventing a number.
        self.assertEqual(slow["sg13cmos5l_slgcp_1"]["sce"], "not analysed")
        self.assertEqual(data["library"]["gate_arcs"], "setup+hold")
        self.assertEqual(data["library"]["sce_arcs"], "setup+hold")

    def test_the_library_declares_the_gate_and_bypass_arcs(self):
        """The checks above only mean something if the arcs exist in the cell.

        ``clock_gate_enable_pin``/``clock_gate_test_pin`` are what make OpenSTA
        treat the pins as gating checks rather than plain data.
        """
        library = (pdk_root() / DEFAULT_PROCESS / "libs.ref/sg13cmos5l_stdcell"
                   / "lib" / "sg13cmos5l_stdcell_slow_1p08V_125C.lib")
        text = library.read_text(encoding="utf-8")
        start = text.index("cell (sg13cmos5l_slgcp_1)")
        block = text[start:text.index("\n  cell (", start)]
        self.assertIn("clock_gate_enable_pin", block)
        self.assertIn("clock_gate_test_pin", block)
        # one arc for GATE and one for SCE, in both directions
        self.assertEqual(block.count("timing_type : setup_rising"), 2)
        self.assertEqual(block.count("timing_type : hold_rising"), 2)
        # the pulse width limit is indexed by the GATE slew, not a constant
        self.assertIn("timing_type : min_pulse_width", block)


if __name__ == "__main__":
    unittest.main()
