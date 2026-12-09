# Post-fix LiteX/DFT PPA baseline, workload IPC/CPI and functional power

Scope: characterization of the fixed shared-transaction-bus RTL at the previously successful 1300x1100 um floorplan.
This is not tapeout signoff: no package/board load model, no SDF glitch power, no silicon validation, no full multimode signoff.

## Provenance

- Repository HEAD: `ec05e2d978757f23680a279df5ccd244921db7fd`
- LiteX HEAD: `5609dba7e523064f90c58068682a1a79a5aaa3a5`
- Production sources unchanged during measurement: `True`
- Scope note: Dirty fixed production checkout, not a pristine HEAD-only design; source patches and generated RTL identify the measured design.
- Artifact root: `/var/tmp/litex_postfix_ppa_GNU7IVNg`

## Synthesis (pre-scan, diagnostic vs production)

| View | Area um2 (excl. macros) | Cells | FFs |
| --- | ---: | ---: | ---: |
| Diagnostic flat | 348662.8908 | 18621 | 4089 |
| Diagnostic hierarchy | 374161.1454 | 19185 | 4302 |
| Production pre-scan cone total | 380131.1640 | 22772 | 4089 |

- Diagnostic synthesis recipe, not production LibreLane mapping.
- Hierarchy boundaries inhibit cross-module optimization; do not add or compare hierarchy group areas as routed savings.

### Diagnostic hierarchy groups (not additive to physical totals)

| Group | Area um2 | FFs | Leaf instances |
| --- | ---: | ---: | ---: |
| cpu | 174663.8208 | 1945 | 8785 |
| csr | 26719.0812 | 324 | 1536 |
| integration_glue | 1019.4660 | 9 | 77 |
| interconnect | 6184.0800 | 25 | 328 |
| jtag | 47770.7328 | 596 | 2465 |
| loader | 24475.3110 | 301 | 1254 |
| mbist | 33293.1816 | 402 | 1928 |
| sram_bridge_and_collar | 14123.2896 | 164 | 754 |
| test_control | 2414.7396 | 22 | 169 |
| timer | 5980.0734 | 66 | 371 |
| uart | 37517.3694 | 460 | 1518 |

## Physical (fresh routed database, fresh extraction)

- Die area: 1430000.00 um2; core area: 1378167.44 um2
- Active area including macros: 750848.3808 um2
- Instances: 89512
- Detailed routing completed: True; final DRC violations: 0
- Global-routing override reason: Strict current global-routing settings failed: 46 overflow at 50 iterations and 79 overflow at 100 iterations.
- Override: {"GRT_ADJUSTMENT": 0.2, "GRT_ALLOW_CONGESTION": true, "GRT_OVERFLOW_ITERS": 50}

| Group | Instances | FFs | Scan FFs | Area um2 |
| --- | ---: | ---: | ---: | ---: |
| antenna | 101 | 0 | 0 | 549.7632 |
| boot_sram_macro | 1 | 0 | 0 | 140182.6944 |
| clock_reset | 10 | 0 | 0 | 61.6896 |
| clock_tree | 478 | 0 | 0 | 12417.7536 |
| cpu_other | 4296 | 814 | 814 | 86047.9200 |
| cpu_rf | 5473 | 1088 | 1088 | 120492.4896 |
| csr | 545 | 159 | 159 | 13575.3408 |
| interconnect | 267 | 59 | 59 | 5659.1136 |
| jtag | 2449 | 560 | 236 | 48282.9984 |
| loader | 1337 | 280 | 276 | 26978.3136 |
| main_sram_macro | 1 | 0 | 0 | 140182.6944 |
| mbist | 1996 | 411 | 182 | 37066.3776 |
| physical_only | 62805 | 0 | 0 | 592323.5808 |
| shared | 1277 | 0 | 0 | 11967.7824 |
| sram_bridge | 38 | 5 | 5 | 714.8736 |
| sram_collar | 542 | 115 | 115 | 11267.4240 |
| test_control | 118 | 22 | 18 | 2180.9088 |
| tie_cells | 4183 | 0 | 0 | 30358.5408 |
| timer | 824 | 168 | 168 | 16186.2624 |
| uart | 1877 | 393 | 393 | 38561.4432 |
| unattributed | 894 | 15 | 7 | 8113.9968 |

Attribution method: OpenDB master width times height; same named-net/cone attribution as previous baseline. Shared and unattributed remain explicit; not a complete RTL-hierarchy area decomposition.

## Timing (post-route, fresh RCX, generated SDC)

| Corner | Setup WS ns | Setup TNS ns | Setup viol | Hold WS ns | Hold TNS ns | Hold viol | Max slew viol | Max cap viol | Max fanout viol |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| nom_fast_1p32V_m40C | 1.3503146760718843 | 0 | 0 | 0.04790218357560436 | 0 | 0 | 34 | 27 | 334 |
| nom_slow_1p08V_125C | -0.35224513192169954 | -0.35224513192169954 | 1 | 0.19027219227642245 | 0 | 0 | 64 | 23 | 334 |
| nom_typ_1p20V_25C | 0.7036125214953062 | 0 | 0 | 0.09888756760009411 | 0 | 0 | 39 | 24 | 334 |

- Violating setup path at nom_slow_1p08V_125C: group `path delay`, slack -0.352245 ns, _35326_ (rising edge-triggered flip-flop clocked by sys) -> u_rom (rising edge-triggered flip-flop clocked by bist) (launch net `mbist_rom_bist_grant`).
- Worst SYS-domain setup path at nom_fast_1p32V_m40C: slack 12.139804 ns (_36423_ (rising edge-triggered flip-flop clocked by sys) -> _36461_ (rising edge-triggered flip-flop clocked by sys), launch net `grant[2]`).
- Worst SYS-domain setup path at nom_slow_1p08V_125C: slack 0.328717 ns (_36423_ (rising edge-triggered flip-flop clocked by sys) -> _36461_ (rising edge-triggered flip-flop clocked by sys), launch net `grant[2]`).
- Worst SYS-domain setup path at nom_typ_1p20V_25C: slack 7.809472 ns (_36423_ (rising edge-triggered flip-flop clocked by sys) -> _36461_ (rising edge-triggered flip-flop clocked by sys), launch net `grant[2]`).
- STA nets without annotated parasitics per corner (LibreLane metric): {"nom_fast_1p32V_m40C": 349, "nom_slow_1p08V_125C": 349, "nom_typ_1p20V_25C": 349}
- All 349 unannotated drivers have no routed wire in the routed ODB (349/349): 242 are CTS dummy-load cells with unconnected outputs and 107 are single-driver internal nets with no loads. None appears in the nominal SPEF, so no wire parasitic is missing from timing or power. See unannotated_parasitic_drivers.csv.
- Every one of those 349 driver instances has all output pins unloaded: 2641.7664 um2 of CTS dummy-load cells and 776.5632 um2 of buffer/inverter cells driving unused internal nets, with no switching activity. See dangling_driver_analysis.csv.
- Functional/DFT generated SDC as provided to production flow, not independent exhaustive multimode signoff.
- No SDF waveform or silicon frequency validation.

## Real-workload IPC/CPI (raw RTL, 50 MHz stimulus)

| Case | Payload B | Cycles | Retired | IPC | CPI | Duration us | MIPS@50MHz | Cycles/payload B | ROM reads | RAM reads | RAM writes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| crc32_rom_seed1 | 384 | 59859 | 11105 | 0.18551930369702133 | 5.390274651058082 | 1197.18 | 9.275965184851067 | 155.8828125 | 13893 | 772 | 386 |
| crc32_rom_seed2 | 513 | 79898 | 14821 | 0.18549901123933016 | 5.390864314148843 | 1597.96 | 9.274950561966508 | 155.7465886939571 | 18542 | 1030 | 515 |
| crc16_sram_seed1 | 65 | 6871 | 881 | 0.12822005530490468 | 7.799091940976163 | 137.42 | 6.411002765245234 | 105.70769230769231 | 0 | 1083 | 2 |
| crc16_sram_seed2 | 253 | 26235 | 3325 | 0.12673908900323994 | 7.890225563909774 | 524.7 | 6.336954450161997 | 103.69565217391305 | 0 | 4091 | 2 |

- Both real LiteX CRC sources compiled unchanged; independent host expected values.
- CRC32 ROI includes two CRC evaluations, byte copy, full byte verification and mailbox/guard checks; CRC16 ROI includes one packet CRC and mailbox/guard checks.
- Different CRC families and payloads are not a controlled ROM-versus-SRAM performance comparison.
- No before-fix IPC improvement claimed: old raw RTL hung, and old bus starvation invalidates an otherwise identical raw execution comparison.
- 50 MHz is the test stimulus; timing closure is separately reported from fresh RCX/STA.
- The original interface record describes the initial raw fixture. Gate replays require the separately recorded reset-phase JTAG/BIST clocks, stopped before SYS reset release; raw RTL revalidation with this fixture leaves every ROI metric unchanged.

- Scan shift check: 3520 comparisons, 0 mismatches
- Gate replay equivalence: True
- Reset preparation prerequisite: Mapped synchronous-reset test-domain registers do not retain RTL declaration initial values. Stopped clocks throughout reset cause unknown state to reach CPU reset and SRAM ownership after SYS reset release.

## Functional power (routed ODB + same-run nominal SPEF, ROI VCD activity)

### Liberty view: original

| Case | Status | Stdcell mW | Macro model mW | All-instance mW | Window energy nJ | pJ / retired instr |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| crc32_rom_seed1 | activity_based_estimate_constant_duty_tool_bug | 11.806001 | 0.142027 | 11.981714 | 14133.908234 | 1272.7518 |
| crc32_rom_seed2 | activity_based_estimate_constant_duty_tool_bug | 11.811603 | 0.142000 | 11.987281 | 18874.469217 | 1273.4950 |
| crc16_sram_seed1 | activity_based_estimate_constant_duty_tool_bug | 11.630197 | 0.064764 | 11.728653 | 1598.221606 | 1814.0994 |
| crc16_sram_seed2 | activity_based_estimate_constant_duty_tool_bug | 11.624606 | 0.063205 | 11.721491 | 6099.430997 | 1834.4153 |

Counted SRAM access clock energy (table terms only, not complete macro power):

| Case | ROM read energy pJ | ROM avg mW | RAM read energy pJ | RAM write energy pJ | RAM avg mW |
| --- | ---: | ---: | ---: | ---: | ---: |
| crc32_rom_seed1 | 670567.8738 | 0.560123 | 37261.8152 | 22742.4638 | 0.050121 |
| crc32_rom_seed2 | 894959.2972 | 0.560064 | 49714.5980 | 30342.9245 | 0.050100 |
| crc16_sram_seed1 | 0.0000 | 0.000000 | 52272.7278 | 117.8366 | 0.381244 |
| crc16_sram_seed2 | 0.0000 | 0.000000 | 197458.6606 | 117.8366 | 0.376551 |

### Liberty view: measured_ties

| Case | Status | Stdcell mW | Macro model mW | All-instance mW | Window energy nJ | pJ / retired instr |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| crc32_rom_seed1 | activity_based_estimate_with_unannotated_pins | 12.172622 | 0.142027 | 12.348303 | 14572.819740 | 1312.2755 |
| crc32_rom_seed2 | activity_based_estimate_with_unannotated_pins | 12.174318 | 0.142000 | 12.349970 | 19454.073590 | 1312.6020 |
| crc16_sram_seed1 | activity_based_estimate_with_unannotated_pins | 12.031596 | 0.064764 | 12.130001 | 1653.381991 | 1876.7105 |
| crc16_sram_seed2 | activity_based_estimate_with_unannotated_pins | 12.033870 | 0.063205 | 12.130757 | 6314.171390 | 1898.9989 |

Counted SRAM access clock energy (table terms only, not complete macro power):

| Case | ROM read energy pJ | ROM avg mW | RAM read energy pJ | RAM write energy pJ | RAM avg mW |
| --- | ---: | ---: | ---: | ---: | ---: |
| crc32_rom_seed1 | 670567.8738 | 0.560123 | 37261.8152 | 22742.4638 | 0.050121 |
| crc32_rom_seed2 | 894959.2972 | 0.560064 | 49714.5980 | 30342.9245 | 0.050100 |
| crc16_sram_seed1 | 0.0000 | 0.000000 | 52272.7278 | 117.8366 | 0.381244 |
| crc16_sram_seed2 | 0.0000 | 0.000000 | 197458.6606 | 117.8366 | 0.376551 |

### Power limitations

- Zero-delay functional library projection, no SDF/glitch energy.
- ROM fixture preload; SRAM text/data populated by CPU.
- Two CRC kernel families, not full applications, IO-heavy traffic, MBIST or scan operation.
- Unknown inactive/unused state remains explicit and is not initialized with backdoor FF forcing; its physical activity is not established.
- Installed OpenSTA 2.7 counts scalar X/Z changes at half weight but vector X/Z changes at full weight; vector pin bits with unknowns are listed separately because their effective density is tool-dependent.
- Test-domain reset clock pulses precede SYS reset release; both test clocks are stopped for every measured ROI. Cold boot with stopped test clocks failed the separate gate check.
- SRAM STA power uses marginal enable probabilities and loses clock/control correlation; counted-operation clock energy is reported separately and excludes other pin-transition/idle/leakage terms.
- Power mode declares SYS only, with stopped BIST/JTAG trees checked at effective pin activity; no global activity fallback.
- No external board/package load model; standard-cell library and same-run nominal extracted interconnect only.
- Physical-only filler/decap leakage is separate from active standard-cell power.
- Measured VCD retains unknown values on audited pin bits; their physical activity is not established and no backdoor initialization was applied.
- OpenSTA reported negligible negative internal power on some instances; magnitudes below 1e-9 W are retained for reconciliation and listed in annotation.negative_power_instances.
- OpenSTA design-level leakage differs from the per-instance leakage sum by 1.785502e-08 W (4.447e-04 relative); the per-instance sum is used for grouping and the residual is recorded in reconciliation.
- OpenSTA reports duty 0 on pins it treats as constant although the VCD measures a constant high; see activity_constant_duty_mismatches.json. The measured_ties Liberty view removes tie-cell constant functions to work around this.
- OpenSTA holds no effective activity on 270 pin bits (169 instances) that its own annotation report lists as VCD-annotated, and set_power_activity -pins is ignored for them; they are the two SRAM macro A_DOUT buses and their fanout. See activity_unannotated_pins.json. Their dynamic power is missing from the reported totals; the median dynamic power of annotated instances of the same cell types estimates 0.004457 mW.
- Power-only Liberty copy removes only tiehi/tielo constant-output function lines to avoid an OpenSTA constant-high duty bug; all tie outputs must have measured known constant VCD annotations, and default-activity sensitivity is checked. Not a library for synthesis or timing.
- 104 further per-case repeats of the entries above differ only in numeric values; see ppa_baseline.json functional_power[*].limitations and annotation for every case.

### Activity audit self-test

- Status: PASS
- Checks: scalar and vector aliases, ascending and descending ranges, VCD zero/X/Z extension, scalar/vector X/Z tool weighting, high and unknown durations, half-open endpoint, missing initial FF rejection, raw abbreviated vectors expose OpenSTA mismatch, normalized full-width vectors match OpenSTA including unknown aliases

