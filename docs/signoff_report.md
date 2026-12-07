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
| Scan replacement / chain | 结构 PASS；功能移位 **PASS（方案 A ECO 后）** | `final/chain_yml/vexriscv.chain.yml`；见 §11.3、§11.8 |
| Setup / hold（3 corners） | PASS（0 违例） | `01-openroad-stapostpnr/summary.rpt` |
| Max slew / max cap | 冻结 core 存在既有违例（slow corner 93 slew / 22 cap）；方案 A 未新增 | checker 09/10；见 §11.8 |
| DRT | PASS（0） | `01-openroad-detailedrouting` |
| Antenna | PASS（0） | `route__antenna_violation__count` |
| KLayout DRC | 冻结 core PASS（0）；ECO 版图 **PASS（0）** | `05-klayout-drc`；§11.8 |
| IR drop | 报告 | `02-openroad-irdropreport/irdrop.rpt` |
| LVS | **PASS（ECO abstract，26982 devices / 26949 nets，唯一匹配）** | Magic 抽象提取 + Netgen，见 §11.7、§11.8 |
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

## 11. Final chain validation（P0，2026-12-07）

### 11.1 Final artifact freeze

`build/ihp130/dft_pnr_g1za48bc/runs/dft_pnr_g1za48bc-sta-1796642952/final/`
下签核文件的 SHA-256：

| 文件 | SHA-256 |
|---|---|
| `odb/vexriscv.odb` | `ce0bc2f4fefecf65cc4f6876e8c32481ef04fa940bdb9607685cf4acb88ca91f` |
| `nl/vexriscv.nl.v` | `b568aefb31a7e2fc51c00a5ac61ca0de966af729c59f68ac6d98edfc18e3dcc7` |
| `gds/vexriscv.gds` | `6c3df1a8f86d42964b22eb4bdebf844894631b8da63c0ab28b657db5fe741f30` |
| `spef/nom/vexriscv.nom.spef` | `1e2b0acd2bb5991f371c3493fc61a6c2efbcb8ffee051277143da50443ef660a` |
| `chain_yml/vexriscv.chain.yml` | `8ddfeb0311668b58a68283a4253a43e20d844b47dd55185fac4b02d36e9d4f89` |
| `metrics.json` | `301013f90f12dc4d1e2b405b3a4ed1d1a8c4eb500fd8056a4eafa395933631f8` |
| `def/vexriscv.def` | `0a65937a19470df4ac5f1e3c28815a7c7783813b05d1014fa96a198c256b9743` |
| `cut_nl/vexriscv.cut_nl.v` | `b1b5774aa0f87a3ce49bdabbceb7319e6cf7ee1177f53f54883c020d51c12551` |

### 11.2 结构校验

对最终 NL 逐级追踪（缓冲器/反相器/`dlygate4sd3` hold cell 视为直通）：

- `chain.yml` 1 条链、3 520 stage、实例名唯一；
- 最终 NL 恰好 3 520 个 `sg13cmos5l_sdfrbpq_1`，与 chain.yml 集合完全一致；
- 链首 `_34450_.SCD` 经 `input6635` 到 `scan_in`；
- 3 519 个相邻级 `SCD(next) == Q(prev)`，0 处断裂；
- 末级 `_35727_.Q` 经 `output6638` 到 `scan_out`；
- 3 520 个 `SCE` 根全部为 `test_mode_scan_enable`，0 个例外；
- 3 520 个 `CLK` 根全部为 `sys_clk`，0 个例外。

**结构结论：PASS。**

### 11.3 功能移位自检

用 PDK 自带单元模型（`specify` 延迟网络短接）在最终 routed NL 上仿真：

- 释放 `jtag_trst_n` 并给 `jtag_tck` 时钟（复位同步器需要两个 TCK 沿释放）；
- 进入 `test_mode=1`、`scan_enable=1`，等待 64 个 `sys_clk`；
- 将 3 520 位 `pattern[i] = (i % 3 == 0)` 依次移入，再移出比较。

| 运行 | 结果 |
|---|---|
| 强制 `test_mode_scan_enable = 1`（诊断） | 3 520/3 520 bit 正确，**0 mismatch** |
| 不强制（签核运行） | 3 520/3 520 mismatch，`scan_out = x` |

强制 SCE 的结果证明链的物理连接、顺序和单元模型都是正确的；不强制的结果
说明**链的 shift enable 控制本身不可用**。

### 11.4 根因：SCE 组合依赖被扫描状态

`SCE` 来自 `test_mode_scan_enable`（`TestModeController.scan_enable`），
其组合扇入包含 25 个触发器，全部在链中：

- `test_mode_fsm_state[0..2]`（链位置 1229–1232）；
- `test_mode_owner_mode[0..2]`、`test_transport_owner[0..1]`
  （链位置 1221–1223、1270–1271）；
- `pad_test_request_scan_session`（1269）、`test_mode_mbist_start_pulse`（未扫描）、
  `jtag_request_*`（889–1283）、`dft_dft_*_sync`（1203、1272）、
  `mbist_*_run_active`（未扫描）、`mbist_start_sync`（892）等。

只要这些 stage 收到扫描数据，`fsm_state`/`owner_mode`/`scan_session` 就可能
离开 ACTIVE，`scan_enable & (fsm_state == ACTIVE) & scan_owner` 随之为 0，
链在移位中途停止。仿真中 SCE 在进入 ACTIVE 前为 `x`，因此签核运行连第一位
都无法移入。这不是 reset-to-zero 能证明的状态：`test_mode_fsm_state` 的
`RESET_B` 在综合后是 tiehi（无复位），其 `no_scan` 属性在 multi-bit reg 上
丢失，最终被 `sdfrbpq` 替换并纳入链。

`test_mode_scan_enable` 作为**SRAM collar** 的 shift enable 是合理的（collar
bypass 只在 scan owner 下加载）；把它同时绑定为**功能链**的 SCE 则与
“扫描控制器自身也在链中”不自洽。

### 11.5 第二个 ATE entry 条件

链位置 1358/1359 的 `_35738_`/`_36848_` 的 `RESET_B` 由
`litex_tapeout_reset_sync_1.sync`（JTAG 域复位同步器）参与的组合逻辑驱动。
若 `jtag_trst_n` 保持低或 `jtag_tck` 不跳变，这两个 stage 被复位为 0，链在
1359 处断开。ATE 测试流程必须：

- 释放 `jtag_trst_n`，并在 scan 全程提供 `jtag_tck`（至少两个沿完成释放）；
- 或在后续 DFT 修复中把这部分复位改接到 `test_reset` 控制的 scan reset 树。

### 11.6 需要的修复

| 方案 | 内容 | 物理影响 | 评价 |
|---|---|---|---|
| A（推荐） | 功能链 SCE 改绑 `scan_enable` pad；SRAM collar 继续用 owner-qualified `test_mode_scan_enable` | 仅改 SCE 广播网络的驱动/布线，不动 placement | 与“控制器在链中”自洽；capture 时 pad 拉低即可 |
| B | 把 25 个控制器/握手 flop 从链中排除，并给 FSM 一个确定的复位 | 链重新 stitching + 控制器复位逻辑 | 保留 owner 门控，但工作量和风险更大 |

在方案 A/B 实施前，3 520 级链的“结构 PASS”不能转化为可执行的 scan test；
§7 的 83.90% ATPG coverage 仍然只是 idle 模型数字。

### 11.7 Core LVS（abstract）

flow 的 `RUN_LVS` 为 false，本轮用 PDK 工具链直接补跑：

- **版图侧**：`Magic.SpiceExtraction` 的 abstract 模式（`MAGIC_EXT_ABSTRACT=1`,
  `MAGTYPE=maglef`），从最终 `def/vexriscv.def` + tech/stdcell/SRAM LEF 提取，
  标准单元与 SRAM 宏按 LEF blackbox；
- **原理图侧**：最终 `pnl/vexriscv.pnl.v`（带电源的 Verilog）+ PDK
  `sg13cmos5l_stdcell.spice`；
- **比较**：`netgen -batch lvs ... -blackbox -json`，PDK
  `ihp-sg13cmos5l_setup.tcl`。

结果：

```text
Circuit 1 contains 26983 devices, Circuit 2 contains 26983 devices.
Circuit 1 contains 26950 nets,    Circuit 2 contains 26950 nets.
Final result: Circuits match uniquely. LVS Done.
```

**结论：PASS（connectivity-level / abstract LVS，26983 devices、26950 nets）。**
宏内部版图未做晶体管级提取，SRAM 以 blackbox 比较；这与 flow 默认的
`MAGIC_EXT_ABSTRACT=true`、`LVS_INCLUDE_MARCO_NETLISTS=false` 语义一致。
完整晶体管级 LVS（含 SRAM 位单元）仍需 PDK 的 extract tech 支持后补跑。

### 11.8 方案 A：物理 ECO 实施与验证（2026-12-08）

用户批准方案 A 后执行。范围限定为**仅金属层 ECO**：不改 placement、不增删
标准单元/SRAM、不改端口，只把 3 520 级功能链的 SCE 广播根从
`test_mode_scan_enable` 改绑到 `scan_enable` pad 输入缓冲后的 `net6`。
SRAM collar 继续使用 owner-qualified shift。

#### 11.8.1 网表与合同变更

- 删除原 SCE 组合驱动 NOR2 `_19839_` 及其输出网 `test_mode_scan_enable`；
  `fanout7274/A`（SCE buffer tree 根）改接 `net6`；
- 3520 个 `sdfrbpq_1` 的 `SCE` 根由 `net7274`（`fanout7274/X`）继续广播，
  因此全部 3 520 级同时切换到 pad 使能；
- `flow/dft_run.py`：`scan_enable_wire` 默认值改为 `"scan_enable"`，
  pad 绑定成为合同默认；`flow/dft.py` DFT-015 说明与测试同步更新。
  源码提交：`dft: bind functional chain SCE to scan_enable pad`。

#### 11.8.2 布线拓扑

电源网格约束：TopMetal1 为水平方向 45 条全宽电源条带（VDD/VSS 交替，
y = 25 120 + 50 000·k / 31 120 + 50 000·k），Metal4 为竖向电源条带
（x = 15 760 + 50 000·k / 18 760 + 50 000·k，每对间距 3 µm，对间空隙约 45 µm）。
TopMetal1 竖直穿越会短接 VDD/VSS（第一版方案已实际触发，被 LVS 捕获后废弃）。

最终路径（全部在既有电源条带空隙内）：

| 段 | 层 | 坐标/长度 |
|---|---|---|
| 起跳 | Via3 | (926 400, 44 520)，接 `net6` 既有 Metal3 末端 |
| 竖直 | Metal4 | x=926 400，y=44 520→207 060，162.5 µm；DEF 同层 0 交叉 |
| 横向 | TopMetal1 | y=207 060，x=926 400→971 520，45.1 µm；位于 181 120/225 120 条带之间 |
| 下行 | TopVia1 + Via3 + Via2 | (971 520, 207 060) |
| 原短路径 | Metal2 | (971 520,207 060)→(971 520,216 000)→(971 040,216 000)→(971 040,217 140) |
| 入 pin | Via1_XY | (971 040, 217 140) → `fanout7274/A` Metal1 |

DEF 必须以“**每层独立 path，端点最多一个 via**”写出。单条跨层 path
（`Metal3 … Via3 … TopVia1 … TopVia1 Via3 Via2 …`）会被 Magic 的 DEF
reader 误解析：LVS 将 `net6` 与相邻 `_13957_` 合并，报假短。改为
`NEW Metal4` / `NEW TopMetal1` / `NEW Metal3` / `NEW Metal2` 独立 path 后，
LVS 唯一匹配；两种 DEF 流出的 GDS 在 M1–TopMetal1 上 XOR 完全一致（0 差异）。

#### 11.8.3 验证结果

| 项目 | 结果 | 证据 |
|---|---|---|
| 结构（ECO 后） | **PASS**：3520 个 `sdfrbpq_1`，SCE 根追溯 3520/3520 到 `scan_enable` pad | 本机 NL 追踪；`fanout7274.A=net6`、`input6.A=scan_enable` |
| 功能移位（不强制 SCE） | **PASS**：3 520/3 520，0 mismatch | `build/ihp130/eco_scan_enable/chain_shift_eco.log` |
| abstract LVS | **PASS**：26982 devices / 26949 nets，Circuits match uniquely | `build/ihp130/eco_scan_enable/lvs_branch.rpt` |
| Antenna（net6、net7274） | **PASS**：0 net / 0 pin violations | `build/ihp130/eco_scan_enable/antenna_eco.log` |
| STA slow corner | **PASS**：WNS=+0.1235 ns，TNS=0；net6/fanout7274 不在 max slew/cap/fanout 违例表 | `build/ihp130/eco_scan_enable/sta_eco.log` |
| KLayout DRC（deep） | **PASS**：0 violations（327 类检查，KLayout 0.30.7，8 threads，1218.6 s） | `build/ihp130/eco_scan_enable/drc_eco.lyrdb` |

STA 说明：在签核 SPEF 基础上追加新分支的增量 RC（约 21 fF / 170 Ω，
由 Metal4 162.5 µm + TopMetal1 45.1 µm + Metal2 10.6 µm + via stack 估算）。
`input6/X` slew 0.188 ns，`fanout7274/X` slew 1.04 ns；SCE 网络在 STA 中仍为
unconstrained（与 ECO 前一致），因此新线不改变任何 setup/hold 路径。
冻结 core 原有的 93 slow-corner max-slew / 22 max-cap 违例不因本 ECO 增加。

#### 11.8.4 ECO artifacts（`build/ihp130/eco_scan_enable/`）

| 文件 | SHA-256 |
|---|---|
| `vexriscv_eco_branch.odb` | `f228a3b1768fd0eea422d6f5d0b2db4562f5c1f1ff2f181f9a919e09e871b875` |
| `vexriscv_eco_branch.def` | `f6579baafbb0642ef54fd75af703c627863921ae0a97afcee4c9f729accde819` |
| `vexriscv_eco_branch.nl.v` | `19593c0bce9517f8cdf0110bb24070d1af0f5d4e11af0ae2ee7a8b594d775915` |
| `vexriscv_eco_branch.pnl.v` | `fd564b0114f1c7038c69fa3ac0df644e6951f458d037d6d264c72a0bf7c99115` |
| `vexriscv_eco_v2.gds` | `79c5da69db776c8fef40e459f9454858a3cbac77f09378b01ddfc13e726c320e` |

LVS 对比：改前 26983 devices / 26950 nets；ECO 删除 1 个 NOR2 与 1 个网，
改后 26982 devices / 26949 nets，版图与原理图两侧一致。

#### 11.8.5 遗留

- 本 ECO 只修复“SCE 可移位”；真实 ATPG replay、idle-map、final routed LEC、
  multi-mode STA（shift/capture/MBIST/loader）仍未完成，见 §10；
- ECO 未重跑 RCX；STA 使用原签核 SPEF + 手工增量 RC。若后续要求 formal
  signoff，可在 ECO ODB 上重跑 RCX 与三角 STA。
