# PPA 优化进度：post-fix 基线 + ICG 时钟门控对比

日期：2026-12-09
范围：`ec05e2d` 的 post-fix RTL（shared bus + transaction arbiter）与新 ICG 电源修订，
同一 1300 × 1100 µm 版图、同一工艺角、同一组全局布线 override。
**这不是签核报告**：没有封装/板级负载模型、没有 SDF 毛刺功耗、没有硅验证、没有
完整多模式 STA。

证据根目录：`/var/tmp/litex_postfix_ppa_GNU7IVNg`（原始产物，未入库，见 §6 复现）；
可复核的紧凑记录已复制到 `docs/ppa/`（见 `docs/ppa/README.md`）。

## 1. 结论

| 方案 | 面积 | 时序 | 功能功耗 | 结论 |
|---|---|---|---|---|
| post-fix 基线（shared bus + transaction arbiter） | 1.430 mm² die，stdcell 0.4705 mm² | fast/typ 正，slow −0.352 ns（1 条 MBIST max-delay 路径） | 11.72–12.35 mW（ROI） | 已量化，作为对比基线 |
| sparse / local-return 互连 | +1.47 % / +0.54 % | cell-only 诊断明显更差 | 未测 | **否决**，保留 shared bus |
| ICG 时钟门控（`dft` + `uart` 域） | +0.70 %（active incl. macros），stdcell +1.11 % | **慢角 setup −4.678 ns（86 条）**，hold 1 条 TCK 同步器违例 | **−25.9 … −26.3 %**（门控域 idle） | 功能/DFT/功耗已验证，**时序未闭合** |

一句话：基线可用；两个面积/互连想法里 sparse 被判负；ICG 方向功能正确、面积代价
`<1 %`、门控域 idle 时功能功耗降约 26 %，但**当前实现没通过慢角时序**——86 条 setup
违例全部来自同一个 `grant[2]` 扇出锥，另有一条未约束的 TCK→sys 采样路径。时序修复
之前这一版不能替代基线。

## 2. post-fix 基线

物理视图：`rtl/runs/postfix-route-grt020-allow`（fresh routing + fresh RCX），
完整记录见 `docs/ppa/ppa_baseline_report.md` 与 `docs/ppa/{physical,timing}.json`。

| 指标 | 值 |
|---|---|
| Die / Core | 1.430 mm² / 1.378 mm² |
| 有效面积（含 macro） | 0.7508 mm²（macro 0.2804 mm²，stdcell 0.4705 mm²） |
| 实例 / FF / scan FF | 89 512 / 4 089 / 3 520 |
| Core utilization | 54.48 %（stdcell 42.86 %） |
| 详细布线 | 完成，最终 DRC 0，wirelength 1 471 383 µm |
| Setup WS（fast / typ / slow） | +1.350 / +0.704 / **−0.352 ns**（slow 1 条违例，MBIST `grant → A_BIST_WEN` 2.5 ns max-delay） |
| Hold WS（fast / typ / slow） | +0.048 / +0.099 / +0.190 ns，0 违例 |
| Max slew / cap / fanout 违例 | 34/39/64 / 27/24/23 / 334 |
| 功能功耗（ROI VCD，routed ODB + 同轮 SPEF） | 原始 liberty 视图 11.72–11.99 mW；measured_ties 12.13–12.35 mW |
| pJ / retired instruction | 1 312–1 899（实测视图） |
| IPC / CPI | crc32 0.1855 / 5.39；crc16 0.1267–0.1282 / 7.80–7.89 |

参考：`docs/signoff_report.md` 记录的 17.08 mW（typ，无 VCD 证据）不是同一口径，
不要与上面的 ROI 数字混用。

## 3. 已否决：sparse / local-return 互连

`build/ihp130/sparse_bus_1rNwiJC8/`（A/B/C 三模式，同一 registered global
CYC-held arbiter，只改可达性和返回数据局部化）：

| 模式 | 面积 µm² | Δ | FF | 说明 |
|---|---:|---:|---:|---|
| shared（现产） | 348 218.44 | — | 4 089 | 保留 |
| sparse | 353 348.69 | +1.47 % | 4 137 (+48) | 九个本地返回选择 FF 取代三个共享选择；ROM/SRAM 前向字段分离阻止 42 个 collar 观测 FF 合并 |
| local_return | 350 097.74 | +0.54 % | 4 095 (+6) | 只加六个 FF，保留共享前向字段 |

- 协议测试 64 项全过，CPU 签名读回 workload 三者 CPI 完全相同（4.977）。
- cell-only OpenSTA 诊断（typ，SYS 20 ns）shared −13.99 / sparse −20.26 /
  local_return −15.39 ns：三者都不可用，但顺序表明两个候选都更差。
- tight-spin IBus 饿死复现器在三种模式下都存在，说明问题在仲裁进度而不在互连拓扑。

## 4. ICG 时钟门控修订

结构与约束见 `docs/dft_integration.md` §23.4。要点：2 个 `sg13cmos5l_slgcp_1`，
`SCE = test_mode` pad，`GATE = 13 bit activity_hold | reset`；门控域为 `dft`
（CTS 715 sink）与 `uart`（392 sink）；CTS 把两个门控网当独立时钟树做 H-tree。

### 4.1 功能与 DFT 验证

| 检查 | 结果 |
|---|---|
| 全量 pytest | 见 §7（ICG 修订前 3 个失败项已修好：ICG 单元的 Yosys 绑定与 Icarus 模型） |
| 全链 scan shift | 3 552 cell，0 mismatch（`SCE` 旁路生效） |
| raw RTL CPU posted-store 用例 | `CPU_RAW_PASS cycles=1400 retired=294 signature_wait=5`，与基线逐字相同 |
| 4 个 CRC workload 门级回放 | cycles / ROI 窗口 / CRC 结果 / signature / ROM-RAM 访问数与基线逐项相等 |

### 4.2 面积

| 视图 | 基线 | ICG | Δ |
|---|---:|---:|---:|
| flat 诊断综合（pre-scan，不含 macro） | 348 662.89 µm² / 18 621 cell | 351 365.70 µm² / 18 806 cell | **+0.775 %** / +185 |
| chain（scan 插入后）stdcell | 449 405 µm² / 25 194 inst | 452 372 µm² / 25 320 inst | +0.66 % / +126 |
| scan FF | 3 520 | 3 552 | +32（两组 13 bit hold 计数器） |
| post-route stdcell | 470 483 µm² | 475 719 µm² | +5 236 µm²（+1.11 %） |
| post-route 有效面积（含 macro） | 750 848.38 µm² | 756 084.74 µm² | +0.70 % |
| utilization（stdcell） | 54.48 %（42.86 %） | 54.86 %（43.33 %） | +0.38 pt（+0.47 pt） |
| 详细布线 | DRC 0 | DRC 0 | wirelength 1 471 383 → 1 454 445 µm（−1.15 %） |

### 4.3 时序（post-route，fresh RCX）

| 角 | Setup WS 基线 → ICG | Setup 违例 | Hold WS 基线 → ICG | Hold 违例 |
|---|---:|---:|---:|---:|
| nom_fast_1p32V_m40C | +1.350 → **+1.513** | 0 → 0 | +0.048 → −0.320 | 0 → 1 |
| nom_typ_1p20V_25C | +0.704 → **+0.974** | 0 → 0 | +0.099 → −0.448 | 0 → 1 |
| nom_slow_1p08V_125C | −0.352 → **−4.678** | 1 → 86 | +0.190 → −0.648 | 0 → 1 |

- fast/typ 反而更好；慢角唯一失败点是 `grant[2]` 扇出锥：**86 条 setup 违例全部从
  同一个 `_36639_/Q`（`grant[2]`）出发**，TNS −253.34 ns。
- 同一锥的失败形态是 max-fanout 修补链变长：慢角通路 60 级门 → 74 级门、
  `fanout*` 的 `buf_1` 22 级 → 26 级，slew 恶化到 0.35 ns，数据到达 20.304 ns →
  25.307 ns（+5.0 ns），捕获时钟要求时间几乎不变（20.632 → 20.629 ns）。
  max slew 违例 64 → 192、max cap 23 → 37 与之一致。
- hold 的 reg-to-reg **变好**（+0.077 / +0.153 / +0.287），剩下的一条是三组角各
  1 条的 `jtag_tck → _35588_/D`（TCK 唤醒同步器把 TCK 当数据采进 sys 域，SDC 没有
  对应例外），不是门控时钟本身的 skew 问题。

结论：ICG 本身的代价是面积 `<1 %`，不是慢角失败的直接原因；慢角失败来自被 ICG
新增 CSR 解码/活动逻辑加深的同一条 `grant` 扇出锥，以及一条未约束的 TCK 采样路径。
两者都需要一轮 QoR/约束修复，见 §8。

## 5. 功能功耗（routed ODB + 同轮 SPEF，ROI VCD）

基线四个 CRC workload 的 ROI 功耗见 §2。ICG 变体用同一 ODB/SPEF 流程、同一 VCD
窗口口径重跑（`compare_ppa.py`，单位 mW，stdcell 活动功耗；macro 模型两项都
0.064–0.142 mW 且未变）：

### Liberty 视图 original

| Case | stdcell 基线 → ICG | Δ | clock_tree 组 | pJ / retired instr |
|---|---:|---:|---:|---:|
| crc16_sram_seed1 | 11.630 → 8.574 | **−26.28 %** | 3.594 → 2.843（−20.9 %） | 1 814.1 → 1 337.4 |
| crc16_sram_seed2 | 11.625 → 8.568 | **−26.30 %** | 同上 | 1 834.4 → 1 352.1 |
| crc32_rom_seed1 | 11.806 → 8.753 | **−25.86 %** | 同上 | 1 272.8 → 943.6 |
| crc32_rom_seed2 | 11.812 → 8.759 | **−25.85 %** | 同上 | 1 273.5 → 944.3 |

### Liberty 视图 measured_ties

| Case | stdcell 基线 → ICG | Δ | pJ / retired instr |
|---|---:|---:|---:|
| crc16_sram_seed1 | 12.032 → 8.875 | −26.24 % | 1 876.7 → 1 384.4 |
| crc16_sram_seed2 | 12.034 → 8.877 | −26.23 % | 1 899.0 → 1 400.8 |
| crc32_rom_seed1 | 12.173 → 9.020 | −25.90 % | 1 312.3 → 972.4 |
| crc32_rom_seed2 | 12.174 → 9.021 | −25.90 % | 1 312.6 → 972.6 |

分组明细（crc16_sram_seed1，original 视图，ΔmW）：`uart` −0.768、`loader` −0.570、
`mbist` −0.493、`jtag` −0.377、`clock_tree` −0.751、`test_control` −0.012、
`unattributed` −0.085；反向只有 `shared` +0.006、`cpu_rf` +0.002。合计 −3.056 mW，
与总量 11.630 → 8.574 一致。也就是说收益来自两处：门控域自身（uart/loader/mbist/jtag
≈ −2.21 mW）和它们没再驱动的时钟树（−0.75 mW）。

**口径**：四个 workload 都不碰 UART/JTAG/MBIST，因此这是「门控域全程 idle」的最好
情况；UART/JTAG/MBIST 重的负载会把门打开，收益显著变小。

## 6. 复现

```sh
cd /var/tmp/litex_postfix_ppa_GNU7IVNg

# 1) 生成 ICG RTL（DFT + MBIST + ASIC JTAG）
LITEX_TAPEOUT_VEXRISCV_DIR=$PWD/rtl_icg LITEX_TAPEOUT_WITH_MBIST=1 \
LITEX_TAPEOUT_WITH_DFT=1 LITEX_TAPEOUT_WITH_ASIC_JTAG=1 \
python /grid/litex-tapeout/examples/gen_vexriscv_soc.py

# 2) Difetto.Chain（lint → synthesis → scan replace → place → chain）
python run_physical_icg.py chain

# 3) repair design → CTS → post-CTS resize → GRT/DRT → fill → RCX → STAPostPNR
python run_physical_icg.py route --state rtl_icg/runs/icg-chain/39-difetto-chain/state_out.json

# 4) 物理/时序记录
python collect_physical_icg.py --state \
    rtl_icg/runs/icg-route-grt020-allow/23-openroad-stapostpnr/state_out.json

# 5) 全链 scan shift 检查
python scan_check_icg.py

# 6) routed VCD 回放 + 功能功耗（逐 workload，控制磁盘峰值）
./power_chain_icg_fixed.sh

# 7) 汇总
python compare_ppa.py        # → ppa_comparison.json / ppa_comparison_report.md
```

`replay_workloads.py` 增加了 `--allow-existing`，`scan_check_icg.py`、
`aggregate_activity_icg.py`、`perf_icg.py` 是本轮新增的胶水；链长从
`vexriscv.chain.yml` 读取而不是写死 3520。

## 7. 测试状态

全量 `python -m pytest tests -q`：**666 passed, 10 skipped, 2 errors**。
两个 error 都在 `tests/test_dft_scan_insertion.py` 的 setup：`yosys-config --build`
在 nix-shell 里链接失败（`/usr/bin/ld: cannot find -ledit`），属环境/工具链问题，
与本修订无关（单独跑同样失败），不是断言失败。

本轮修好的 3 个失败项（ICG 引入）：

1. `tests/test_vexriscv_soc.py` / `test_vexriscv_mbist_soc.py` 的 Yosys 映射用例：
   SoC 现在例化真实库单元，生成器会额外写出 `cells_bb.v`（`sg13cmos5l_slgcp_1`、
   `sg13cmos5l_inv_1` 的 blackbox 声明），两个用例改为先读它。
2. `tests/test_vexriscv_dft_soc.py` 的 raw CPU 用例：Icarus 不支持 PDK ICG 模型
   依赖 specify 块驱动 `delayed_*` 的写法，门控时钟恒为 X。测试现在写出一份只对
   `sg13cmos5l_slgcp_1` 补三条 `assign delayed_*` 的模型副本（`_simulatable_icg_model`），
   逻辑不变。

## 8. 未覆盖 / 下一步

1. **慢角收敛**：`grant[2]` 扇出锥需要 QoR 修复（更强的 buffer/size 组合、放松
   `MAX_FANOUT` 或把 ICG 的 CSR 解码从该锥上挪走），然后再跑一轮 route 验证。
2. **TCK 采样约束**：`tck_meta/tck_sync/tck_prev` 这条 TCK→sys 采样路径需要
   scoped `set_false_path`（或 `set_max_delay -datapath_only`），否则每角 1 条 hold
   违例。
3. **时钟门控检查**：flow 目前依赖 Liberty 的 `clock_gating_integrated_cell`
   语义，没有显式 `set_clock_gating_check`；门控 enable 的 setup/hold 需要单独确认。
4. **功耗口径限制**（沿用基线）：零延迟功能库投影，无 SDF/毛刺；四个 CRC kernel
   不驱动 UART/JTAG/MBIST，所以门控域在 ROI 内全程 idle —— 实测的是 idle 域的
   最好情况，UART/JTAG/MBIST 重的负载收益会小得多。
5. LVS、完整 SAT LEC、真实 ATPG、at-speed capture、IR drop 阈值检查仍未做
   （与 `docs/signoff_report.md` 的限制一致）。
6. 证据仍在 `/var/tmp`，本文件只记录数字与方法；VCD（约 10 GB）不入库。
