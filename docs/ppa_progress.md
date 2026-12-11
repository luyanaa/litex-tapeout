# PPA 优化进度：post-fix 基线 + ICG 时钟门控对比

日期：2026-12-09（round 1）／2026-12-10（round 2、3 与同 QoR 基线重跑）
范围：`ec05e2d` 的 post-fix RTL（shared bus + transaction arbiter）与新 ICG 电源修订，
同一 1300 × 1100 µm 版图、同一工艺角、同一组全局布线 override。
round 2/3 只改约束与流程开关（§4.4），没有改 RTL 结构。
**这不是签核报告**：没有封装/板级负载模型、没有 SDF 毛刺功耗、没有硅验证、没有
完整多模式 STA。

证据根目录：`/var/tmp/litex_postfix_ppa_GNU7IVNg`（原始产物，未入库，见 §6 复现）；
可复核的紧凑记录已复制到 `docs/ppa/`（见 `docs/ppa/README.md`）。

## 1. 结论

| 方案 | 面积 | 时序 | 功能功耗 | 结论 |
|---|---|---|---|---|
| post-fix 基线（shared bus + transaction arbiter） | 1.430 mm² die，stdcell 0.4705 mm² | fast/typ 正，slow −0.352 ns（1 条 MBIST max-delay 路径） | 11.72–12.35 mW（ROI） | 已量化，作为对比基线 |
| sparse / local-return 互连 | +1.47 % / +0.54 % | cell-only 诊断明显更差 | 未测 | **否决**，保留 shared bus |
| ICG 时钟门控（`dft` + `uart` 域），round 1 | +0.70 %（active incl. macros），stdcell +1.11 % | **慢角 setup −4.678 ns（86 条）**，hold 1 条 TCK 同步器违例 | **−25.9 … −26.3 %**（门控域 idle） | 功能/DFT/功耗已验证，时序未闭合 |
| ICG + QoR 修复，round 3 | 同 QoR 基线 +0.94 %（+4 549 µm² / +200 cell），wirelength −1.1 % | **三角收敛**：setup +1.547 / +1.020 / **+0.047**，hold +0.125 / +0.190 / +0.298，TNS 全 0 | **−26.06 … −26.51 %**（同 QoR 重测，四个 workload） | **建议采纳**：时序闭合、面积 +0.94 %、功能功耗降约 26 % |
| ICG + 寄存 CSR 桥，round 5 | 同 QoR 基线 +2.03 %（+9 863 µm² / +353 cell），wirelength +0.43 % | setup +1.593 / +1.113 / **+0.311**，hold +0.093 / +0.181 / +0.288，TNS 全 0；`sys` 组 +0.047 → **+1.431** | **−25.11 … −25.61 %**（四个 workload 重测；比 round 3 高 1.2–1.3 %） | **采纳**：把唯一一天几十 ps 的临界组换掉，代价 +1.09 % 面积 / +1.2 % 功耗（见 §4.6） |

一句话：sparse 互连被判负；ICG 方向的功能/DFT 早已验证，真正的阻塞点是 QoR 约束缺失
而不是门控逻辑本身——把 design-wide transition 限值放进 SDC 并打开 post-GRT design
repair 后，ICG 在三个角 setup/hold 全收敛（基线 setup 收敛，但 fast/typ 各 3 条
hold 违例，见 §4.5 与 §8.4）；ICG 付 +0.94 % 面积换来门控域
idle 时 **−26.06 … −26.51 %** 的功能功耗（同 QoR 网表实测，四个 workload、两个
Liberty 视图），wirelength 反而少 1.1 %。

### 1.1 三轮实现对照（同一 floorplan、同一组 GRT override）

| 轮次 | 约束/流程差异 | 慢角 setup WS | 慢角 setup 违例 | hold 最差 | stdcell 面积 |
|---|---|---:|---:|---:|---:|
| round 1 | 无 transition 限值（Liberty 2.5074 ns），无 post-GRT repair | −4.678 | 86 | −0.648 | 475 719 µm² |
| round 2 | SDC `set_max_transition 0.500` | −2.597 | 3 | −0.024 | 487 021 µm² |
| round 3 | round 2 + `RUN_POST_GRT_DESIGN_REPAIR=true` + TCK hold 例外 | **+0.047** | **0** | +0.298 | 487 326 µm² |
| round 5 | round 3 + 寄存 Wishbone→CSR 桥（§4.6） | **+0.311**（最差组转为跨域 `path delay`） | **0** | +0.288 | 492 640 µm² |
| 基线（同 round 3 QoR） | 同上，无 ICG | +0.248 | 0 | −0.148 | 482 777 µm² |

## 2. post-fix 基线

物理视图：`rtl/runs/postfix-route-grt020-allow`（fresh routing + fresh RCX），
完整记录见 `docs/ppa/ppa_baseline_report.md` 与 `docs/ppa/{physical,timing}.json`。
本节数字是**旧约束**下的冻结基线（没有 design-wide transition 限值、没有 post-GRT
repair）；同 QoR 重跑的基线在 §4.5（`rtl/runs/base-route-mt05`，面积 482 777 µm²）。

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

round 1（无 transition 限值、无 post-GRT repair）：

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

结论（round 1 当时）：ICG 本身的代价是面积 `<1 %`，不是慢角失败的直接原因；慢角失败
来自被 ICG 新增 CSR 解码/活动逻辑加深的同一条 `grant` 扇出锥，以及一条未约束的 TCK
采样路径。两者都需要一轮 QoR/约束修复。三轮修复后的结果见 §4.4，最终对照见 §4.5。

### 4.4 QoR 修复：三轮才闭合（round 2 / 3）

这一节记录的是**流程质量问题**，不是门控逻辑问题。三个根因依次暴露：

**(1) design-wide transition 限值从未生效。**
`MAX_TRANSITION_CONSTRAINT` 在 LibreLane 里只被写进它的 fallback SDC；本设计自带
`PNR_SDC_FILE`/`SIGNOFF_SDC_FILE`，`_SDC_IN = PNR_SDC_FILE or FALLBACK_SDC` 只会
读设计自己的文件，于是该变量**完全空转**（run 的 `config.json` 里是 0.5，STA 里没有
任何 `set_max_transition`）。此时 resizer 只能按 Liberty 的 `max_transition` 工作，
而 sg13cmos5l 把它写成自己 delay 表的**最后一个 index（2.5074 ns）**——等于不设限。
后果不是"少修几条"，而是拓扑变了：`grant[2]` 这种跨 die 的高扇出控制网被 repair
拉成 24 级 `sg13cmos5l_buf_1` 串（慢角每级约 0.46 ns，输出 slew 0.3–2.1 ns），
`grant[2]` 锥在 20 ns 周期里要 23.2 ns。
修复：由生成的 SDC 发 `set_max_transition 0.500 [current_design]`
（`ASICPlatform.add_max_transition_constraint`），设计侧的数值单点在
`gen_vexriscv_soc.MAX_TRANSITION_NS`，profile config 的
`MAX_TRANSITION_CONSTRAINT` 由 `tests/test_vexriscv_soc.py` 比对防止漂移。
0.5 ns = 20 ns 周期的 2.5 %，仍落在 Liberty 0.0186–2.5074 ns 的表内。
效果：repair design 从"43 条 slew 违例 / 655 buffer 分在 69 个网"变成
"822 条 / 3 231 buffer 分在 918 个网"（不再堆长链）；慢角 setup 违例 86 → 3。

**(2) 剩下 3 条不在 reg-to-reg，而在宏控制脚。**
违例全在 `path delay` 组（sys→bist 2.5 ns 预算）：
`mbist_ram_bist_grant` → `u_ram/A_BIST_WEN|A_BIST_EN|A_BIST_REN`。根因是 post-route
寄生：一条约 1.5 mm 的控制线带 0.30 pF 负载，宏脚 slew 2.66 ns，而 SRAM liberty 在
该 slew 下的 setup time 外推到 −2.70 ns——slack 由 slew 主导，不是逻辑级数。
pre-route 的 `repair_design` 用 placement 估计看不到真实长线，修不掉。
修复：打开 `RUN_POST_GRT_DESIGN_REPAIR=true`（`DifettoPNR` 继承 `Classic`，该步默认
关；`run_physical*.py` 已有 `--override` 通道）。效果：慢角 3 → 0，三角全收敛。

**(3) TCK→sys hold 例外不能靠网名闭包。**
round 1 的 `jtag_tck → tck_meta` 同步器是 2-FF 结构，第一级是**有意的异步采样**，hold
不是协议要求（MTBF 是第二级的事）。但用 `-through [get_nets {tck_meta_d}]` 之类的
网名选不中：合成会把 alias wire 并进 launch 网、寄存器输入网被重命名
（实际路径落在 `_02751_`），例外静默失效。最终写成 clock-pair
`set_false_path -hold -from [get_clocks {tck}] -to [get_clocks {sys}]`：只豁免 hold，
setup 与任何 `set_max_delay` 仍然生效，这也是映射后仍成立的最窄形式。

**(4) 两个后续实验的负结果（round 4）。**

*post-GRT timing resizer*（`RUN_POST_GRT_RESIZER_TIMING=true`，hold margin 0.2 ns、
setup margin 0.05 ns）：hold 确实修好了（fast/typ/slow +0.161/+0.272/+0.448，原来
+0.125/+0.190/+0.298），但**绑定角被打穿**：慢角 setup 从 +0.047 掉到 **−0.594 ns**
（typ +1.020 → +0.469），cell 数 +234。原因是这一步在它分析的那个角上按 0.05 ns 边距
重定尺寸并删 buffer，删掉的正是慢角需要的那部分。这个 20 ns 周期里慢角才是约束角，
所以该步在 profile 里显式关掉（`RUN_POST_GRT_RESIZER_TIMING: false`），理由写在
`flow/ihp130/vexriscv/config.yaml`。基线侧的 3 条 hold 违例因此仍留作 open item。

*`MAX_FANOUT_CONSTRAINT` 16 → 32*：netlist 统计完全相同（3 874 buffer / 2 993
`fanout*`，`grant[1]` 主干 3 级、`grant[2]` 4 级），说明 repair 在这条锥上不是被
fanout 驱动的。顺带纠正 round 1 的一个假设：那 37 个 `buf_1` **不是一条 30 级以上的
主干**，而是沿这条 16 级逻辑路径分布的 **2–4 级短串**（repair 之后的净表里
`grant[1]` 主干只有 2–3 级）。也就是说 ICG 的 3.8 ns 代价是"锥上多挂了 7 个
repeater"，不是"链变长"，旋钮调不回来。

### 4.5 同 QoR 的 ICG 与基线对照（round 3）

两者同一 floorplan、同一组 GRT override、同一 `set_max_transition 0.500`、同样打开
post-GRT design repair；差异只有 ICG 本身。数据见 `docs/ppa/ppa_comparison_mt05.json`。

| 指标 | 基线 | ICG | 差 |
|---|---:|---:|---:|
| stdcell 面积（route） | 482 777 µm² | 487 326 µm² | **+0.94 %**（+4 549 µm²） |
| stdcell 实例 | 27 708 | 27 908 | +200 |
| wirelength | 1 475 370 µm | 1 459 141 µm | **−1.10 %** |
| DRC / 天线违例 | 0 / 0 | 0 / 0 | — |
| setup WS fast / typ / slow | +1.568 / +1.077 / +0.248 | +1.547 / +1.020 / +0.047 | −0.02 / −0.06 / −0.20 ns |
| hold WS fast / typ / slow | −0.148 / −0.078 / +0.070 | +0.125 / +0.190 / +0.298 | ICG 更松 |
| 最差组（slow） | `path delay` +0.248 | `sys` +0.047 | — |

同一套网表的四个 CRC workload 功能功耗（`docs/ppa/power_mt05.json`，口径与 §5
完全一致：routed VCD → activity → OpenSTA）：

| 视图 | workload | 基线 | ICG | Δ |
|---|---|---:|---:|---:|
| original | crc16_sram_seed1 | 11.724 mW | 8.617 mW | **−26.50 %** |
| original | crc16_sram_seed2 | 11.718 mW | 8.611 mW | −26.51 % |
| original | crc32_rom_seed1 | 11.915 mW | 8.808 mW | −26.08 % |
| original | crc32_rom_seed2 | 11.921 mW | 8.814 mW | −26.06 % |
| measured_ties | crc16_sram_seed1 | 12.125 mW | 8.918 mW | −26.45 % |
| measured_ties | crc32_rom_seed2 | 12.284 mW | 9.076 mW | −26.11 % |

crc16_sram_seed1 的分组增量（original，ΔmW）：`clock_tree` −0.818、`uart` −0.767、
`loader` −0.570、`mbist` −0.492、`jtag` −0.377、`unattributed` −0.070、
`test_control` −0.013；反向只有 `shared` +0.007、`cpu_rf` +0.002。合计 −3.106 mW。

把 round 1 与 round 3 放在一起看：QoR 修复让**两侧**都变慢一点也变耗一点
（基线 11.630 → 11.724 mW，ICG 8.574 → 8.617 mW），因为多了约 2 000–2 700 个
buffer；但比值几乎没变（−26.3 % → −26.5 %），也就是说 §5 的收益不是靠"少修 slew"
换来的。

两点必须说清：

- ICG 的真实时序代价在 `sys` 组（arbiter grant → CSR 解码 → bank 写使能）：
  基线 3.822 ns → ICG 0.047 ns，少了 3.8 ns 余量；这是门控唤醒解码（每 bank 一个
  地址比较 + `re|we`）挂在同一条高扇出控制锥上的结果，不是面积换来的。round 5 已经把
  这条锥一分为二（寄存 CSR 桥，§4.6），该组余量回到 +1.431 ns。
- 基线在 fast/typ 有 3 条 **hold** 违例（`_36317_`/`_36318_` → `_35284_`/`_35290_`，
  以及一条到 `SCD` 的扫描路径），ICG 没有。这与门控无关：两轮都没打开 post-GRT 的
  **timing resizer**（`RUN_POST_GRT_RESIZER_TIMING`），post-CTS 的 hold 修复在真实
  RCX 下不够。要宣称"同 QoR 双方都干净"，还得把这一步也打开重跑。

### 4.6 寄存 Wishbone→CSR 桥（round 5）：把 sys 组那条锥一分为二

§4.5 把 ICG 的时序代价定位到 `sys` 组（同一端点 3.822 → 0.047 ns）。round 5 从根上处理它。

**根因不是门控逻辑，而是桥的组合特性。** LiteX 的 `SoCCore._finalize_bus` 只在 SoC 带 SDRAM
控制器时才把 Wishbone→CSR 桥做成寄存版本（`with_register = hasattr(self, "sdram")`，见
`deps/litex/litex/soc/integration/soc.py`）。本设计没有 SDRAM，于是 `Wishbone2CSR` 用
`register=False`：`csr.adr`/`re`/`we` 直接由总线互连驱动，`arbiter grant → 总线 mux → CSR 地址
解码 → bank 写使能` 是**一条**组合锥。round 3 的慢角最差路径就是它——16 级逻辑 + 37 个 buffer、
余量 +0.0465 ns；同一端点在没有门控的基线里是 16 级逻辑 + 30 个 buffer、+3.8218 ns
（`docs/ppa/round5_csrreg.json` 的 `groups_slow`）。也就是说门控唤醒解码（每 bank 一个地址比较
+ `re|we`）挂在这条锥上多花了 7 个 buffer，再叠加更差的 `grant` 起始点（基线 `grant[2]`、
round 3 `grant[1]`），才有那 3.8 ns。

**改动**（`examples/gen_vexriscv_soc.py::_finalize_bus`）：调用父类期间临时设置 `self.sdram`，
让 LiteX 走它自己已有的 `register=True` 分支，调用结束后立刻从 `__dict__` 里删掉该属性——
DMA 端口辅助函数会解引用 `self.sdram.crossbar`，这个属性不能留到 finalization 之后。没有新增
自定义 RTL，用的就是上游那条寄存器级。代价是每次 CSR 访问多一个 Wishbone 等待周期（固件只
轮询 ACK）。

**验证**：

- 单元/结构：`pytest tests/` 668 passed / 10 skipped / 2 个已知 nix-shell 链接错误，与改动前一致。
- 功能：`tests/test_vexriscv_dft_soc.py` 21 passed（含 Icarus 跑 RISC-V 固件）。但 CSR 覆盖
  只有"发生过一次"：固件里的 `0x10000300` / `0x1000030c` 落在 **SRAM** 区（`rom 0x0`、
  `sram 0x10000000`、`csr 0xf0000000`，UART bank 基址 `0xf0002800`），CSR 仅由 testbench
  的 `dbus_adr >= 0x3c000000` 计数要求非零——具体寄存器、读写方向、读回值都没有断言。所以桥
  改动的证据目前是结构性的（生成的 Verilog 多一级寄存器 + 上游 `Wishbone2CSR(register=True)`
  的握手语义）加这条"至少走通一次"的仿真；**缺少**针对 CSR 读写时序的用例，列在 §8.4。
- 链：`csrreg-chain` 链长 **3 602**（round 3 是 3 552，+50 = 桥内寄存器），全链 shift 0 mismatch。
- 布图：`csrreg-route`（1 h 45 min），DRC 0、天线违例 0、TNS 全 0。

| 指标 | round 3（ICG） | round 5（ICG + 寄存 CSR 桥） | 差 |
|---|---:|---:|---:|
| 慢角 setup WS | +0.0465 | **+0.3111** | +0.2646 |
| 慢角最差组 | `sys` +0.0465 | `path delay` +0.3111 | `sys` 组 → **+1.4305** |
| typ / fast setup WS | +1.0200 / +1.5469 | +1.1125 / +1.5931 | +0.09 / +0.05 |
| hold fast / typ / slow | +0.125 / +0.190 / +0.298 | +0.093 / +0.181 / +0.288 | −0.03 / −0.01 / −0.01 |
| stdcell 面积 | 487 326 µm² | 492 640 µm² | **+1.09 %** |
| stdcell 实例 | 27 908 | 28 061 | +153（repair buffer +86、clock buffer +13） |
| wirelength | 1 459 141 µm | 1 481 681 µm | +1.55 % |
| 扫描单元 | 3 552 | 3 602 | +50 |

机制证据：`sys` 组最差路径余量 +0.0465 → **+1.4305 ns**，并且它在三个角都不再是最差组——慢 /
typ / fast 的最差组都变成跨域的 `path delay`（`mbist_*_bist_grant` → SRAM BIST 端口，2.5 ns
`max_delay`，余量 +0.311）。剩下的瓶颈已经不是"单周期穿过总线 + CSR 解码"，而是 MBIST 授权跨到
`bist` 域那一段（§8.1）。

代价：面积 +1.09 %、wirelength +1.55 %。功能功耗按 §5 的同一配方重测（routed ODB + 同轮
SPEF，routed VCD → activity → OpenSTA，两个 Liberty 视图）：

| workload | 视图 | round 3 | round 5 | Δ |
|---|---|---:|---:|---:|
| crc16_sram_seed1 | original | 8.6171 mW | 8.7226 mW | **+1.22 %** |
| crc16_sram_seed2 | original | 8.6113 mW | 8.7168 mW | +1.23 % |
| crc32_rom_seed1 | original | 8.8084 mW | 8.9224 mW | +1.29 % |
| crc32_rom_seed2 | original | 8.8140 mW | 8.9278 mW | +1.29 % |
| crc16_sram_seed1 | measured_ties | 8.9182 mW | 9.0274 mW | +1.22 % |
| crc16_sram_seed2 | measured_ties | 8.9203 mW | 9.0295 mW | +1.22 % |
| crc32_rom_seed1 | measured_ties | 9.0747 mW | 9.1919 mW | +1.29 % |
| crc32_rom_seed2 | measured_ties | 9.0765 mW | 9.1934 mW | +1.29 % |

对基线仍是 **−25.11 … −25.61 %**（original）/ −25.16 … −25.55 %（measured_ties）。+1.2–1.3 %
比面积 +1.09 % 略高，符合"多出来的 50 个 sys 触发器每个周期都在跳"的预期；这部分代价与
§4.5 的 −26 % 收益相比可以接受，但它确实把门控收益压缩了约 1 个百分点。

round 5 的净收益是余量：慢角 setup +0.047 → +0.311，`sys` 组 +0.047 → +1.431，设计不再有
一天几十 ps 的临界组。

### 4.7 UART 门控的唤醒条件与裕量

评审提出：`uart_activity` 里的 `uart.source.valid` 是**接收**侧信号，因此 CPU 连续写 TX FIFO
之后、不再访问 UART 时，时钟可能在发送途中关闭，13-bit 保持窗口（8191 cycles = 163.8 µs）挡不住
两个字节（173.6 µs）。核对 pinned LiteX（`deps/litex/litex/soc/cores/uart.py`）后，前提不成立，
但它指向一个真实的隐性耦合：

- `UART.source` 是**发送**方向：`tx_fifo.source.connect(self.source)`，再
  `self.source.connect(phy.sink)`；接收方向是 `phy.source.connect(self.sink)` →
  `sink.connect(rx_fifo.sink)`。所以 `uart.source.valid` 的含义是"TX FIFO 输出有字节待发"，
  只要 FIFO 非空就一直是 1 —— 一次写入 16 字节的突发不会跑出保持窗口，FIFO 深度与窗口长度无关。
- 没有任何电平信号覆盖的只有两段：**尾帧**（FIFO 排空后 PHY 还在移最后一个字节，10 bit = 4340
  cycles @ 115200/50 MHz）和**接收帧内最长高电平段**（stop + 数据最多 9 bit）。13-bit 窗口
  （8191 cycles）覆盖其一帧需求（4341 cycles），裕量 **1.89×**。
- 这层关系原本只写在注释里，而窗口是固定周期数、帧时间随波特率缩放：9600 baud 一帧 52 083
  cycles，同一窗口短 15 %，尾帧会被截断。现在由
  `litex_tapeout.ip.clocking.uart_wake_window(bits, clk_freq, baudrate)` 在 elaboration 时拒绝
  这种组合（`examples/gen_vexriscv_soc.py` 调用），`tests/test_clock_gating_wakeup.py` 钉住
  当前配置的数字（8191 vs 4341）与拒绝行为。
- 该检查**不改 RTL**：用新代码重新生成的 `vexriscv.v` 与 round 5 用的文件只差生成时间戳
  （diff 8 行全是 `Date`），所以 §4.6 的数字仍然有效。
- 仍然缺的（未做，见 §8.3/§8.4）：真实突发仿真（连写 4 字节后量 pad 上每帧位宽）、RX 唤醒
  不丢首字节、JTAG/MBIST/reset 唤醒回归，以及 `uart.source.valid`、`uart_rx_sync` 这两条
  "被门控域寄存器 → sys 组合逻辑"路径在 SDC 里的处理方式（同一物理时钟的门控副本，但当前
  按两个 clock domain 约束）。

### 4.8 electrical 违例分类（round 5）

setup/hold/TNS 全绿掩盖了另一类问题：`checks.rpt` 里还有 slew / cap / fanout 违例。把每一行
的 Limit 列按来源分开后（0.5 = 我们 SDC 里的设计目标，其它 = 单元/宏 Liberty 的硬限制），
结论和"0.5 ns 太紧"不同：

| 角 | slew 违例 | 其中违反 Liberty | Liberty 限值 | 其中 SRAM 宏输入脚 | 最差宏脚 |
|---|---:|---:|---:|---:|---|
| fast | 86 | 62 | 0.380 ns | 62 | `u_rom/A_DIN[19]` 0.877 vs 0.380（−0.497） |
| typ | 166 | 71 | 0.476 ns | 71 | `u_rom/A_DIN[19]` 1.304 vs 0.476（−0.828） |
| slow | 2307 | 0 | —（宏为 2.5074） | 107（均为 0.5 目标） | `u_rom/A_DIN[19]` 1.972 vs 0.500（−1.472） |

- slow 角的 2307 条全部是我们**自己的 0.5 ns 目标**，宏脚也在其中，但宏在该角的 Liberty 限值
  是 2.5074 ns，电气上合法。放宽目标（评审的 A–D sweep）能减少的正是这一类。
- fast / typ 角的宏输入脚违反的是**宏自己的 `max_transition`**（0.38 / 0.476 ns），量级 2.3×–2.7×，
  放松 0.5 ns 目标完全不影响它们；这类必须靠给宏输入脚专门缓冲（或确认宏模型的输入 slew 假设）。
  它同时意味着宏边界上的 STA 用的是外插的延时表，setup/hold 全绿在这个边界上偏乐观。
- max fanout 的 314–315 条**全部是时钟树叶缓冲**（驱 15–16 个 sink，Liberty 限值 8），是 CTS
  sink clustering 策略问题，不是逻辑 repair 没做；要么把 leaf fanout 限到 8，要么写成豁免。
- max cap 每角 30 条，flow 目前的 `report_check_types` 只请求了 `-max_slew -max_fanout`，
  没有违例清单，还没有分类。

数据：`docs/ppa/electrical_csrreg.json`。这一节把评审"区分真实限制和优化目标"的要求落成可核对
的数字，并且结论是**两者都存在**，且 fast/typ 的宏脚那一类优先级高于 sweep。

### 4.9 宏引脚 collar（round 6）：把硬限制修在 RTL 里

§4.8 里 fast/typ 的 62/71 条违例违反的是**宏自己的** `max_transition`（0.380 / 0.476 ns），
我们的 0.5 ns 目标与它们无关。先试 SDC：这版 OpenSTA 的 `set_max_transition` 只接受 design 或
clock，`[get_pins ...]` 直接报 `unsupported object type Pin`（chain 因此中止），pin 级限值写不
出来。于是改在 RTL 里解决——这才是根因所在：宏的引脚离逻辑太远，长网的 slew 全部记在宏脚上。

做法（`litex_tapeout/ip/ihp_sram.py`，`MACRO_COLLAR_CELL = sg13cmos5l_buf_4`）：每个功能宏脚
插一个带 `keep` 的 buffer 实例，宏侧只剩一小段网，长网的另一端是普通逻辑脚（Liberty 限值
2.5074 ns）。只读宏（`u_rom`）的 `A_DIN`/`A_BM` 不开 buffer 而是直接钉零——写端口本来不存在，
顺带把 64 条翻转网从 ROM 上摘掉。

| 指标 | r5（csrreg） | r6（collar） | 变化 |
|---|---:|---:|---:|
| 宏输入脚违例 fast / typ | 62 / 71 | **0 / 0** | 硬限制全部消失 |
| slew 违例 fast / typ / slow | 86 / 166 / 2307 | 24 / 38 / 2073 | — |
| 剩余宏脚违例 | — | fast 6（全 A_DOUT）、typ 5（A_DOUT）、slow 18（A_DOUT 6 + A_BIST 12） | 只剩输出脚与故意没动的 BIST |
| max cap fast / typ / slow | 23 / 30 / 30 | 6 / 5 / 5 | 5 条全是 A_DOUT 网 |
| stdcell 面积 / 实例 | 492 640 µm² / 28 061 | 493 346 µm² / 28 151 | +0.14 % |
| wirelength | 1 481 681 | 1 432 249 | −3.3 % |
| setup WS slow | +0.3111 | **−0.0532（1 条）** | 新违例，见下 |
| setup WS typ / fast | 1.1125 / 1.5931 | 0.8876 / 1.4552 | — |
| hold WS fast | 0.0930 | 0.0196 | 仍为正 |

新出现的唯一 setup 违例不是 collar 的回退，而是 collar 没覆盖的地方：
`_35429_ → u_ram/A_BIST_WEN`，`path delay` 组（sys→bist 的 2.5 ns `set_max_delay`）。宏脚上
0.724 ns 的 slew 让宏自己的 library setup time 变成 **0.93 ns**，占掉 2.5 ns 预算的 37 %。
BIST 端口当时被有意排除（"只在测试钟下跑，slew 不要紧"），这个假设错了：它的 setup 时间直接吃
跨域预算。round 7 因此把 collar 扩展到 `A_BIST_EN/MEN/WEN/REN/ADDR/DIN/BM`（+92 个 buffer，
chain 26447 cell、+0.12 % 面积），只读宏的 `A_BIST_DIN/BM` 仍钉零。详情见
`docs/ppa/round6_collar.json`。

数据：`docs/ppa/round6_collar.json`；报告在 `slew-route/24-openroad-stapostpnr/<corner>/{checks,max,min}.rpt`。

**round 7：把 collar 扩到 BIST 端口。** 上面那条违例的根因是 BIST 脚上的 slew，所以 collar 覆盖
`A_BIST_EN/MEN/WEN/REN/ADDR/DIN/BM`（+92 buffer；只读宏的 `A_BIST_DIN/BM` 直接钉零）。结果：

| 指标 | r6（功能脚 collar） | r7（+ BIST 脚） |
|---|---:|---:|
| 宏输入脚 slew slow / typ / fast | 0.72 / — / — | **0.0536 / 0.0345 / 0.0236 ns** |
| 违反 Liberty 限值的 slew（三个角） | 0 / 0 / 0（r6 已清零，但 A_DOUT 6 条是 0.5 目标） | **0 / 0 / 0** |
| 仅违反 0.5 ns 目标的 slew | 2073 / 38 / 24 | 2013 / 62 / 17 |
| stdcell 面积 / 实例 | 493 346 µm² / 28 151 | 494 859 µm² / 28 282 |
| wirelength | 1 432 249 | 1 478 296 |
| setup WS slow | −0.0532 | **−0.0477**（1 条，路径换了） |
| setup WS typ / fast | 0.8876 / 1.4552 | 0.8953 / 1.4505 |
| hold WS fast | 0.0196 | 0.1276 |

剩下这一条不再是宏边界问题：`_35678_ → u_rom/A_BIST_MEN`（`path delay` 组，2.5 ns `max_delay`），
引脚 slew 已经是 0.054 ns，宏自己的 setup 只剩 **0.337 ns**（之前 0.93 ns），而 combinational
delay 2.067 ns 里有 **0.933 ns 是 flow 插的两个 repair buffer**（`fanout2775` buf_1 + `wire7784`
buf_4，落在一个只有 2 个负载的网上）。也就是说：宏边界已经干净，剩下 48 ps 是 repair 强度问题——
正是下一项 transition sweep 要动的杠杆，而不是继续加 buffer 或放宽 `set_max_delay`。

三个角的 electrical 分类（r7，`checks.rpt` 的 Limit 列）：max slew 违例 **0 条违反硬限值**；
max fanout 309 条全是时钟树叶（Liberty 8）；max cap 6 条全是 `u_rom/A_DOUT[*]`（宏输出脚
0.064 pF 限值，实际 0.069–0.121 pF，只能靠把 collar buffer 摆到宏脚旁边解决）。

数据：`docs/ppa/round7_bist_collar.json`。

### 4.10 transition sweep：0.75 ns 是亏本交易，不是取舍

round 7 之后所有剩余 slew 违例都是我们自己的 0.5 ns 目标、没有一条违反 Liberty 硬限值，所以这个
数字终于变成纯粹的策略旋钮——评审要的 A–D sweep 才有意义。为了让对比是单变量的，加了
`LITEX_TAPEOUT_MAX_TRANSITION_NS`：它同时写进 SDC（generator）和 flow config（`_vexriscv_base`），
否则 resizer 与 STA 会看两个不同的数（`tests/test_vexriscv_soc.py` 钉住这条契约）。

| 指标 | A：0.5 ns（r7） | B：0.75 ns | 差 |
|---|---:|---:|---:|
| stdcell 面积 | 494 859 µm² | **487 136 µm²** | −1.56 % |
| stdcell 实例 | 28 282 | 27 580 | −702 |
| wirelength | 1 478 296 | 1 481 738 | +0.23 % |
| setup WS slow | −0.0477（1 条） | **−0.5181（2 条）** | −0.47 ns |
| setup WS typ / fast | 0.8953 / 1.4505 | 0.5959 / 1.2579 | 更差 |
| hold WS fast | 0.1276 | 0.1192 | — |
| 0.5/0.75 目标违例 fast/typ/slow | 17 / 62 / 2013 | 12 / 89 / 797 | — |
| 违反 Liberty 的 slew | 0 | 0 | — |
| max cap / fanout | 6 / 309 | 8 / 313 | — |

结论是**不放宽**：B 收回 1.56 % 面积，代价是 0.47 ns 慢角 setup 并把 1 条违例变成 2 条，两条都在
同一个 sys→bist 交叉上（`_35676_ → u_ram/A_BIST_MEN`、`A_BIST_WEN`）。趋势在错误方向上单调，
所以 C（1.0）/D（1.5）没有再跑。

这同时否掉了"用 round 5 松掉的余量回撤 repair 强度"这条路：慢角已经没有余量可花（A 本身就是
−0.048），而 fast/typ 那 1.45/0.90 ns 的余量 resizer 用不上——repair 按最差角工作。面积只能从结构
上拿：寄存器堆分 bank、UART/JTAG/loader FIFO 裁剪、共享 MBIST。那条 sys→bist 路径要真正摆脱对这
类策略的敏感性，得把所有权授权在 `bist` 域寄存一拍（评审 §8.1 的建议），之后 sweep 才有可能真的
用余量换面积。

数据：`docs/ppa/round8_transition_sweep.json`；B 的报告在
`sweep075-route/24-openroad-stapostpnr/<corner>/{checks,max,min}.rpt`。

## 5. 功能功耗（routed ODB + 同轮 SPEF，ROI VCD）

本节数字来自 **round 1 网表**（`icg-route-grt020-allow`）。同 QoR 网表的复测在 §4.5，
两者差 0.1–0.2 %，量级一致。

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

# 3b) round 3：同一条命令加 tag 与 post-GRT design repair（见 §4.4）
python run_physical_icg.py chain --tag icg-chain-mt05e
python run_physical_icg.py route --tag icg-route-mt05d \
    --state rtl_icg/runs/icg-chain-mt05e/39-difetto-chain/state_out.json \
    --override RUN_POST_GRT_DESIGN_REPAIR=true

# 3c) 同 QoR 的基线（无 ICG）：同一 recipe，只是设计目录换成 rtl/
python run_physical.py chain --tag base-chain-mt05
python run_physical.py route_mt05 --tag base-route-mt05 \
    --state rtl/runs/base-chain-mt05/39-difetto-chain/state_out.json

# 3d) round 5：寄存 Wishbone→CSR 桥（§4.6）。注意 chain 会直接读 rtl_icg/vexriscv.v，
#     所以每轮必须先重跑第 1 步，否则 chain 会拿旧网表跑出一模一样的结果
python run_physical_icg.py chain --tag csrreg-chain
python run_physical_icg.py route --tag csrreg-route \
    --state rtl_icg/runs/csrreg-chain/39-difetto-chain/state_out.json
SCAN_STATE=$PWD/rtl_icg/runs/csrreg-chain/39-difetto-chain/state_out.json \
    python scan_check_icg.py

# 4) 物理/时序记录（round 3 的 STA 步编号变成 24，因为多了 post-GRT repair 一步）
python collect_physical_icg.py --state \
    rtl_icg/runs/icg-route-grt020-allow/23-openroad-stapostpnr/state_out.json
python collect_physical_icg.py --state \
    rtl_icg/runs/icg-route-mt05d/24-openroad-stapostpnr/state_out.json
python collect_physical.py --state \
    rtl/runs/base-route-mt05/24-openroad-stapostpnr/state_out.json

# 5) 全链 scan shift 检查
python scan_check_icg.py

# 6) routed VCD 回放 + 功能功耗（逐 workload，控制磁盘峰值）
./power_chain_icg_fixed.sh

# 7) 汇总
python compare_ppa.py        # → ppa_comparison.json / ppa_comparison_report.md
```

每轮结束后要立刻把 `collect_physical_icg.py` 的输出另存：它固定写
`physical_icg.json` / `timing_icg.json` / `physical_cells_icg.csv`，下一次收集会覆盖上一轮，
而 `summarize_functional_power_icg.py` 依赖那份 CSV 的实例清单——round 5 的收集覆盖 CSV 后，
round 3 的功耗汇总就无法再重算（只能引用已入库的 `docs/ppa/power_mt05.json`）。

`scan_check_icg.py` 现在读 `SCAN_STATE` 环境变量指定 chain 目录（默认仍是 round 3 的
`icg-chain-mt05e`）。`replay_workloads.py` 增加了 `--allow-existing`，`scan_check_icg.py`、
`aggregate_activity_icg.py`、`perf_icg.py` 是本轮新增的胶水；链长从
`vexriscv.chain.yml` 读取而不是写死 3520。

## 7. 测试状态

全量 `python -m pytest tests -q`（round 3 后）：**668 passed, 10 skipped, 2 errors,
86 subtests passed**。两个 error 仍在 `tests/test_dft_scan_insertion.py` 的 setup：
`yosys-config --build` 在 nix-shell 里链接失败（`/usr/bin/ld: cannot find -ledit`），
属环境/工具链问题，与本修订无关（单独跑同样失败），不是断言失败。

本轮新增的约束有测试兜住：`tests/test_vexriscv_soc.py` 断言生成的 SDC 里有
`set_max_transition 0.500 [current_design]` 并把它和 profile config 的
`MAX_TRANSITION_CONSTRAINT` 对比（防住"配置有、SDC 没有"这种空转）；
`tests/test_vexriscv_dft_soc.py` 断言 TCK 采样例外写成 clock-pair hold-only、
并且不存在 blanket 的 `set_false_path -from [get_clocks {tck}]`。

round 5 新增：`tests/test_clock_gating_wakeup.py` 钉住 UART 唤醒窗口与波特率的耦合
（8191 cycles vs 一帧 4341 cycles，9600 baud 必须被拒绝），并把 generator 用的
宽度/频率/波特率与检查函数对比，防止两边漂开。

round 7 新增 `tests/test_clock_gating_regression.py`（7 项，全绿）：

| 用例 | 结论（仿真数值） |
|---|---|
| UART TX 突发（4 字节不轮询 `txfull`） | 4 帧完整有序，门控在最后一帧结束后 8411 cycles 才落（hold 窗口 8191） |
| UART RX 唤醒 | 门控关着时来一帧：起 bit 后 **2 cycles** 门就开（`closed=11988 start=12188 open=12190`），两字节 `A`/`B` 都正确；门在读取前已关闭，说明 FIFO 状态跨关门保持住了 |
| CSR 唤醒 | 空闲 12 k cycles 后第一次写 `uart.ev_enable`，读回 `3`（不是复位值 0） |
| JTAG 唤醒 | 40 个 TCK 周期的突发打开 `dft_gate_enable`，停机后按 8191 cycles 窗口重新落下（实测 8000–8400） |
| scan bypass | `test_mode=1`（SCE=1）且 `GATE` 全程为 0 时，两个门控时钟各 1000 cycles 内 ≥900 个上升沿 |
| reset | 门控关闭时拉 `sys_rst`：`uart_gate_enable` 立刻为 1 且 `uart_activity_hold_active=0`（是复位开的，不是活动），释放后 CPU 正常启动到 SRAM |
| GATE/SCE STA | 见下 |

RX 用例里还有一个 LiteX 细节值得记下来：读 `rxtx` **不会**弹出 RX FIFO，弹出是
`ev_pending` 写回 RX 位（`source.clear`）触发的，所以固件的正确顺序是
"读 `rxempty` → 读 `rxtx` → 写 `ev_pending` → 再读"。用错顺序的固件在门控设计上表现为
"两次读到同一个字节"，很容易被误判成门控丢数据。

GATE/SCE 的 setup/hold/pulse-width 不在 RTL 里，flow 自己的 `max.rpt` 只打印一个门控检查端点
（另一个被报告选择截掉），所以加了 `sim/physical/gating_check.py`：在 routed ODB + SPEF 上
单独查两个 ICG 的 GATE/SCE，结果写 `docs/ppa/gating_sta.json`。

| 角 | dft ICG GATE setup / hold | uart ICG GATE setup / hold | SCE |
|---|---:|---:|---|
| fast | +17.963 / +0.671 | +17.175 / +1.154 | 无检查 |
| typ | +16.886 / +1.006 | +15.770 / +1.667 | 无检查 |
| slow | +15.014 / +1.595 | +13.283 / +2.502 | 无检查 |

- SCE 的驱动是 `test_mode` pad，flow 没给测试 pad 加 `set_input_delay`（每角都有
  "12 input ports missing set_input_delay" 警告），所以那条路径没有起点寄存器，OpenSTA 报
  `No paths found`。它不是"通过"，是**没被分析**：`SCE` 在整个测试会话里是静态的（ATE 顺序保证
  时钟起来前就置好），但这一点目前只有工艺顺序作保，不是 STA 证过的。
- pulse width：`sg13cmos5l_slgcp_1` 的 `min_pulse_width` 弧是按 **GATE slew 索引**的
  （0.36 → 4.14 ns，SLEW 1.18 时约 2.1 ns），50 MHz、10 ns 半周期下没有违例
  （`report_check_types -min_pulse_width` 无输出）。两个 ICG 的 `CLK` 都落在同一个 CTS leaf
  `clknet_1_1__leaf_sys_clk` 上，和被测触发器同源。
- `GATE`/`SCE` 的 slew 在 slow 角是 1.178 / 1.458 ns，超出我们 0.5 ns 的**设计目标**，但在
  Liberty 的 2.5074 ns 硬限制内，且 GATE setup 检查用的是实际 slew（0.497 ns setup time），
  13 ns 余量。这属于 §5 说的"目标 vs 硬限制"里的前者。

本轮修好的 3 个失败项（ICG 引入）：

1. `tests/test_vexriscv_soc.py` / `test_vexriscv_mbist_soc.py` 的 Yosys 映射用例：
   SoC 现在例化真实库单元，生成器会额外写出 `cells_bb.v`（`sg13cmos5l_slgcp_1`、
   `sg13cmos5l_inv_1` 的 blackbox 声明），两个用例改为先读它。
2. `tests/test_vexriscv_dft_soc.py` 的 raw CPU 用例：Icarus 不支持 PDK ICG 模型
   依赖 specify 块驱动 `delayed_*` 的写法，门控时钟恒为 X。测试现在写出一份只对
   `sg13cmos5l_slgcp_1` 补三条 `assign delayed_*` 的模型副本（`_simulatable_icg_model`），
   逻辑不变。

## 8. 未覆盖 / 下一步

1. ~~慢角收敛 / `sys` 组只有 47 ps~~：前者由 §4.4 的 transition 限值 + post-GRT design
   repair 闭合；后者由 §4.6 的寄存 CSR 桥结构性地解决（`sys` 组 +0.0465 → +1.4305 ns，
   慢角总余量 +0.311，代价 stdcell +1.09 %）。**新的最差组**是跨域的 `path delay`
   （`mbist_rom|ram_bist_grant` → SRAM BIST 端口，2.5 ns `max_delay`，慢 / typ / fast
   三个角都是它）。下一步要么把 MBIST 授权在 `bist` 域寄存一拍（结构），要么先确认这条
   `set_max_delay` 是否过紧——它跨 sys→bist，两域关系见 `docs/dft_integration.md`。
   round 6 已经查到根因（不是 `set_max_delay` 过紧）：`u_ram/A_BIST_WEN` 的引脚 slew 0.724 ns
   把宏自己的 library setup time 推到 0.93 ns，占掉 2.5 ns 预算的 37 %（§4.9）。round 7 把
   collar 扩到 BIST 端口就是针对它；如果之后仍剩违例，再考虑在 `bist` 域把授权寄存一拍。
2. ~~round 5 的结构改动~~已完成（§4.6）。**剩余**：拿回来的余量还没换成 PPA——可以试
   用 freed margin 削减 repair 强度（例如给 post-GRT repair 设
   `PL_RESIZER_SETUP_SLACK_MARGIN`，或放宽 GRT 后的 buffer 阈值）把 +1.09 % 面积收回去。
   round 5 网表的功能功耗已按 §4.6 重测（四个 workload，−25.11 … −25.61 %）。
3. ~~ICG 功能回归矩阵（P0）~~：round 7 已补七项（TX 突发、RX 唤醒、CSR 唤醒、JTAG 唤醒、
   scan bypass、reset、GATE/SCE STA），数字见 §7。**剩余**：MBIST 超时恢复的仿真（`bist` 停钟后
   交还 CPU）目前只有 `tests/test_mbist_clock_domain.py` 的结构与握手断言，没有跑一次
   "从 pad 启动 + `bist_clk` 不给 + 等 `timeout_limit` + CPU 拿到 SRAM" 的完整用例；
   另外 SCE 那条路径没有 STA 证据（见 §7 末尾）。
4. ~~CSR 访问的仿真用例（P0）~~：round 7 已做两个——UART bank 连写 4 字节并按 434 cycles/bit
   解码（4 帧完整），以及空闲后第一次写/读门控 CSR（读回 3，不是复位值）。两者都在
   `tests/test_vexriscv_dft_soc.py` 与 `tests/test_clock_gating_regression.py`。
5. ~~SRAM 宏输入脚的 slew（P0）~~：round 6 用 RTL pin collar 修掉，fast/typ 的宏输入脚违例
   归零（§4.9）；round 7 再把 BIST 端口一起 collar，并处理 round 6 新暴露的
   `path delay` 违例。**剩余**：`A_DOUT` 的 5 条 max cap（宏输出脚 = 0.064 pF 硬限制，实际
   0.16–0.24 pF）需要把 collar buffer 放到宏脚旁边才可能修好，靠 buffer 强度解决不了。
6. **CTS leaf fanout 与 max cap**：314–315 条 fanout 违例全部是时钟树叶缓冲（驱 15–16 个
   sink，Liberty `max_fanout` 8），需要把 CTS sink clustering 限到 8（代价是更多时钟缓冲）或者
   写成带理由的豁免；max cap 每角 30 条要先让 flow 输出 `report_check_types -max_cap -violators`
   清单才能分类（目前只请求了 `-max_slew -max_fanout`）。
7. ~~TCK 采样约束~~：已改为 clock-pair `set_false_path -hold`（只豁免 hold，
   见 §4.4(3)）。**剩余**：这条例外是 clock-pair 级而不是 pin 级，理由与限制都写在
   注释里；如果将来出现第二条 TCK→sys 数据通路，它不再被单独约束，需要重新审视。
8. ~~功能功耗要按新网表复测~~：已按同 QoR 网表重测（`power_chain_mt05.sh base|icg`），
   收益 **−26.06 … −26.51 %**（original）／−26.11 … −26.45 %（measured_ties），
   见 §4.5。**剩余**：VCD 迹线（每 case 1.5–3.6 GB）用完即删，只保留每 case 的
   activity JSON 与功耗报告；要重跑必须重新回放。
9. **基线的 hold**：同 QoR 下基线在 fast/typ 各有 3 条 hold 违例（−0.148 /
   −0.078 ns），ICG 没有。这不是门控问题。§4.4(4) 试过打开
   `RUN_POST_GRT_RESIZER_TIMING`：hold 修好了，但 ICG 侧慢角 setup 从 +0.047 掉到
   −0.594，属于亏本交易，已回退。**剩余**：需要一个只在 fast 角做 hold 修复、且不动
   setup 的配方（例如单独一轮 `repair_timing -hold` 只针对 fast 角，或把 hold 边距
   加在 post-CTS 那一步而不是 post-GRT）。
10. ~~时钟门控检查~~：round 7 用 `sim/physical/gating_check.py` 在 routed DB + SPEF 上直接查
    两个 ICG 的 `GATE`/`SCE`，慢角 setup/hold +15.014/+1.595 与 +13.283/+2.502 ns 全 MET
    （三个角都记在 `docs/ppa/gating_sta.json`）。flow 仍没有 `set_clock_gating_check`，靠 Liberty
    的 `clock_gate_enable_pin`/`clock_gate_test_pin` 语义；SCE 因 pad 无 `set_input_delay` 而未
    被分析（§7）。**剩余**：给测试 pad 加 `set_input_delay`，把 SCE 变成可检查的端点。
11. **功耗口径限制**（沿用基线）：零延迟功能库投影，无 SDF/毛刺；四个 CRC kernel
   不驱动 UART/JTAG/MBIST，所以门控域在 ROI 内全程 idle —— 实测的是 idle 域的
   最好情况，UART/JTAG/MBIST 重的负载收益会小得多。
12. LVS、完整 SAT LEC、真实 ATPG、at-speed capture、IR drop 阈值检查仍未做
   （与 `docs/signoff_report.md` 的限制一致）。
13. 证据仍在 `/var/tmp`，本文件只记录数字与方法；VCD（约 10 GB）不入库。
