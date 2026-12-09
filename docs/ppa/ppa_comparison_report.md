# ICG clock-gating PPA comparison against the post-fix baseline

Scope: the same shared-transaction-bus RTL with `sg13cmos5l_slgcp_1` clock gates on the `dft` and `uart` domains, at the same 1300x1100 um floorplan and the same global-routing overrides. Not tapeout signoff.

## Clock-gating structure

- Gate cell: `sg13cmos5l_slgcp_1`, `SCE` tied to the raw `test_mode` pad so scan shift, capture and every test mode see the ungated source clock.
- `GATE` = activity hold (13-bit counter, 8191 cycles) OR the system reset, so a gated domain can release a synchronous reset.
- Gated domains: `dft` (test endpoint, test-mode controller, loader UART, test-status/MBIST CSR banks, JTAG bone) and `uart` (console UART).
- Activity sources: ungated RX/TCK synchroniser edges, gated-domain stream/run-active/request levels, and the CSR bank address decode for the gated banks.

## Synthesis (flat diagnostic, pre-scan)

| View | Area um2 (excl. macros) | Cells |
| --- | ---: | ---: |
| Baseline flat | 348662.8908 | 18621 |
| ICG flat | 351365.7042 | 18806 |

- Flat area delta: +0.7752 %; cell delta: +185
- Diagnostic synthesis recipe, not production LibreLane mapping.
- Only the flat diagnostic view is re-run for the ICG design; the baseline hierarchy view is not comparable without regenerating the namespaced hierarchy RTL.

## Physical (fresh routed database, fresh extraction)

| Metric | Baseline | ICG | Delta |
| --- | ---: | ---: | ---: |
| Die area um2 | 1430000.0 | 1430000.0 | +0.0 |
| Core area um2 | 1378167.4368 | 1378167.4368 | +0.0 |
| Active area incl. macros um2 | 750848.3807999995 | 756084.7391999995 | +5236.358400000026 |
| Instances | 89512 | 89040 | -472 |

- Detailed routing completed; final DRC violations: baseline 0, ICG 0

| Group | Instances (base -> ICG) | FFs (base -> ICG) | Scan FFs (base -> ICG) | Area um2 (base -> ICG) |
| --- | ---: | ---: | ---: | ---: |
| antenna | 101 -> 71 | 0 -> 0 | 0 -> 0 | 549.7632 -> 386.4672 |
| boot_sram_macro | 1 -> 1 | 0 -> 0 | 0 -> 0 | 140182.6944 -> 140182.6944 |
| clock_reset | 10 -> 10 | 0 -> 0 | 0 -> 0 | 61.6896 -> 61.6896 |
| clock_tree | 478 -> 491 | 0 -> 0 | 0 -> 0 | 12417.7536 -> 14110.5888 |
| cpu_other | 4296 -> 4282 | 814 -> 814 | 814 -> 814 | 86047.9200 -> 85931.7984 |
| cpu_rf | 5473 -> 5521 | 1088 -> 1088 | 1088 -> 1088 | 120492.4896 -> 120579.5808 |
| csr | 545 -> 553 | 159 -> 159 | 159 -> 159 | 13575.3408 -> 13631.5872 |
| interconnect | 267 -> 264 | 59 -> 59 | 59 -> 59 | 5659.1136 -> 5675.4432 |
| jtag | 2449 -> 2478 | 560 -> 561 | 236 -> 237 | 48282.9984 -> 48791.0304 |
| loader | 1337 -> 1318 | 280 -> 278 | 276 -> 274 | 26978.3136 -> 26746.0704 |
| main_sram_macro | 1 -> 1 | 0 -> 0 | 0 -> 0 | 140182.6944 -> 140182.6944 |
| mbist | 1996 -> 1963 | 411 -> 409 | 182 -> 182 | 37066.3776 -> 36794.2176 |
| physical_only | 62805 -> 62160 | 0 -> 0 | 0 -> 0 | 592323.5808 -> 587087.2224 |
| shared | 1277 -> 1232 | 0 -> 0 | 0 -> 0 | 11967.7824 -> 11819.0016 |
| sram_bridge | 38 -> 52 | 5 -> 5 | 5 -> 5 | 714.8736 -> 680.4000 |
| sram_collar | 542 -> 536 | 115 -> 115 | 115 -> 115 | 11267.4240 -> 11242.0224 |
| test_control | 118 -> 182 | 22 -> 35 | 18 -> 31 | 2180.9088 -> 3498.1632 |
| tie_cells | 4183 -> 4215 | 0 -> 0 | 0 -> 0 | 30358.5408 -> 30590.7840 |
| timer | 824 -> 842 | 168 -> 168 | 168 -> 168 | 16186.2624 -> 16369.5168 |
| uart | 1877 -> 1913 | 393 -> 406 | 393 -> 406 | 38561.4432 -> 39690.0000 |
| unattributed | 894 -> 955 | 15 -> 24 | 7 -> 14 | 8113.9968 -> 9120.9888 |

Attribution method: OpenDB master width times height; same named-net/cone attribution as the post-fix baseline, with the sg13cmos5l_slgcp_1 clock-gate cells counted as clock_tree. Shared and unattributed remain explicit; not a complete RTL-hierarchy area decomposition.

## Timing (post-route, fresh RCX, generated SDC)

| Corner | Setup WS ns | Setup TNS ns | Setup viol | Hold WS ns | Hold TNS ns | Hold viol | Max slew viol | Max cap viol | Max fanout viol |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| nom_fast_1p32V_m40C | 1.513260115603086 | 0 | 0 | -0.32045905724965107 | -0.32045905724965107 | 1 | 92 | 38 | 314 |
| nom_slow_1p08V_125C | -4.6780198816524425 | -253.33583414777448 | 86 | -0.6479731379311149 | -0.6479731379311149 | 1 | 192 | 37 | 314 |
| nom_typ_1p20V_25C | 0.9735905690548193 | 0 | 0 | -0.4482677689257226 | -0.4482677689257226 | 1 | 102 | 37 | 314 |

Baseline worst setup per corner:
- nom_fast_1p32V_m40C: setup WS 1.3503146760718843 ns, hold WS 0.04790218357560436 ns, setup viol 0, hold viol 0
- nom_slow_1p08V_125C: setup WS -0.35224513192169954 ns, hold WS 0.19027219227642245 ns, setup viol 1, hold viol 0
- nom_typ_1p20V_25C: setup WS 0.7036125214953062 ns, hold WS 0.09888756760009411 ns, setup viol 0, hold viol 0

- Violating ICG setup path at nom_slow_1p08V_125C: group `sys`, slack -4.678020 ns, _36639_ (rising edge-triggered flip-flop clocked by sys) -> _36689_ (rising edge-triggered flip-flop clocked by sys) (launch net `grant[2]`).
- Functional/DFT generated SDC as provided to production flow, not independent exhaustive multimode signoff.
- No SDF waveform or silicon frequency validation.

## Gate-level workload equivalence

- Scan shift check: baseline 3520 comparisons / 0 mismatches; ICG 3552 comparisons / 0 mismatches
- crc32_rom_seed1: cycles 59859, retired 11105, macro accesses matched against the raw RTL window: True
- crc32_rom_seed2: cycles 79898, retired 14821, macro accesses matched against the raw RTL window: True
- crc16_sram_seed1: cycles 6871, retired 881, macro accesses matched against the raw RTL window: True
- crc16_sram_seed2: cycles 26235, retired 3325, macro accesses matched against the raw RTL window: True

## Functional power (routed ODB + same-run nominal SPEF, ROI VCD activity)

### Liberty view: original

| Case | Stdcell mW (base -> ICG) | Delta % | clock_tree group mW (base -> ICG) | Delta % | pJ / retired instr (base -> ICG) |
| --- | ---: | ---: | ---: | ---: | ---: |
| crc16_sram_seed1 | 11.630197 -> 8.573958 | -26.278 | 3.593771 -> 2.842934 | -20.892742536824326 | 1814.0994 -> 1337.3817 |
| crc16_sram_seed2 | 11.624606 -> 8.567895 | -26.295 | 3.593771 -> 2.842934 | -20.892742536824326 | 1834.4153 -> 1352.0526 |
| crc32_rom_seed1 | 11.806001 -> 8.753160 | -25.858 | 3.593771 -> 2.842934 | -20.892742536824326 | 1272.7518 -> 943.6387 |
| crc32_rom_seed2 | 11.811603 -> 8.758603 | -25.847 | 3.593771 -> 2.842934 | -20.892742536824326 | 1273.4950 -> 944.3288 |

Per-group power changes (mW):

- crc16_sram_seed1: antenna -0.000000, clock_tree -0.750837, cpu_other -0.004146, cpu_rf +0.002311, csr -0.005507, interconnect +0.000772, jtag -0.376869, loader -0.570010, mbist -0.492607, physical_only -0.000288, shared +0.006254, sram_bridge -0.000526, sram_collar -0.000185, test_control -0.012405, tie_cells +0.000002, timer +0.000180, uart -0.768017, unattributed -0.084649
- crc16_sram_seed2: antenna -0.000000, clock_tree -0.750837, cpu_other -0.004325, cpu_rf +0.002189, csr -0.005488, interconnect +0.000762, jtag -0.376874, loader -0.570049, mbist -0.492598, physical_only -0.000288, shared +0.006375, sram_bridge -0.000845, sram_collar -0.000185, test_control -0.012402, tie_cells +0.000002, timer +0.000224, uart -0.768011, unattributed -0.084649
- crc32_rom_seed1: antenna -0.000000, clock_tree -0.750837, cpu_other -0.003394, cpu_rf +0.003464, csr -0.005531, interconnect +0.001285, jtag -0.376866, loader -0.570073, mbist -0.493711, physical_only -0.000288, shared +0.006128, sram_bridge -0.000107, sram_collar +0.000899, test_control -0.011895, tie_cells +0.000002, timer +0.000451, uart -0.768006, unattributed -0.084649
- crc32_rom_seed2: antenna -0.000000, clock_tree -0.750837, cpu_other -0.003646, cpu_rf +0.003430, csr -0.005529, interconnect +0.001300, jtag -0.376876, loader -0.570019, mbist -0.493697, physical_only -0.000288, shared +0.006236, sram_bridge -0.000168, sram_collar +0.000898, test_control -0.011895, tie_cells +0.000002, timer +0.000443, uart -0.767994, unattributed -0.084649

### Liberty view: measured_ties

| Case | Stdcell mW (base -> ICG) | Delta % | clock_tree group mW (base -> ICG) | Delta % | pJ / retired instr (base -> ICG) |
| --- | ---: | ---: | ---: | ---: | ---: |
| crc16_sram_seed1 | 12.031596 -> 8.875149 | -26.235 | 3.593771 -> 2.842934 | -20.892742536824326 | 1876.7105 -> 1384.3620 |
| crc16_sram_seed2 | 12.033870 -> 8.876949 | -26.234 | 3.593771 -> 2.842934 | -20.892742536824326 | 1898.9989 -> 1400.8226 |
| crc32_rom_seed1 | 12.172622 -> 9.019553 | -25.903 | 3.593771 -> 2.842934 | -20.892742536824326 | 1312.2755 -> 972.3574 |
| crc32_rom_seed2 | 12.174318 -> 9.021089 | -25.901 | 3.593771 -> 2.842934 | -20.892742536824326 | 1312.6020 -> 972.6294 |

Per-group power changes (mW):

- crc16_sram_seed1: antenna -0.000000, clock_tree -0.750837, cpu_other -0.004145, cpu_rf +0.002275, csr -0.005660, interconnect +0.000770, jtag -0.399821, loader -0.602715, mbist -0.500111, physical_only -0.000288, shared +0.006254, sram_bridge -0.000526, sram_collar -0.000184, test_control -0.012300, tie_cells +0.000002, timer +0.000179, uart -0.802793, unattributed -0.086837
- crc16_sram_seed2: antenna -0.000000, clock_tree -0.750837, cpu_other -0.004323, cpu_rf +0.002153, csr -0.005641, interconnect +0.000760, jtag -0.399826, loader -0.602754, mbist -0.500102, physical_only -0.000288, shared +0.006375, sram_bridge -0.000846, sram_collar -0.000183, test_control -0.012298, tie_cells +0.000002, timer +0.000223, uart -0.802786, unattributed -0.086837
- crc32_rom_seed1: antenna -0.000000, clock_tree -0.750837, cpu_other -0.003402, cpu_rf +0.003417, csr -0.005685, interconnect +0.001285, jtag -0.399818, loader -0.602779, mbist -0.501214, physical_only -0.000288, shared +0.006128, sram_bridge -0.000108, sram_collar +0.000900, test_control -0.011790, tie_cells +0.000002, timer +0.000450, uart -0.802782, unattributed -0.086837
- crc32_rom_seed2: antenna -0.000000, clock_tree -0.750837, cpu_other -0.003653, cpu_rf +0.003382, csr -0.005683, interconnect +0.001301, jtag -0.399827, loader -0.602724, mbist -0.501201, physical_only -0.000288, shared +0.006236, sram_bridge -0.000169, sram_collar +0.000899, test_control -0.011790, tie_cells +0.000002, timer +0.000442, uart -0.802769, unattributed -0.086837

## Limitations

- The four measured workloads are CRC kernels that never drive the console UART, the loader UART, JTAG or MBIST, so both gated domains are idle for the whole ROI. The measured saving is therefore the idle-domain case; a UART-, JTAG- or MBIST-heavy workload keeps the gate open and saves much less.
- Gated flops that are never clocked in the ROI keep their reset values; their activity is reported through the per-case annotation coverage rather than assumed.
- Same scope limits as the baseline: no SDF glitch power, no package/board load model, no silicon validation, no full multimode signoff.
