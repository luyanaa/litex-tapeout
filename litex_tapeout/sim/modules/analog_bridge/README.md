# analog_bridge — LiteX simulation module

A normal LiteX simulation module (`struct ext_module_s`) that connects the
analog/digital boundary to the Verilator loop.

## What it does, and what it does not

Within one RTL run it

- samples every `d2a` pad on each tick and appends a timestamped event to a
  JSONL trace,
- applies a previously solved `a2d` response timeline through each pin's
  threshold and hysteresis, and drives the pad.

It does **not** embed a circuit solver. The iteration is:

```text
RTL run (this module)          -> bridge.jsonl  (what the RTL did to the boundary)
cosim/replay (ngspice slave)   -> response.txt  (what the analog side did back)
RTL run with response.txt      -> converged or not, checked by the flow
```

Pausing a solver mid-transient (`ngSpice_Init_Sync`, `ngSpice_SetBkpt`, an
event-driven exchange) is a separate backend; the C module above is the sampled
coupling and does not claim otherwise.

## Registration

```python
from litex_tapeout.sim.litex_bridge import add_analog_bridge, build_options

add_analog_bridge(sim_config, contract="build/ams/contract.json",
                  netlist="build/ams/analog_top.spice",
                  trace="build/ams/bridge.jsonl",
                  response="build/ams/response.txt",
                  pins=[
                      {"name": "en",  "pad": "en",  "direction": "d2a", "v_high": 1.2},
                      {"name": "cmp", "pad": "cmp", "direction": "a2d",
                       "threshold": 0.6, "hysteresis": 0.05},
                  ])
builder.build(run=True, sim_config=sim_config, **build_options())
```

`build_options()` supplies `extra_mods` / `extra_mods_path`, so the module is
built by LiteX's own `modules/rules.mak` and dlopen()ed from `./modules/`.

## Args

| key | meaning |
|---|---|
| `contract` | required; the boundary contract this session implements (must exist) |
| `netlist` | optional; must exist when given |
| `trace` | required; JSONL event trace, one record per change plus a summary |
| `response` | optional; a2d timeline, `<time_s> <volts>` per line |
| `pins[]` | `name`, `pad`, `direction` (`d2a`/`a2d`), `v_low`, `v_high`, `threshold`, `hysteresis` |

## Failure behaviour

A missing contract or netlist, an unresolvable pad, a malformed or empty
response, or a `d2a`/`a2d` pin without its required fields make `new_sess`,
`add_pads` or `tick` return `RC_ERROR`/`RC_INVARG`. The module never simulates a
silently ideal boundary.
