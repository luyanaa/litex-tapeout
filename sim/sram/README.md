# SRAM adapter functional verification (`sim/sram`)

Functional testbench for `litex_tapeout/ip/ihp_sram.py` (`WishboneSRAM`)
against the **official IHP behavioral SRAM model**
(`RM_IHPSG13_1P_1024x32_c2_bm_bist` compiled with `FUNCTIONAL`, taken from
the pinned PDK under `~/.ciel/.../sg13cmos5l_sram/verilog/`).

- `harness.py` elaborates `WishboneSRAM` into a flat `sram_harness` Verilog
  module with plain Wishbone ports (`cyc/stb/we/adr/dat_w/sel/ack/err/dat_r`,
  `sys_clk`, `sys_rst`).  `A_DLY` is tied to 1 and all BIST pins to 0, as the
  PDK datasheet requires (`A_BIST_EN=0` selects the normal port).
- `test_wishbone_sram.py` is the cocotb test module: a Wishbone BFM plus a
  scoreboard (reference memory + expected-response queue + protocol monitor).
- `run_sram_tb.py` builds and runs both modes (read-write and read-only)
  with Icarus Verilog.

Run (from the repo root, inside the project venv):

```sh
.venv/bin/python sim/sram/run_sram_tb.py                  # rw + ro, 2000 random txns each
.venv/bin/python sim/sram/run_sram_tb.py --mode ro --random 500
python -m pytest tests/test_sram_functional.py            # same, via pytest
```

Covered behavior (see the risk list in the test module docstring): 2-cycle
response latency with stable `A_DOUT` at ACK, all 16 SEL byte-write masks,
back-to-back transactions, CYC abort (no response), read-only writes
terminated with ERR, word-address wrap modulo 1024, reset (no macro access,
no spurious ACK/ERR), and random Wishbone traffic with aborts and reset
pulses.  Note: a write whose request edge was already sampled still lands
in the macro even if the master aborts afterwards — that is inherent to
the synchronous macro and is modeled by the scoreboard.
