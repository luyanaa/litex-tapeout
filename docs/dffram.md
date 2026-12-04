# DFFRAM: scope and non-goals

`deps/DFFRAM` is vendored as a pinned submodule, not as a flow dependency.
The fork (`luyanaa/DFFRAM`, tag `2025.11.10`, commit `ba52684`) has platforms for
sky130A/B and gf180mcuD only; there is no SG13CMOS5L platform, and no code in
`litex_tapeout` imports or invokes it.  It is not in the synthesis, PnR, DFT or
signoff path.

## Where it is a good fit

| Use | Suitability | Why |
| --- | --- | --- |
| Small scratchpad / register file | High | DFFRAM is a standard-cell array; at small sizes it avoids a hard-macro pitch/width mismatch and keeps the memory in the same P&R row grid. |
| FIFO / trace buffer / repair table | High | These are small, latency-tolerant, and often need a width or depth that the fixed IHP macros do not offer. |
| Large main SRAM replacement | Needs a PPA comparison | A DFFRAM bitcell is several transistors; at 1024x32 and above it loses area and leakage to the IHP `RM_IHPSG13` macros unless the macro geometry forces a bad floorplan. |
| Non-volatile boot ROM | Not suitable | DFFRAM is volatile and has no init image path in this flow.  Boot code belongs in a mask ROM / lowered `case` ROM, not in a DFFRAM. |

## What would have to be true before it becomes mainline

1. An SG13CMOS5L platform in the fork, with the same layer/tap rules the flow
   already checks.
2. A PPA comparison at the actual geometries (area, leakage, access time) against
   the IHP one-port macros, not an estimate from another process.
3. A memory plan entry and a blackbox/LEF view that `legalize_memories` and
   LibreLane can bind, plus DFT treatment: a DFFRAM is scannable logic, unlike a
   hard macro, so it changes the scan-chain and MBIST boundary.
4. A reset/init policy for the array: DFFRAM has no power-on content.

Until then, the IHP hard macros remain the memory implementation and DFFRAM is a
candidate for small, non-critical storage only.
