# 最终签核报告 — IHP SG13CMOS5L VexRiscv SoC

日期：2026-12-07
范围：RTL → DFT scan 插入 → OpenROAD PnR → 三角 STA → KLayout DRC → 签核证据

## 1. 结论

在下列范围内 **PASS**：

- **物理实现**：DRT 0 违例，最终 routing antenna violation 0，KLayout DRC 0。
- **时序**：fast/typ/slow 三角 setup/hold 全部为正，0 违例。
- **Scan**：3 520 个 SDFF 单链，SCE 全部为 `test_mode_scan_enable`，SCD 全串联，
  `chain.yml` 3 520 cell；顶层无 `scan_clk`。
- **MBIST**：March C- 控制器；`mbist_busy` 已改为 sys 侧 `run_active` 握手，
  消除 bist→sys 组合锥。
- **CDC**：bist→sys 准静态结果快照的 hold 检查以 scoped exception 取消，
  15 ns max-delay 保持有效。

**未覆盖/限制**（不是 PASS 项）：

- **LVS 未运行**：本 flow 跳过了 Magic/Netgen/Checker.LVS；投产前必须补。
- **ATPG**：83.90%（test-access idle 模型），不是可直接签核的制造 ATPG
  覆盖率；仍需真实 Chain 上的 `ValidateChain`/`DifettoTest` 与 idle-map 仿真。
- **final routed LEC**：未跑完整 SAT LEC；route/ECO 只做 buffer/size 操作，
  结构化 LEC 覆盖到 chain 网表。
- **IR drop**：只生成报告，未设阈值 checker；typ 下 VDD worst 0.542 mV（0.05%）。

## 2. 最终实现

| 项 | 值 |
|---|---|
| 最终 STA run | `build/ihp130/dft_pnr_g1za48bc/runs/dft_pnr_g1za48bc-sta-1796654018` |
| 物理视图 | `build/ihp130/dft_pnr_g1za48bc/runs/dft_pnr_g1za48bc-sta-1796642952/final/`（同一 ODB/GDS；DRC 0） |
| 工艺 | IHP SG13CMOS5L（1P2M，1.2 V） |
| Die | 1300 × 1100 µm = 1.430 mm² |
| Core area | 1.378 mm² |
| Instance area | 1.343 mm² |
| Core utilization | 54.7%（std-cell 43.1%） |
| 实例数 | 26 878（不含 fill/antenna）；89 662（含） |
| 扫描 flop | 3 520 SDFF |
| 功耗 | 17.08 mW @ typ, 25 °C |

最终视图（与 STA run 同一 ODB/GDS）：
`...-1796642952/final/odb/vexriscv.odb`、`...-1796642952/final/nl/vexriscv.nl.v`、
`...-1796642952/final/gds/vexriscv.gds`、
`...-1796642952/final/spef/nom/vexriscv.nom.spef`、
`...-1796642952/final/chain_yml/vexriscv.chain.yml`、
`...-1796642952/final/metrics.json`。

## 3. 时序签核

| corner | hold WNS | hold vio | setup WNS | setup vio |
|---|---|---|---|---|
| nom_fast_1p32V_m40C | +0.0700 | 0 | +1.3095 | 0 |
| nom_typ_1p20V_25C | +0.1553 | 0 | +0.8713 | 0 |
| nom_slow_1p08V_125C | +0.2980 | 0 | +0.1235 | 0 |

checker：`07-checker-setupviolations`、`08-checker-holdviolations`、
`09-checker-maxslewviolations`、`10-checker-maxcapviolations` 全部 PASS
（max slew/cap 未发现违例）。

## 4. 物理验证

- **DRT**：`dft_pnr_g1za48bc-eco-1796628890/01-openroad-detailedrouting`，
  最终 `Number of violations = 0`。
- **Antenna**：`route__antenna_violation__count = 0`；插入 99 个 antenna diode /
  108 个 antenna cell。
- **KLayout DRC**：`klayout__drc_error__count = 0`（`05-klayout-drc`）。
- **IR drop**（typ, 17.08 mW）：VDD average 0.152 mV，worst 0.542 mV（0.05%）；
  VSS 网络连通性检查通过。

## 5. DFT / Scan / MBIST

- SDFF 构成：3 405 功能 + 64 bypass_data + 51 observe = 3 520；
  非扫描 test-access DFRBPQ 569 个（308 `jtag_tck` + 9 `jtag_neg_clk` +
  184 `bist_clk` + 68 sys test-access）。
- 顶层端口 20 个，无 `scan_clk`；scan 由 ATE 驱动的系统时钟完成。
- `Difetto.TopologicalChain`：3 520 SDFF，SCE=`test_mode_scan_enable`，
  SCD 全串联，`chain.yml` 3 520 cell。
- MBIST：March C- 10N 序列，1024 words 共 11 266 cycles；结果快照在
  `run_done` 跨 2-FF 同步器后复制。`litex_tapeout/ip/mbist.py` 导出 sys 侧
  `run_active`，`gen_vexriscv_soc.py` 的 `test_mode.mbist_busy` 不再直接使用
  bist 域 `busy`。
- 回归：`tests/test_vexriscv_dft_soc.py` 19 项通过；DFT/MBIST 相关测试通过。

## 6. CDC hold exception

**before**：`mbist_ram_mbist_first_fail_phase[0]` →
`mbist_ram_mbist_fail_csr[10]`，fast hold -0.0804 ns、typ -0.0231 ns。

**after**：fast/typ/slow hold +0.0700/+0.1553/+0.2980 ns。

该总线是 bundled-data 快照：`run_done` 先过 2-FF 同步器，sys CSR 才采样，
整个 capture 窗口内保持静态，跨时钟 hold 不是协议要求。SDC 保留
`set_max_delay -ignore_clock_latency 15.0`（b2s）和 2.5 ns（s2b），只增加：

```tcl
set_false_path -hold -from [get_clocks {bist}] -to [get_clocks {sys}] \
  -through [get_pins -of_objects [get_nets {
    mbist_ram_mbist_errors[*] ... mbist_ram_mbist_failed
    mbist_rom_mbist_failed}]]
```

范围限定在 **10 个 bist 域源 net pattern**：ram/rom 的 errors、fail_bits_latched、
first_fail_addr、first_fail_phase（8 条总线）以及 `failed` 源位（2 个单 bit）。
`timeout_count` / `timeout_release_count` 是 **sys 域**计数器（`mbist.py` 的
`self.sync`），不属于 BIST snapshot，已从 exception 中移除；同步器输入、
sys↔sys 同步路径、SRAM 正常时序不受影响。

**Bus skew 实测**：`set_bus_skew` 在 OpenSTA 中不会形成检查（最终 SDC 中也没有
该命令），因此按 b2s max 路径的 slack 展布测量 payload arrival spread：
135 条 b2s max 路径，slack 13.60–14.61 ns，**spread 1.01 ns < 2 ns** 预算。
该测量与 15 ns max-delay 一起作为 CDC bundled-data 的签核证据。

**SYS→BIST 2.5 ns 审核**：该约束是 clock-to-clock 全域预算，实际 STA 路径不仅
包含 `grant→u_ram/u_rom/A_BIST_{MEN,WEN,REN}`（6 条 A_BIST 路径），还包含
sys→bist 的 start/abort/req 握手 flop（如 `_35386_/Q → _36489_/D`）。所有
s2b 路径都是准静态控制，没有功能数据；最差 slack +1.31 ns。该范围比最初
“grant 专用”描述更宽，已在此明确记录；本轮不改物理布局，后续 SDC 清理时
可选择把 2.5 ns 收窄到 A_BIST 控制引脚。

SDC generator 新增 `add_hold_through_false_path_constraint()`
（`litex_tapeout/build/asic.py`），generator 的声明在 `set_max_delay` 之后；
`tests/test_vexriscv_dft_soc.py` 断言 exception 是 scoped 的、包含 `failed`
且不含 sys 域 timeout 计数。ODB/GDS/网表/SPEF 未改，只重跑 STA。

## 7. LEC / ATPG

- **06↔09 LEC**：PASS，22 742 vs 22 742 cell，0 差异。
- **09↔chain LEC**：PASS，唯一差异是链尾 `_32756_.Q` 改名为 `scan_out`。
- **ATPG**（`nl2bench` + `quaigh atpg`，typ liberty）：2 090 条图样，
  检测 58 376 / 69 582 stuck-at fault，**83.90% coverage**。
  - A_DOUT 已从 BENCH 输入移除并固定 0，golden 输出逐位不变 → 片上 DOUT
    不再被 ATPG 依赖。
  - 154 个功能宏输入中 121 个有 observe flop；余 33 个是 ROM `A_WEN`/`A_BM`，
    在 cutaway 中为常数 0。
  - 覆盖率基于 `litex_tapeout.flow.test_access_idle`，当前实现是按 cell type
    把全部 `sg13cmos5l_dfrbpq_1` 的 Q 固定为 0；reset state ≠ scan-test
    operational state。68 个未扫描 sys-domain test-access FF 也收到 ATE scan
    clock，TestModeController 必须处于有效 scan owner 状态，不能仅凭
    reset-to-zero 证明 shift/capture 全程为 0。因此 83.90% 只是“当前 idle
    模型”的数字，不是制造签核覆盖率。

**下一步 idle-map（P0，仅 ATPG 模型，不改片上网表）**：将固定常数模型升级为
按 instance × phase 的状态映射：

```text
test_access_state_map.json
├── entry
├── shift
├── capture
└── exit
```

对所有测试阶段状态相同的 FF 组可继续用常量模型；状态变化的 FF 必须用
sequential model、独立测试模式或显式约束。验证顺序：ATE entry → scan shift
3 520 FF → scan capture（SCE=0）→ macro collar bypass/observe → pattern replay
（不 force 内部 SRAM DOUT 或任意 FF）→ 基于可执行 pattern 的 fault simulation
→ 对剩余 11 206 个未检测 fault 分类。

## 8. Signoff checklist

| 项目 | 结果 | 证据 |
|---|---|---|
| Scan replacement / chain | PASS（3 520） | `final/chain_yml/vexriscv.chain.yml` |
| Setup / hold（3 corners） | PASS（0 违例） | `01-openroad-stapostpnr/summary.rpt` |
| Max slew / max cap | PASS | checker 09/10 |
| DRT | PASS（0） | `01-openroad-detailedrouting` |
| Antenna | PASS（0） | `route__antenna_violation__count` |
| KLayout DRC | PASS（0） | `05-klayout-drc` |
| IR drop | 报告 | `02-openroad-irdropreport/irdrop.rpt` |
| LVS | **未运行** | flow 跳过 Magic/Netgen/Checker.LVS |
| MBIST | PASS（RTL/仿真） | `tests/`、`mbist.json` |
| LEC（pre-route） | PASS | 06↔09、09↔chain |
| LEC（final routed） | **未运行** | 需 eqy/商业 LEC |
| ATPG | 83.90%（idle 模型） | `quaigh` 结果；非签核覆盖率 |

## 9. 复现与依赖

- `deps/litex` 需要 `patches/litex-jtag-phy-create-domain.patch`
  （`JTAGPHY(..., create_jtag_domain=False)`）；未应用时
  `litex_tapeout/ip/asic_jtag.py` 会给出明确错误。
- 本轮只重跑 STA：从 `dft_pnr_g1za48bc-eco-1796628890/12-openroad-rcx/state_out.json`
  以 `--from OpenROAD.STAPostPNR` 启动；ODB/NL/SPEF 未改，GDS 由同一 ODB
  重新 streamout。
- 详细过程与约束见 [dft_integration.md](dft_integration.md) §25.16。

## 10. 距流片剩余工作

总体决策：**冻结当前物理 Core，不再做无必要的 ECO**；下一轮集中完成 LVS、
final netlist LEC、真实 ATPG replay 和多模式 STA。

| 剩余任务 | 优先级 | 是否需要重新 PnR |
|---|---|---|
| 冻结 final artifacts 和 hash | P0 | 否 |
| Final chain validation | P0 | 否 |
| Final routed LEC | P0 | 否 |
| Core LVS | P0 | 否 |
| Idle-map 验证及实际 ATPG replay | P0 | 原则上不需要 |
| Multi-mode STA | P0 | 原则上不需要 |
| JTAG → MBIST → Loader → CPU boot | P0 | 原则上不需要 |
| CDC exception 精确化 | P0 | 否（本轮已完成） |
| Scan/MBIST activity-based EMIR | P1 | 视结果 |
| 自动化 multi-corner ECO | P1 | 否 |
| Pad ring / Chip PnR | P0 | 是 |
| Chip-level LVS / STA / DRC | P0 | 是 |

本轮 CDC 精确化已完成的项：移除 sys 域 `timeout_count` /
`timeout_release_count`，加入 `failed` 源位；实测 b2s payload spread 1.01 ns
（< 2 ns）；记录 s2b 2.5 ns 的实际覆盖范围（A_BIST 控制 + start/abort/req
握手，最差 slack +1.31 ns）。
