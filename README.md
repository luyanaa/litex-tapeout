# LiteX Tapeout

Turn LiteX SoC descriptions into Verilog and SDC suitable for an ASIC flow, without modifying the pinned LiteX submodule.

## Baseline

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e deps/litex pytest
python -m pip install git+https://github.com/litex-hub/pythondata-misc-tapcfg.git
python -m pytest tests/test_asic_platform.py
python examples/sim_min_soc.py
```

`examples/sim_min_soc.py` elaborates a CPU-less SoC, builds it with Verilator, and exits through `$finish`.

## ASIC backend

`ASICPlatform` sets `regs_init=False`, preserves explicit reset assignments, writes clock and false-path SDC, and replaces generated `$readmemh` blocks with a memory-init manifest. The `.init` files remain simulation artifacts; loading them into an ASIC ROM or SRAM macro is a separate flow step.

Yosys can run directly:

```sh
python - <<'PY'
from migen import *
from litex_tapeout.build import ASICPlatform

class DUT(Module):
    def __init__(self):
        self.clock_domains.cd_sys = ClockDomain()
        clk = Signal(name="clk")
        self.o = Signal(name="o", reset=1)
        self.comb += self.cd_sys.clk.eq(clk)
        self.sync += self.o.eq(~self.o)

ASICPlatform().build(DUT(), build_dir="build/asic", run=True)
PY
```

This does not claim timing closure, DRC, LVS, or tapeout readiness.
