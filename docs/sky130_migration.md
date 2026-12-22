# sky130A 移植（跨 PDK 迁移实验第一站）

本文记录 litex-tapeout 数字流从 IHP SG13CMOS5L 到 skyWater sky130A 的移植。
阅读顺序：先读 §1 的范围切分，再读 §2 的耦合面分析结论——它解释了为什么
这次移植不是"加一个 provider 表项"，而是要真正打通若干条生产路径。

## 1. 里程碑切分

| 里程碑 | 内容 | 状态 |
|---|---|---|
| M1 | 核心数字流：RTL→GDS+STA+DRC，banked SRAM 硬宏，无 scan/MBIST/焊环/模拟 | 进行中 |
| M2 | DFT parity：scan 插入（sdfrtp 映射）、MBIST 替代方案、时钟门控扫描旁路 | 未开始 |
| M3 | IO 焊环与完整 signoff（LVS/PEX/可靠性） | 未开始 |

M1 的三个用户确认决策：

1. **分阶段**：M1 只做核心数字流，DFT/MBIST parity 与焊环后置；
2. **SRAM 用 sky130 硬宏 + banking**，不用 DFFRAM——代价见 §4 已知问题 1；
3. **用已装的 open_pdks 792ef67**（`--manual-pdk/--pdk-root`），不下载 pin 的 8afc83。

## 2. 移植前耦合面结论（侦察 2026-12-21）

provider 抽象（`litex_tapeout/pdk.py`）虽然存在，但生产路径几乎全部绕过它：
SRAM 宏钉死在 RTL 生成器里、ICG 单元硬编码在 `ip/clocking.py`、scan 映射三处
独立硬编码、层表在 `ip/views/technology.py` 与 provider 是两份独立表。
**唯一真正消费 provider 的生产路径是时钟反相器**。因此 M1 的改动面必然包括
若干消费路径的接线，而不只是声明。

sky130 侧的关键事实差：

| 维度 | IHP SG13CMOS5L | sky130A |
|---|---|---|
| ICG | `sg13cmos5l_slgcp_1`（CLK/GATE/SCE/GCLK） | `sky130_fd_sc_hd__sdlclkp_2`（同引脚形，SCE 为测试旁路） |
| scan 触发器 | dfrtp→sdfrtp 同后缀规则 | 相同规则，M2 可用 |
| SRAM 宏 | 1024x32 单口同步，带 BIST 端口 | 最大 2KiB，1rw1r 伪双口同步，无 BIST；引脚 `clk0/csb0/web0/wmask0/addr0/din0/dout0` |
| SRAM 电源 pin | `VDD!`/`VSS!`/`VDDARRAY!` | `vccd1`/`vssd1`（无叹号） |
| SRAM liberty | 三角（fast/slow/typ） | **只有 TT 1.8V 25C 一只** |
| tie 单元 | 分立 tiehi/tielo | 单单元 `conb_1` 双 pin（HI/LO） |
| 布线层 | Metal1..TopMetal1 | li1+met1..met5（RT_MIN met1，时钟 met3..met5） |
| transition 表征范围 | 0.0186–2.5074 ns，设计用 0.5 | 0.01–1.5 ns，PDK 上限 0.75，设计用 0.75 |
| fanout 上限 | 16（设计值） | 10（PDK 规定） |

## 3. M1 实现结构

### 3.1 Provider（`litex_tapeout/pdk.py`）

- 新增 `sky130A` provider：install 布局复用 ciel family（`sky130` 库、
  revision `792ef67...`）；stdcell/clocking/sram/dft/physical/timing 全表；
- `StdCellProvider` 扩展 tie pin 字段（`conb_1` 单单元双 pin 的表示）；
- `SramMacroSpec` 扩展 power/ground pin 字段（IHP 默认 `VDD!`/`VSS!` 不变）；
- `_ensure_timing_libs` fixup 适配 sky130：它的 `CELL_LIBS` 在**进程级**
  `libs.tech/librelane/config.tcl`（不是 SCL 级，与 IHP 不同）；
- `resolve()` 电压扫描覆盖 `1v80` 小写十六进制命名。

### 3.2 SRAM banking（`litex_tapeout/ip/sky130_sram.py`）

`Sky130WishboneSRAM`：非 DFT 的 Wishbone 从设备，与 IHP `WishboneSRAM` 同
总线契约（1 outstanding、请求沿后两拍出响应、写字节使能经 `wmask0`、
read_only 写返回 ERR）。4096B 窗口 = 2×2KiB bank；bank 选择按读延迟
打一拍后做多路复用（背靠背跨 bank 访问正确性有专项测试）。宏的只读
port 1 不用：`csb1` 绑高、`clk1` 绑低。

### 3.3 Clocking（`litex_tapeout/ip/clocking.py`）

`clocking_cells(process)` 每进程单元表；`IntegratedClockGate` 与
`blackbox_verilog` 按进程出参。sky130 无 DFT 时钟切换单元声明——
`AcknowledgedClockGate`/`ScanClockSwitch` 在非 IHP 进程上构造即抛
`ValueError`（fail loud，不静默映射）。

### 3.4 生成器（`examples/`）

- `gen_vexriscv_soc.py`：`LITEX_TAPEOUT_PDK` 环境变量选进程；sky130 走
  `Sky130WishboneSRAM`×2（4 bank）；MBIST/DFT/JTAG 标志在非 IHP 上响亮拒绝；
  transition 策略按进程分表（`TRANSITION_POLICY`），sky130 0.75ns；
  blackbox 按进程生成。
- `gen_ihp_csr.py`：同样进程感知，sky130 默认输出 `build/sky130/min_soc`；
  `--analog`（IHP bandgap 集成）在非 IHP 上拒绝。

### 3.5 Flow（`litex_tapeout/flow/harden.py` + `flow/sky130/`）

- `FLOW_SLUGS`：design→process→slug 显式映射，无映射即报错（不猜）；
- `core` profile 支持 `--pdk sky130A`（min_soc 冒烟设计）；
- `vexriscv --pdk sky130A` 走 `_run_vexriscv_plain`：非 DFT Classic 路径
  （IHP 的 vexriscv profile 仍是 DFT 流水线，行为不变）；DFT resume 选项
  在非 IHP 上拒绝；
- `flow/sky130/vexriscv/config.yaml`：宏集成全部实证过——PDN 连接语法、
  lib `"*"` fnmatch 通配、实例命名、朝向与通道几何（见 §4 布局史）。

## 4. 证据与已知问题

### 已通过

- **min_soc 冒烟**（run `core-digital-1797829478181488760`）：完整 Classic
  流通过。KLayout DRC 0 / Magic DRC 0 / DRT 违例 0 / antenna 0；
  setup WNS +18.63ns @20ns 周期；hold WNS +0.28ns；电源网格 worst drop
  0.63mV；netgen LVS 走完。
- **宏集成探针**（`build/sky130-macro-probe/runs/probe2`）：单宏设计跑通
  到 STAPostPnR（step 55）。证实：`PDN_MACRO_CONNECTIONS` 语法对
  `vccd1/vssd1` 有效（via5 落在 met4 电源指条上，powered netlist 带
  `.vccd1(VDD)`）；lib `"*"` 通配被全部 9 个 STA corner 接受；
  CTS/DRT/RCX/STA 全链通畅。
- **单测**：provider 19 + SRAM 8 + clocking 11+7 + harden 12 + sky130 soc 8
  + 原套件零回归（nix-shell 全套与 HEAD 基线失败集合逐字节一致）。

### 布局史（vexriscv 大设计）

- round 1（1700×1200，all-N，33µm 底边通道）：GRT congestion 失败——
  层使用率仅 23% 但 79 个溢出 gcell，因为宏的高流量引脚（din/dout/控制，
  全在西+南边缘）挤进了死胡同边通道；
- round 2（S 朝向镜像让引脚朝中央通道）：RePlAce 发散（GPL-0305），
  密度/时序驱动两变体均发散；单宏探针的 S 朝向在 PDN 阶段即失败
  （"does not contain any shapes or vias"）。**结论：此 OpenROAD 构建
  对 S 镜像宏的支持脆弱，弃用**；
- round 3（1900×1400，all-N，所有引脚密集边面对 ≥150µm 通道）：**物理实现通过**——
  GRT 收敛、DRT 0 违例、布图/CTS/修复全收敛。STA：hold 全角干净；
  setup tt +5.12 / ff +8.10，但 max_ss（1.6V/100C）WNS -7.37ns，且违例
  只集中在 2 个端点（共享总线仲裁锥——与 IHP 时代同一结构热点）。根因链：
  mid-PnR STA 只在 tt 角跑，setup 优化循环从未见过 ss；ss 角残留 2319 个
  slew 违例（tt 288 个）；约 15 级逻辑深度在 ss 缩放到 2.5–3.5 倍。
  signoff 尾巴死于 klayout-render：Magic streamout 把 OpenRAM 宏内部单元
  写成 13 个孤儿顶层（KLayout GDS 干净，单顶层）——与 IHP 同类的宏-Magic
  不兼容，修法相同：关 Magic streamout/WriteLEF、关 XOR、跳过
  Odb.CheckDesignAntennaProperties，KLayout 为唯一 GDS 源。

### 时序收敛战役（round 4-5，2026-12-21/22）

- **min_soc 冒烟（fanout 10 修正后）**：再确认全绿——KLayout/Magic DRC 0、
  DRT 0、antenna 0、电源网格 0 违例。
- **DELAY 3 综合策略对照实验**：ss WNS -7.37→-6.18ns（仅 1.2ns 改善），
  tt +5.12→+6.25。slew 违例数几乎不变（2319→2306）。**证伪逻辑深度为主因**。
- **决定性证据**：slew 违例在 tt 角本身已超限两倍（1.45ns vs 0.75 限值），
  说明 `repair_design` 链路从未将它们修到限值内——布线后没有基于真实寄生
  参数的 slew 修复轮次，GRT 估计对高扇出共享总线网络严重低估电容。
  ss 角只是按因子 ~1.5 放大同一个未被修复的问题。
- round-5（已完成，run `r5-combo`）：组合杠杆——MAX_TRANSITION 0.5ns +
  DELAY 3 + post-GRT resizer timing 开启。**裁决**：ss WNS -6.18→**-5.99ns**
  （仅再挤出 0.2ns），tt +6.35 / ff +8.63，hold 全角干净且余量健康
  （min_ff +0.186ns）。slew 违例依旧（ss 2193 / tt 307）——三连杠杆全部
  收效甚微，终局确认 slew 违例的修复阻断在 flow 结构上：OpenROAD 在
  detailed route 之后**没有**基于真实寄生参数的 `repair_design` 轮次
  （`repair_design_postgrt` 用的是 `estimate_parasitics -global_routing`
  的 GRT 估计，对长布线高扇出网络严重乐观）。违例网络画像（tt 307 条）：
  82 个天线二极管输入、48 个 SRAM 宏输入引脚、25 个 rebuffering 链、
  146 个高扇出共享总线内部节点——全部是长线/高容网络，与推断一致。
  彻底修复需要 LibreLane 自定义 step（route 后 insert `repair_design`
  + `detailed_placement` 平衡），经用户裁决**不在 M1 范围**，记录为
  已知限制。ss 角残余 2 个违例端点同属 `_17006_` 出发的仲裁器锥体，
  ss 下等效最高频率 ~36.5MHz（tt/ff 角 50MHz 干净通过）。
- round-4 signoff 复盘：全流程（修过 klayout-render 的 signoff 配置）
  在 Magic DRC 步失败，错误 `DRC: missing required input 'gds'`。
  根因：LibreLane PDK 兼容层把 `PRIMARY_GDSII_STREAMOUT_TOOL` 默认成
  `magic`，关掉 Magic streamout 后没有任何步骤写 `DesignFormat.GDS`。
  修法：`PRIMARY_GDSII_STREAMOUT_TOOL: klayout`。
- **run5-signoff（2026-12-22，run vexriscv-plain-1797904836272968494）：
  全流程端到端走通**。终局证据：
  - 最终 GDS 34.5MB，`final/gds/vexriscv.gds` 与 KLayout streamout
    逐字节一致（md5 相同），单一顶层；
  - **KLayout DRC（sky130A_mr.drc 全规则集，257 个规则类别）：
    0 violations**——这是本设计的签核 DRC；
  - **netgen LVS 全零**（net/device/pin/property/unmatched 全 0）——
    宏 spice blackbox 路径一并验证；
  - 布线 DRC 0（iter3 起收敛）、antenna 0、电源网格 0 违例、
    worst IR drop 0.51mV、总功耗 19.5mW；
  - STA：tt +6.35 / ff +8.63 setup 干净，hold 全角健康（min_ff +0.186），
    ss 角 2 端点 -5.99ns（已知限制，见下）。
  - **Magic DRC 被证伪并关闭**：合并 GDS 上 Magic 报 2230 万个 licon.1
    宽度违例，全部落在宏 footprint 内；对照实验（裸宏 GDS 单独过
    Magic DRC）**0 错误**，且 Magic 读取合并 GDS 时报
    "cell contact_14 placed on top of itself"——其层级内嵌逻辑在阵列化
    接触单元上生成 ~35nm 裂片假几何。宏是经过验证的硬核 IP，正确工程
    决策是 `RUN_MAGIC_DRC: false`、KLayout DRC 为唯一签核 DRC。

### 已知问题（按严重度排序）

1. **SRAM 宏只有 TT 一角 liberty**：ss/ff corner 复用 TT 数据，宏引脚的
   多角 STA **不是** signoff 级证据。这是硬宏决策的固有代价，M1 证据中
   必须始终附带此披露。
2. **boot 契约**：sky130 的 ROM 窗口是未初始化的只读 SRAM（banked），
   内容绑定是物理流程步骤；CPU 预期经 loader 启动，而 sky130 M1 没有
   scan/JTAG loader——软件 boot 路径在 M2/M3 才闭合。
3. **S 朝向宏在此 OpenROAD 构建上不可用**（GPL 发散 + PDN pin lookup 失败），
   布局只能用几何手段解拥堵；若上游修复，round-2 布局是更优解。
4. **布线后无 slew 修复轮次（flow 结构性缺口）**：`repair_design` 只在
   GRT 估计寄生参数下运行，detailed route 之后不再修复；高扇出/长线网络
   的 slew 违例（tt 角 307 条）因此残留，ss 角按工艺因子放大。STA 数值
   因 slew 违例存在而偏乐观/悲观的程度未经量化——签核读数须与第 1 条
   披露并列引用。修复路径明确（LibreLane 自定义 step 在 route 后注入
   `repair_design`+`detailed_placement`），留给 M2 或独立实验。
5. **KLayout.Render 多 top-cell 中止**：macro GDS 合并后 PNG 渲染步骤
   会失败（纯装饰性，不影响流）；Magic streamout 读宏 GDS 内部单元有
   未知层警告——已用 signoff 配置（KLayout 主 GDS、Magic 仅 DRC）规避，
   round-4 后补 `PRIMARY_GDSII_STREAMOUT_TOOL: klayout` 修复 GDS 视图断链。
5. 测试环境敏感性（既有问题，与本次迁移无关）：iverilog/openroad 版本在
   nix-shell 与裸环境下行为不同，15 failed/5 errors 在两侧均可复现于
   未修改的 HEAD。
