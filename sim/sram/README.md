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
- `run_sram_tb.py` builds and runs the sims with Icarus Verilog:

  | `--only` | harness | test module | what it covers |
  |---|---|---|---|
  | `rw` | `sram_harness` | `test_wishbone_sram.py` | the functional port, random traffic |
  | `ro` | `sram_harness` (read-only) | `test_wishbone_sram.py` | write attempts terminated with ERR |
  | `soc` | `soc_harness` | `test_wishbone_decoder.py` | a real LiteX `wishbone.Decoder` |
  | `bist` | `bist_harness` | `test_sram_bist.py` | the macro's own `A_BIST_*` port |
  | `mbist` | `mbist_harness` | `test_sram_mbist.py` | the RTL March C- controller |
  | `mbist_csr` | `mbist_csr_harness` | `test_sram_mbist_csr.py` | the same through the CSR bank, with the engine on a second clock |

Run (from the repo root, inside the project venv):

```sh
.venv/bin/python sim/sram/run_sram_tb.py                  # every sim above
.venv/bin/python sim/sram/run_sram_tb.py --only mbist_csr  # just the CSR + two-clock one
.venv/bin/python sim/sram/run_sram_tb.py --only rw --random 500
python -m pytest tests/test_sram_functional.py            # same, via pytest
```

`mbist_csr` is the only one with two clock domains: `sys_clk` (10 ns) carries the
CSR bank, the Wishbone master and the macro's functional port, `bist_clk` (37 ns)
carries the March engine and `A_BIST_CLK`.  The periods are deliberately not an
integer ratio, and the start comes through the CSR write path (`wr_stb`/`wr_data`)
rather than by forcing the register, so "software can start MBIST" is exercised.

Covered behavior (see the risk list in the test module docstring): 2-cycle
response latency with stable `A_DOUT` at ACK, all 16 SEL byte-write masks,
back-to-back transactions, CYC abort (no response), read-only writes
terminated with ERR, word-address wrap modulo 1024, reset (no macro access,
no spurious ACK/ERR), and random Wishbone traffic with aborts and reset
pulses.  Note: a write whose request edge was already sampled still lands
in the macro even if the master aborts afterwards — that is inherent to
the synchronous macro and is modeled by the scoreboard.
