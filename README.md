# LiteX Tapeout

Turn LiteX SoC descriptions into Verilog and SDC suitable for an ASIC flow, without modifying the pinned LiteX submodule.

## Baseline

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m pip install git+https://github.com/litex-hub/pythondata-misc-tapcfg.git
python -m pytest tests/test_asic_platform.py
python examples/sim_min_soc.py
```

`examples/sim_min_soc.py` elaborates a CPU-less SoC, builds it with Verilator, and exits through `$finish`.

## Dependencies

External sources are pinned git submodules under `deps/` (LiteX, LibreLane,
difetto, LiteSPI, autoMBIST, the bandgap IP).  `deps/DFFRAM` is the standard-cell
RAM/register-file compiler (fork `luyanaa/DFFRAM`, tag `2025.11.10`, commit
`ba52684`): it builds RAM macros from DFF/latch cells and is vendored for the
memory work, but it is **not on any flow path yet** -- the fork has no
SG13CMOS5L platform, and no code here reads it.  The submodule is the first
step; adding the platform and wiring the compiler into `litex_tapeout` is
separate work.  Its intended (small scratchpad / FIFO / repair table) and
explicitly non-mainline uses are recorded in `docs/dffram.md`.

### LiteX local patch (required for the IHP DFT flow)

`deps/litex` carries one intentional, uncommitted working-tree patch:
`patches/litex-jtag-domain.patch` adds the `create_jtag_domain` parameter to
`JTAGPHY`, letting an ASIC TAP that already owns the TCK clock domain reuse it
instead of creating a sibling domain on the same pin.  The IHP scan/JTAG
pipeline depends on it; the sky130 flow does not.  On a fresh clone, apply it
with:

```sh
cd deps/litex && git apply ../../patches/litex-jtag-domain.patch && cd ../..
```

The submodule remote is upstream `enjoy-digital/litex` (read-only for us), so
the patch lives in the parent repo as a file rather than in a fork.  It is
verified to apply cleanly against the pinned commit
`5609dba7e523064f90c58068682a1a79a5aaa3a5`, and
`tests/test_asic_jtag.py` fails loudly if the working tree ever loses it.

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

## ROM lowering (no ROM macro required)

IHP SG13CMOS5L provides SRAM macros but no ROM macro, so a boot ROM is
either **lowered into logic** or served from external SPI flash (LiteSPI
XIP, see below).  A ROM macro stays deferred until a cross-process
migration can supply one; the manifest path below is what that migration
would bind.

`ASICPlatform(memory_init="lower")` rewrites every read-only LiteX
`$readmemh` memory into deterministic lookup logic in the same module:

```verilog
// litex-tapeout lowered ROM: name=rom depth=1024 width=32 sha256=...
function [31:0] rom_rom_read;
    input [9:0] a;
    begin
        case (a)
            10'd0: rom_rom_read = 32'h00000013;
            ...
            default: rom_rom_read = {32{1'bx}};
        endcase
    end
endfunction
```

Every `rom[adr]` read becomes `rom_rom_read(adr)`, the memory array and the
`$readmemh` block disappear, so the image is part of the netlist instead of
an external file.  Memories with a write port are not ROMs: they keep the
manifest path and `legalize_memories()` rejects them without a real SRAM
macro binding.  The generated SDC records the lowered image:
`# rom-lowered name=rom depth=1024 width=32 sha256=...`.

`platform.verify_roms()` proves the three levels agree:

- `ROM_firmware` — the words of the initialization image,
- `ROM_RTL` — the `case` function **extracted from the emitted Verilog** and
  simulated for every address with Icarus Verilog,
- `ROM_netlist` — the same function after Yosys synthesis, proven with a
  single `sat` call over all free address inputs (one SAT instance for the
  whole address space, not one per address).

It returns one report per ROM (`addresses`, `rtl_matches_image`,
`netlist_matches_image`) and raises on the first mismatch, so a truncated or
partially dropped image cannot pass.  `tests/test_rom_lowering.py` includes
negative controls: flipping one word in the emitted RTL is rejected at the
exact address, and feeding a corrupted image makes the SAT proof fail.

## Booting without a ROM macro: SPI-flash XIP and a hardware SRAM loader

There is no ROM macro in IHP SG13G2, so code arrives from outside the die.
`examples/gen_litespi_soc.py` builds a VexRiscv SoC with both mechanisms:

**(A) External SPI flash, memory mapped (LiteSPI XIP).** `LiteSPI` from
litex-hub/litespi (pinned under `deps/litespi`) is instantiated with
`with_mmap=True` and its Wishbone slave is placed at the CPU reset vector, so
instruction fetches read the flash directly:

| Property | Value |
| --- | --- |
| flash part / pads | `GD25Q16` (2 MiB), `READ_1_1_1`, x1 pads |
| region | `0x00000000`, `rx` — the reset vector, no integrated ROM |
| PHY | `LiteSPIPHY(device="generic")`, SDR, `default_divisor=4` (SCK = sys/4) |
| programming | `with_master=True` (LiteSPI register interface, flash CSRs) |
| mmap writes | disabled (`with_mmap_write=False`); program through the master |

The MMAP core keeps chip select asserted across sequential words, and the
whole image is `synth`-clean: `tests/test_litespi_soc.py` checks the mapped
region, the reset vector tie-off, that no `u_rom` or `$readmemh` survives, and
that Yosys keeps the IHP SRAM macro through `synth -top litespi`.

**(B) A hardware SRAM loader over a byte stream.** `WishboneStreamLoader`
(`litex_tapeout/ip/loader.py`) is a Wishbone *classic master* driven by a byte
stream.  In the SoC a dedicated `RS232PHY` (the LiteX UART core that the
standalone LiteUART project wraps) feeds it, so a host can fill the SRAM macro
with no CPU, firmware, or `litex_server`:

```
host -> loader   0xA5 | cmd | adr[3:0] | data[3:0]      (10 bytes, LE)
loader -> host   0x5A | status | [data[3:0]]            (2 or 6 bytes)
cmd = 0x01 WRITE, 0x02 READ     status = 0x06 ACK, 0x15 ERR
adr = word address (driven on bus.adr unchanged)
```

Three properties are deliberate rather than incidental, and each one is covered
by a test in `sim/loader/`:

- **Reply FIFO (`REPLY_FIFO_DEPTH = 8`).**  Replies pass through a synchronous
  FIFO.  Without it, an ACK produced while the host was not sampling was
  silently dropped; with it a host may pipeline frames, and once the FIFO is
  full the loader backpressures the byte stream instead of losing a reply.
- **Frame abort (`flush`).**  A transport window boundary is a frame boundary:
  the SPI front-end pulses `flush` on chip-select assert, so a master that
  aborted a frame mid-way cannot leave the loader waiting for the rest of it.
  An in-flight transaction is cancelled by dropping CYC/STB, which the SRAM
  adapter already treats as a CYC abort (no write, no ACK).
- **No `read_only` lie.**  The loader reports `0x15 ERR` when the slave answers
  with ERR (a write into a read-only region), instead of ACKing a write that
  never happened.

The byte stream has two front-ends: plain stream ports (UART PHY) and
`SPISlaveByteStream`, a mode-0 SPI slave.  For SPI, a chip-select window is
either a *command* window or a *reply* window — it is a reply window only when
a reply byte is already pending at chip-select assert, otherwise the last
falling SCLK edge of a command window would consume a byte the master never
clocks out.

`sim/loader/` runs both front-ends against the official IHP
`RM_IHPSG13_1P_1024x32_c2_bm_bist` model through `WishboneSRAM`, so a pass means
byte framing, Wishbone master, adapter, macro, and read-back all agree:

```
.venv/bin/python sim/loader/run_loader_tb.py            # stream + spi
```

Covered: write/read-back of a word pattern, 30 random transactions against a
dict scoreboard, resynchronisation after line noise, an unknown command that
must not touch the bus, pipelined frames with concurrent reply draining, reply
FIFO backpressure (a full FIFO rejects the next frame instead of dropping an
ACK), a reset in the middle of a frame, and pin-level SPI writes/reads plus
chip-select framing.  Modes that do not apply are marked `skipped`, and the
runner fails on an empty or all-skipped run.

Still open, and the next step for this path: a pin-level XIP *simulation* that
drives `LiteSPINORFlashModel` through the real PHY and checks instruction
fetches word by word (today XIP is verified structurally and by synthesis), and
memory-mapped boot of the loader (a `flush`-free host-side `litex_server`
protocol) so the SRAM image and the XIP image share one transport.

## Fixed analog routes: endpoint set, graph, electrical constraints

The first fixed-route contract described exactly one thing: *one macro ITerm to
one top-level BTerm*.  That is enough for BGP `vref` -> pad and not enough for
anything that follows, because a real analog net is a tree: one reference
source drives several consumers, some of them off-chip through their own
landings.  `litex_tapeout/flow/analog_topology.py` replaces the single-endpoint
model with the three properties that actually characterise the net:

| Aspect | Enforced by |
| --- | --- |
| expected endpoint set | every declared endpoint must be anchored on the graph, every bound macro ITerm must be declared, unbound endpoints are rejected, duplicates are rejected |
| connected metal/via graph | single connected component, no dangling segment ends, no cross-layer contact without a via, no unused via, orthogonality, same-layer T-junctions allowed (branches) |
| electrical constraints | `min_width` per layer, `max_length_um`, `max_resistance_ohm` from an explicit `sheet_resistance_ohm`, `symmetrical_with` + `symmetry_tolerance_um`, `shield` naming a shielded-by contract |

```yaml
routing:
  segments:                       # each an orthogonal polyline on one layer
    - {layer: Metal2, width: 0.20, points: [[10, 10], [20, 10]]}
    - {layer: Metal3, width: 0.20, points: [[20, 10], [20, 20]]}   # branch
    - {layer: Metal2, width: 0.20, points: [[20, 10], [35, 10]]}
  vias:                           # one per layer change, matched by location
    - {name: Via2_s, at: [20, 10]}
  ports:                          # 0..N landings
    vref_pad: {layer: Metal3, rect: [34.8, 9.8, 35.2, 10.2]}
  endpoints:                      # the expected endpoint set
    - {kind: iterm, name: "u_bandgap:vref", layer: Metal2, at: [10, 10]}
    - {kind: iterm, name: "u_adc:vref_in",  layer: Metal3, at: [35, 10]}
    - {kind: bterm, name: vref_pad,         layer: Metal3, at: [35, 10]}
  constraints:
    min_width: {Metal2: 0.20, Metal3: 0.20}
    max_length_um: 100.0
    max_resistance_ohm: 50.0
    sheet_resistance_ohm: {Metal2: 0.10, Metal3: 0.09}
```

The ODB engine (`odb_analog.py`) parses that contract into the model, proves the
graph and the electrical constraints *before* touching the database, then
resolves every endpoint to its actual ITerm/BTerm, encodes one `FIXED` PATH per
branch (a tree is a legal `dbWire`), matches the decoded wire back against the
declared paths, vias and terminals, and proves that all endpoints sit on one
metal component.  The report now carries an `endpoints` list (declared vs actual,
layer, landing point) and an `electrical` block (length, width profile,
estimated resistance) instead of a single `ports.iterm`/`ports.bterm` pair.

Backward compatibility is deliberate: a route without `endpoints` keeps the
historical meaning (the single bound ITerm plus the single declared port), so the
existing BGP contracts and their evidence are unchanged.  A net that binds more
than one macro ITerm must declare `endpoints`; anything else is rejected rather
than silently routed to one of them.

`tests/test_analog_topology.py` covers the model directly (26 cases): the legacy
single-endpoint contract, a source with two consumers plus a landing, and the
negative controls for dangling ends, disconnected graphs, missing vias, unused
vias, non-Manhattan edges, endpoints off their layer or outside their landing,
unbound/duplicate endpoints, width/length/resistance budgets, symmetry and
shield references, and unsupported schema fields.  `tests/test_analog_odb.py`
still proves the encoded, decoded and persisted route against a real OpenDB.

Two things are *not* claimed yet: shielding is validated as a named contract,
not as parallel geometry on an adjacent track, and the branch encoding is proven
by the unit tests rather than by a fan-out test against a real OpenDB.  Both are
the next step, together with the first two-consumer analog IP.

The old `examples/mixed/bandgap_wrapper.v` (with `VDD`/`VSS` tied to
`1'b1`/`1'b0` and `VREF` sampled as a Boolean register) and its
`flow/ihp130/mixed` config are deleted: that wrapper could never produce a
valid reference, so keeping it risked being mistaken for the analog
integration path.  The real path is `examples/gen_ihp_csr.py` plus the BGP
macro and the contracts above.

## Mixed-signal core integration

The default `core` target uses `ihp-sg13cmos5l`: a real LiteX CSR peripheral
plus `bandgap_top u_bandgap` at `(50, 60)` µm, orientation `R0`. Its `AVDD`
and `AVSS` are separate from digital `VDD`/`VSS`; `vref` is an analog output,
not a Boolean sample or a constant. The wrapper preserves the macro and its
actual nets before synthesis with `keep`/`dont_touch` attributes.

```sh
python -m litex_tapeout.flow.harden core
python -m litex_tapeout.flow.harden core --run
# The SG13G2 core remains digital-only.
python -m litex_tapeout.flow.harden core --pdk ihp-sg13g2 --run
```

The CMOS5L run generates `build/ihp130/core_analog/analog-config.json`, then
combines it with `flow/ihp130/config.yaml` and selects `LitexAnalog`. The
overlay supplies real `MACROS`, `PDN_MACRO_CONNECTIONS`, and `ANALOG_CONTRACTS`.
Core runs use unique tags rather than overwriting previous runs. Keep the
repository on `PYTHONPATH` when invoking LibreLane directly so its
`librelane_plugin_litex` plugin is discovered.

`flow/analog/sg13cmos5l-bandgap.json` defines the reusable IP;
`flow/ihp130/core_instances.json` binds its physical instance to actual SoC
nets and explicit fixed routes. The single contract API lives in
`litex_tapeout.ip.macro`:

- `MacroDefinition`: source views, pin interfaces, PDK and measured evidence.
- `MacroInstance`: instance name, placement and every pin-to-net binding.
- `NetContract`: independent electrical type, signal role and implementation
  policies, plus explicit routing geometry where required.
- `EvidenceRecord`: measured/passed/failed/blocked evidence, not an implicit waiver.

Supply domains produce one exact PDN hook per instance/domain in LibreLane's
order: `<instance_regex> <vdd_net> <gnd_net> <vdd_pin> <gnd_pin>`. Views are
grouped once per logical master; Liberty paths are keyed by timing corner.

`LitexAnalog` validates source hashes and physical views before synthesis,
then binds actual OpenDB ITerms after manual macro placement. It writes ODB
and DEF back into LibreLane State, locks macro placement, applies keepout
blockages and protects the bound nets before digital optimization. Guarded
stages check the actual topology before and after mutation; an unexpected
buffer/tie connection or wrong non-null binding is an error, not a repair.
Explicit fixed routes use technology vias and persistent routing obstructions.
The demo uses isolated AVDD/AVSS feeds rather than the digital VDD/VSS grid.
For supplies without a fixed route, the checker requires an actual PDN metal
component connecting the correctly typed top-level terminal to every bound
macro supply pin. Connectivity does not establish EM/IR adequacy.

After OpenRCX, signal-boundary reports retain the full State SPEF and select
the measured analog networks with their units, R/C and actual ODB terminals.
KLayout streams out before Magic in `LitexAnalog`. The stream-out check
compares the merged macro subtree and transformed pin conductors against
actual ODB placements, including nonzero origins. `Litex.CheckAnalogSignoff`
then writes `analog_signoff_report.json`, before the native DRC and LVS
stages. Missing physical proofs stop the flow. A failed device PEX check or
missing characterization is a deferred flow error: LibreLane can still
attempt the native signoff checks, but the run cannot pass. No native
signoff stage is disabled. Each `analog_*_report.json` is in the numbered
directory of its `Litex.*` step under the run directory.

Physical abstracts use hierarchical, polygon-aware, via-connected GDS
geometry. Every LEF port must lie inside its own measured conductor, and
internal geometry must be covered by ports or obstructions. Supplied port
geometry other than unmasked rectangles is rejected rather than ignored.
Integration GDS wraps the original geometry at zero origin under the logical
master; the source GDS and its SHA-256 evidence remain unchanged.

This is an integration experiment, **not tapeout signoff**. The recorded
Bandgap device PEX omits all three schematic `pnpMPA` devices. Generated
interface-only Liberty is not analog characterization. Threshold percentages
are parser conventions, not measured delay, slew or analog performance; no
timing arcs are invented. Boundary routing RC does not replace macro device
PEX, DRC/LVS, pin-access DRC, EM/IR, or analog simulation.

With LibreLane `64ef808`, the pinned Magic 8.3.623 is older than the
SG13CMOS5L deck's required 8.3.657. If the run stops at Magic after writing
the analog reports, the KLayout GDS is an integration artifact, not a
DRC/LVS result. Native signoff requires a compatible PDK/tool pairing.

## VexRiscv RTL2GDS

`examples/gen_vexriscv_soc.py` builds a VexRiscv `minimal` LiteX SoC with UART,
timer, CSR bridge, and two IHP `RM_IHPSG13_1P_1024x32_c2_bm_bist` SRAM macros
(4 KiB ROM and 4 KiB RAM).  No BIOS or Linux image is built; the RISC-V
toolchain and software boot are a later phase.

```sh
python examples/gen_vexriscv_soc.py
python -m litex_tapeout.flow.harden vexriscv --run
```

The second command regenerates the SoC and runs LibreLane with
`flow/ihp130/vexriscv/config.yaml`.  Signoff uses KLayout DRC; Magic streamout
and Magic DRC are disabled because the SRAM GDS has no PR boundary and Magic
sees only the LEF abstract.  `Odb.CheckDesignAntennaProperties` is skipped
because it does not terminate on this macro; antenna repair still runs before
detailed routing.  LVS is reported separately below: the core compares cleanly in Netgen with
the SRAM macro treated as a hard IP.  Current gaps: no BIOS/Linux image, SRAM
contents are not initialized, and the pad cells are not part of chip-level LVS.
The hardened result is an RTL2GDS exercise, not a bootable
Linux-on-LiteX-VexRISCV chip.

## VexRiscv pad ring and IO cells

`flow/ihp130/vexriscv_chip/config.yaml` wraps the VexRiscv core in an
SG13CMOS5L pad ring: four signal IO cells (`clk`, `rst_n`, `uart_rx`,
`uart_tx`), one pad each for `VDD`, `VSS`, `IOVDD`, `IOVSS`, corner cells,
IO fillers, and 70x70 bondpads.  The core is generated by
`examples/gen_vexriscv_soc.py`; the chip flow uses LibreLane Chip flow.

```sh
python -m litex_tapeout.flow.harden vexriscv_chip --run
```

The pad ring result is under
`results/ihp130/vexriscv_chip/gds/chip_top.gds`; KLayout DRC on the seal-ring
GDS reports `0` violations
(`results/ihp130/vexriscv_chip/drc/chip_top.json`).  This uses the same SRAM macros and uninitialized ROM/RAM as the core flow, so
it is still not a bootable Linux image.

LVS is run as an abstract Netgen comparison: KLayout extracts the routed GDS
netlist, then Netgen compares it against the standard-cell CDL with the SRAM
macro ignored as a hard IP.  The current core comparison matches uniquely:
`17030` devices and `17064` nets on both sides.  The report is saved as
`results/ihp130/vexriscv/lvs/core_netgen.rpt`.  A full chip-level LVS that
includes the pad cells is still open; the PDK pad CDL currently has a pin-count
inconsistency and the pad cells are treated as verified hard IP.

## SRAM adapter functional verification

`sim/sram` verifies `litex_tapeout.ip.ihp_sram.WishboneSRAM` functionally
against the **official IHP behavioral model**
(`RM_IHPSG13_1P_1024x32_c2_bm_bist` compiled with `FUNCTIONAL`, from the
pinned PDK) using cocotb + Icarus Verilog, driven by a **synchronous
Wishbone master implemented in RTL** (`harness.WishboneMasterFixture`), not
a Python BFM:

```sh
.venv/bin/python sim/sram/run_sram_tb.py       # three sims, 2000 random txns each
python -m pytest tests/test_sram_functional.py
```

Three sims are built and run:

- `rw` / `ro` — one `WishboneSRAM` (read-write / read-only) behind the master
- `soc` — the master through a real LiteX `wishbone.Decoder` with a read-only
  ROM SRAM at `0x00000000`, a read-write RAM SRAM at `0x10000000`, a CSR-like
  register slave at `0x20000000`, and an error slave for unmapped addresses

Timing contract (checked by the two-phase monitor: signals are sampled at the
falling edge — what the next rising edge and the SRAM actually see — and
registered state is checked after the rising edge): the macro samples a
request at edge E, `ack`/`err` is driven on the bus from edge E+2, and a
synchronous master samples it at edge E+3, so CYC is high for 3 cycles per
transaction.  "2-cycle ACK" in comments always means "2 edges after the
request edge".

Covered behavior: response latency and `A_DOUT` stability; all 16 SEL byte
masks against a freshly restored base value; rapid sequential transactions;
CYC abort (no ACK/ERR); STB dropped while CYC stays high (no ACK/ERR, so a
deselected slave cannot disturb another slave through the decoder's ACK/ERR
OR); read-only writes terminated with ERR and content unchanged; word-address
wrap modulo 1024; reset (no macro access, no response during or after it);
decoder byte-address mapping (`RAM_BASE`, `+4`, `+4092`, `+4096` outside the
region, ROM, CSR); and random traffic with random SEL, aborts, and reset
pulses.  The scoreboard keeps a per-word known-bit mask, so a word that was
only partially written must return X on the untouched bits.

The adapter contract is: one outstanding transaction; `bus.adr` is a 30-bit
word address (`address_width=32` selects a 32-bit byte space with
`addressing="word"`); ACK/ERR are gated by `response_valid = ack & cyc & stb
(& ~rst)` because a LiteX `wishbone.Decoder` ORs the ACK/ERR of all slaves;
if the master drops CYC before the response the transaction completes
silently; `rst` (wired to `sys_rst` in `examples/gen_vexriscv_soc.py`) clears
the bridge and blocks macro access; `read_only` instances never assert
`A_WEN` and answer writes with ERR (the SoC ROM region is also declared
`rx`).  BIST pins are elaboration-time constants tied to 0 (`A_BIST_EN=0`
selects the normal port) and `A_DLY` is tied to 1 as the PDK datasheet
mandates.  A write whose request edge was already sampled still lands in the
macro even if the master aborts afterwards; the scoreboard models this.

Test results are parsed from the JUnit `testcase` elements (not summary
attributes), a run with zero testcases is an error, and tests that do not
apply to a mode are marked skipped rather than passed.
