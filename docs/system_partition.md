# System partition layer: one LiteX SoC, several physical targets

Status: design record for the FPGA+ASIC direction.  Phase 1 (PDK providers) is
implemented; the LiteChipLink wire format, CRC and packet layer are implemented
and tested; the packet engines and the partition layer itself are next.  Nothing
here changes the current ASIC-only flow, which still builds from
`examples/gen_vexriscv_soc.py`.

## 1. Layer responsibilities

| Layer | Owns | Does not own |
|---|---|---|
| LiteX | SoC topology, IP integration, bus, CSR, IRQ, software description | physical layout, manufacturing sign-off |
| litex-tapeout | ASIC specialisation, IP macros, system partition, cross-chip contracts | replacing a full CPU generator |
| LibreLane | ASIC synthesis, P&R, CTS, STA, physical checks | FPGA resource mapping |
| Difetto | scan, ATPG, digital DFT verification | functional SoC design |
| CPU generator | pipeline, cache, MMU, ISA | system peripherals |
| FPGA flow | physical implementation of the chipset | ASIC manufacturing test |

The boundary of LiteX is the system RTL and the implementation intent, not the
chip edge: a SoC split over two dies keeps one memory map, one interrupt map,
one CSR ABI and one device tree.

## 2. Target assignment

| LiteX function | ASIC | FPGA chipset |
|---|---|---|
| CPU integration | kept | not needed |
| Memory map | local decode | remote decode |
| Wishbone / AXI | trimmed | full |
| CSR bridge | few local CSRs | most CSRs |
| IRQ | local receive, timer | peripheral aggregation |
| UART | minimal debug, optional | full console |
| JTAGBone | local debug | system debug, optional |
| LiteSPI | optional | kept |
| LiteDRAM / LiteSDCard | not needed | kept |
| LiteEth | not needed | optional |
| DMA | not needed by default | kept |
| LiteScope | few trace endpoints | full analyser |
| DFT / MBIST | kept | test control only |

Two measured facts from the current ASIC work drive this table: UART+JTAG+loader
cost about 0.116 mm² of standard cells (23.5 % of the cell area), and the shared
Wishbone interconnect is the slowest sys-domain structure.  A CPU-ASIC profile
buys those back by specialisation, not by keeping every default LiteX facility.

## 3. LiteChipLink

Do not put Wishbone on the pins.  A Wishbone cycle is unbounded in time and
level based, so a package crossing turns "how long may a slave stall?" into a
protocol question.  The link is packetized instead, over a plain word stream:
8-bit SDR, 16-bit SDR, DDR or a serialiser later all carry the same packets, so
the CPU and the CSR ABI never notice the physical layer changing.

Format V2 (implemented, with engines and a two-port testbench):

| Feature | V2 |
|---|---|
| MMIO read / write | yes |
| byte enables | yes, carried in the request header |
| burst | the format carries a beat count; V2 hardware moves one beat per packet |
| 32/64-bit data | 32-bit payload on a 16-bit link word |
| **targets** | **one host port per target, `target:8` in every request** |
| outstanding | 1 per port |
| transaction id | reserved (`tid:8`), fixed to zero in V2 |
| backpressure | word handshake (`valid`/`ready`) |
| CRC | CRC-16/CCITT-FALSE over header + address + payload |
| timeout / bus error | yes, as `err` plus a sticky status code |
| reset / link training | one-word `HELLO`, two-word `HELLO_ACK` with the peer version |
| atomics | policy: single-core ownership; DMA needs explicit cache maintenance |
| coherency | not in V2 |
| interrupt message | separate IRQ line in V2 |
| DMA snoop | not in V2 |

The target field is what makes the host side scale.  Today port `i` of
`ChipLinkHost` is wired to one die (`links[i]`), and the windows in `regions`
select it; passing `targets=[...]` states which die id each port must answer
from, so a response from the wrong die is a protocol error rather than a silent
misdelivery.  A switch die can later sit between the host and several targets
without touching the format, the CPU, or the CSR map.  The host stays singular:
with several cores, CPU 0 brings up the others through the same link.

Two engine-level decisions are part of the contract, because they are what a
software driver and a bring-up script have to rely on:

* **A target that is not addressed stays silent.**  It consumes the whole packet
  word by word (`dropped` counts these) and answers nothing.  Answering "not me"
  would put two replies on a shared link for one request, and word-level framing
  would be lost.  A testbench asserts exactly this: a packet for target 3 fed to
  target 1 produces no words at all, and the next packet still works, which
  proves the word stream stayed in sync.
* **A CRC failure is a fatal transport error, never a retry.**  The target
  checks the CRC *before* it touches its bus, so a corrupted request has no
  effect; it then stays silent, so at the host end it is indistinguishable from
  a dead die and shows up as `STATUS_TIMEOUT`, not `STATUS_CRC`.  The target's
  own `crc_errors` counter is the only place that distinction exists, which is
  why it is exported.  Replaying a write whose CRC failed can execute an MMIO
  side effect twice, so safe retry needs sequence numbers and idempotent
  registers: that is a V3 problem.

A timeout means "unknown", not "not done": the two-port testbench blocks the
response path, checks that the CPU gets `err`, and then checks that the remote
slave *did* perform the write.  Any automatic retry would therefore be a bug.

One more contract detail that is cheap in RTL and expensive in debug: the host
accepts a transfer only on an `cyc`/`stb` assertion that follows at least one
idle cycle.  A classic Wishbone master may hold `cyc`/`stb` across transfers, and
a level-triggered accept would execute the same access twice — the testbench
caught precisely that (a second write to the same window) before it could reach
a board.

V2 still provides no coherence, and that is not the same as ignoring the RISC-V A
extension: with one core, the FPGA side must not let DMA write memory the CPU may
hold as exclusive without an explicit ownership and cache-maintenance rule.

## 4. Artifacts a partition contract must produce

| Artifact | Consumer |
|---|---|
| `asic_soc.v` | LibreLane |
| `asic_soc.sdc` | OpenSTA |
| `chipset_soc.v` | FPGA toolchain |
| `chipset.cst` | Gowin |
| `link_contract.json` | both RTL sides, testbench |
| `memory_map.json` | system integration |
| `csr.json` / `csr.csv` | LiteX software tools |
| `soc.h` / `csr.h` | BIOS, firmware |
| `system.dts` | Linux |
| `pad_contract.yaml` | ASIC chip wrapper |
| `dft_intent.json` | Difetto |
| `board_pinmap.csv` | PCB |

Pinned-LiteX facts that shape this (verified against `deps/litex`):

* `SoCCore(cpu_type=None)` is legal and still gets a CSR window
  (`litex/soc/integration/soc.py:4034`, `cpu/__init__.py:146`);
* `bus.add_master(name=, master=)` and `bus.add_region(name, SoCRegion(...))`
  cover local decode and remote-only windows (`soc.py:818`, `soc.py:300`);
* the final map is `soc.mem_regions` (a property over `soc.bus.regions`,
  `soc.py:4172`), `SoCRegion(origin, size, mode)` (`soc.py:109`);
* CSR/software exports need `soc.finalize()` first (`soc.py:2163`):
  `export.get_csr_json/csv/header`, `get_soc_header`, `get_mem_header`;
* **there is no `get_dts`**: the device tree comes from
  `litex/tools/litex_json2dts_linux.generate_dts()` driven by `csr.json`, so the
  partition layer has to call that tool rather than reimplement it;
* `stream.SyncFIFO(layout, depth, buffered)` has no `flen`; there is no HDL CRC
  core in this pinned tree, which is why the link carries its own.

## 5. Boot chain

1. FPGA loads its bitstream from the on-board NOR flash.
2. FPGA initialises SDRAM (an FSM or a small management MCU -- the ASIC CPU must
   not be the thing that initialises the memory it boots from).
3. ChipLink trains; the ASIC sees `link_up`.
4. ASIC boot ROM (a few hundred bytes to a few KiB, local) waits for the link,
   then reads the boot entry through it.
5. OpenSBI / Linux load from the FPGA's SPI flash and SDRAM.

An ASIC JTAG path that keeps working when the FPGA is dead is a bring-up
requirement, not a nicety: without it, a broken bitstream, link or SDRAM leaves
nothing to diagnose.

## 6. Open items

* **SDRAM rank on the Primer 25K**: Sipeed's 64 MiB module is two 16-bit devices
  behind one chip select with a board inverter.  LiteDRAM's rank selection,
  refresh and initialisation must be checked against it; a capacity parameter is
  not enough.
* **CPU-less SoC still needs an init controller** for LiteDRAM (see the boot
  chain, step 2).
* **FPGA L2 vs DMA**: if the CPU goes through an L2 and DMA goes straight to the
  LiteDRAM native port, the two are incoherent.  V1 either routes DMA through the
  same cached path or mandates non-cached DMA buffers with maintenance.
* **CSR merge**: the ASIC and FPGA `csr.json` files cannot stay two independent
  systems; the global contract owns relocation, IRQ numbering and the DTS.
* **CPU adapter**: a second CPU (C906, OpenSPARC) must not have to be rewritten
  in Migen.  The interface is bus, IRQ, reset, debug, memory map and memory
  binding -- plus the CPU's internal RAM abstraction (I-cache/D-cache/RF shapes
  handed to the memory compiler).
* **GF180 port**: provider-declared but not installed; the clock gate is the
  concrete blocker (no integrated gate with a test bypass in that library, so a
  compliant replacement has to be implemented and verified).
