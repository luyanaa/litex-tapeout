# gf180mcuD 移植（跨 PDK 迁移实验第二站）

本文记录 litex-tapeout 数字流从 sky130A 到 GlobalFoundries gf180mcuD 的移植。
实验定义与 sky130 相同（见 `docs/sky130_migration.md`）：M1 = 核心数字流
RTL→GDS+STA+DRC+LVS，banked SRAM 硬宏，无 scan/MBIST/焊环。方法论也相同：
所有几何与工具行为**实测后记录**，不靠猜。

## 1. 与 sky130 的关键差异（侦察 2026-12-22）

| 维度 | sky130A | gf180mcuD |
|---|---|---|
| 标准单元库 | sky130_fd_sc_hd（1.8V） | gf180mcu_fd_sc_mcu7t5v0（**5V** 角集验证；1.8V/3.3V 库在盘上但上游未接线） |
| 第二 SCL | 无 | mcu9t5v0（9-track，同单元名表）可用；as_sc/osu 库是**断裂符号链接**不可用 |
| ICG | sdlclkp_2，引脚 CLK/GATE/SCE/GCLK | `icgtp_1`，引脚 **CLK/E/TE/Q**——角色相同（TE=测试旁路）但名字不同 |
| scan 触发器 | dfrtp→sdfrtp 规则 | dffq→sdffq 家族（SE/SI），M2 可用 |
| SRAM 宏 | OpenRAM 2KiB 1rw1r 伪双口 | foundry 硬宏 `gf180mcu_fd_ip_sram__sramNx8m8wm1`（N=64/128/256/512），**单口 8bit 宽**，CEN/GWEN/WEN[7:0] 全低有效 |
| SRAM liberty | 仅一只 TT | **15 角齐全**，文件名角后缀与 STA 角完全一致 → 真多角宏接口时序 |
| SRAM 物理视图 | GDS+spice | GDS+spice+CDL 全齐 |
| 电源 pin | vccd1/vssd1 | 朴素 VDD/VSS |
| transition | 0.75ns（表域 0.01-1.5） | 3ns（表域 0.02-4.0，5V 180nm 慢得多） |
| 布线层 | li1+met1..5 | Metal1..5（M2 纵向 pitch 0.56µm） |
| signoff 工具 | magic/klayout/netgen 三件套 | 同三件套，open_pdks 规整 |

## 2. 实现结构

### 2.1 Provider

- `pdk.py` gf180mcuD：ciel install family，修订 `792ef67...`（与 sky130 同源
  open_pdks）；SCL 仅收 mcu7/mcu9 两个完整库；
- `ClockingProvider.clock_gate_roles`：**新增字段**，按 (clk,gate,sce,gclk)
  逻辑序给物理引脚名四元组，为空时退回旧的固定名表（IHP/sky130 语义
  逐字节不变）。gf180 = `("CLK","E","TE","Q")`；
- `_gf180_timing_libs` fixup：与 sky130 相同处境（CELL_LIBS 在进程级
  config.tcl），正则同时兼容有/无引号的 dict 键；
- SRAM spec 的 liberty 字段支持 `{corner}` 模板（15 角文件名规律）。

### 2.2 SRAM 位切适配器（`litex_tapeout/ip/gf180_sram.py`）

宏只有 8bit 宽，32bit 字 = **4 lane 并联**。`Gf180WishboneSRAM` 复制
sky130 的总线契约（1 outstanding、两拍响应、ERR/ACK 门控、read_only 写
报错）；写字节使能：lane k 的 WEN 为 sel[k] 复制 8 份（低有效取反）。
实例命名契约：单 bank `<inst>_lane<k>`，多 bank `<inst>_bank<i>_lane<k>`；
`macro_instance_names` 平铺 introspection。仿真测试覆盖跨 bank 背靠背、
字节写掩码、只读 ERR、撤销无 ACK。

### 2.3 生成器与 flow

- 窗口定为 **2KiB**（sky130 是 4KiB）：512x8 lane 一颗就 432×485µm 只有
  4Kbit，4KiB 窗口 16 lane 的版图代价翻倍。2KiB = 2 bank × 4 lane（每
  bank 用 256x8 宏），仍完整锻炼多 bank 译码与读 mux。
- `flow/gf180/vexriscv/config.yaml`：4 列竖排布局（每列一个 bank 的
  4 lane 竖叠），全 N 朝向；竖向通道 100µm、横向间隙 50µm。依据：
  **全部 35 个信号引脚（CLK/CEN/GWEN/A/WEN/D/Q）都在南边**、Metal2——
  引脚密集边面对宽通道，与 sky130 的教训同一物理。
- STA 角对宏接口是真签核：lib 键 `*tt*`/`*ss*`/`*ff*` 各指向对应角文件，
  不再有 sky130 的"TT 数据戴角标签"缺陷。

## 3. 证据

### min_soc 冒烟（run `core-digital-1797941337068662578`，2026-12-22）

**一次通过，全绿**：KLayout DRC 0、Magic DRC 0、netgen LVS 全零、
setup/hold 全角无违例（hold WS 最好角 +0.86ns）、slew/fanout/cap 违例 0、
antenna 0。设计 500×500µm，stdcell 面积 11.2Kµm²。
（注：纯数字无宏设计，Magic 行为正常——宏场景见 vexriscv 节。）

### vexriscv 全流程

#### PDN 根因修复（run1 失败解剖，沙盒验证）

run1（`vexriscv-plain-1797941664761098050`）布线、时序修复、天线修复全程
推进到底，但 PDN 检查报 **504K 电源网格违例**、全部 16 个宏实例浮空
（PSM-0039）。根因链：

- lane 宏的电源引脚只在 **Metal2/Metal3**（LEF 实测，无 M4/M5），而核心
  网格带在 Metal4/Metal5；
- librelane 的 pdngen 宏网格只桥 `Metal4-Metal5`（pdn_cfg.tcl 末尾唯一的
  macro connect），低层无任何过桥；
- sky130 之所以同样的配置工作，是因为 OpenRAM 宏的电源手指就在 met4
  （与带同层直接接触）——这一差异只在几何对比后才显形。
- 注：`MACRO_BLOCKAGES_LAYER` 在 librelane 中是**死变量**（无消费者），
  与本案无关。

修复：`flow/gf180/vexriscv/pdn_cfg.tcl` = 上游 pdn_cfg + 宏网格追加
`add_pdn_connect Metal3-Metal4` 和 `Metal2-Metal3` 两行，经设计配置
`PDN_CFG` 接入。沙盒验证（直接对 run1 的 step-19 ODB 重跑 pdngen +
check_power_grid，不重跑 PnR）：**PSM-0040 All shapes on net VDD/VSS are
connected**。残余 12 处 PDN-0110 no-via 告警均为冗余连接点非孤岛引脚。

run2（`vexriscv-plain-1797945765832939264`）流程内证据：电源网格检查
**双网全连接**（PSM-0040 VDD/VSS，grid-errors.rpt 双零），对比 run1 同点
504K 违例——修复在生产路径生效，非仅沙盒。PDN 之后：详细布线完成、
trdrc 检查步通过、天线报告零违例行、disconnected-pins 0/0 critical。
但 signoff DRC 暴露第二层问题：KLayout **99121 违例**（99.9% 是 V2.x
via 规则）、Magic 679K。

#### via 重叠违例的根因解剖（run2 → run3 修正）

取证链：99K KLayout 违例全部 y≥1324µm（最上宏行）且 x 集中于宏列——但
逐实例解剖发现实际分布覆盖全部四行宏（坐标采样偏差造成的假象）。切割
级定量：合并 GDS 的 exact 重合切割 = 1713（裸宏内部固有）×16 实例 +128
残余（via2）、4581×16+0（via1）——宏内部重合对**本来就存在于 foundry
IP**（无关痛痒：完全重合的切割合并后形状不变，裸宏 DRC 干净可证）。
真正的违例源是**错位部分重叠**：run2 的 M2-M3 过桥（第一版修复）让
pdngen 在 M2 带与宏内任意 M2 电源几何相交处都铺 via 阵列（不只引脚上），
这些阵列的切割与宏内部网格切割错位交叠成 0.26×0.37µm 的 L 形合并体，
触发 V2.1 尺寸/V2.2 间距规则。关键反证：基线配置自身 PDN 就在全部带
交叉处铺 M1-M3 通孔叠层（Via1/2/3 各 9567 切割），但无一落在宏内——宏
占据了带间区域，基线 via 从不与宏几何交叠，所以原生流程无此问题。

修正（run3）：**去掉 M2-M3 过桥，只留 M3-M4**。成立依据：宏内部电源网格
自身把 M2 引脚形状载到 M3 横条（沙盒验证：PSM-0040 全连接依旧，且 Via2
阵列数回落到基线 3189）。教训：**PDN 过桥不该盲目追求引脚层直连，先查
宏内部网格的层间载流结构**。

run3 证据：PDN 修正生效——V2.x via 违例从 99,121 清零，KLayout DRC 总数
降到 **3**，且全部是同一条规则 `M3.2b`（宽金属间距 0.3µm）在 ram_bank0
列左缘的三处点位。LVS PASS、其余检查器全绿。Magic DRC 55,276 项——
逐条坐标核对**全部位于 SRAM 宏矩形内**（标准单元区 0 条），规则类别
全是宏内 FEOL/接触类（DF.3a 17,612、DF.8 约 23K、DV.9 4,797……），
是 Magic 对 foundry 宏合并 GDS 的解析伪违例；KLayout 在同一 GDS 上跑
`sram_5p0` deck（含 `S.DF.*` 规则）零违例。→ Magic 按 sky130 先例退出
signoff，KLayout 为唯一权威 DRC。

#### M3.2b 残余三违例的根因（run3 → 定案）

初判（已推翻）：以为是 pdngen 宏连接 via 阵列与内部网格的同网邻接伪
差。逐几何取证后真相完全不同：

1. 违规 via 经 DEF 溯源属于**信号网过路线**（net1092/net957 等，
   TritonRoute 布线产物，端点是 fabric 标准单元），与 PDN、与宏引脚
   都无关——纯粹贴着宏左缘"路过"；
2. 宏 LEF 的 OBS 在 M1-M3 上内缩 5µm（x5.0 起），但宏内部电源 mesh
   物理突出到边界 x0（M3 mesh 横条）。LEF 引脚形状其实**完整表达**了
   这些条带（如 `VSS Metal3 (0.0,71.64)-(5.0,88.65)` 精确覆盖违规区），
   所以"抽象缺失"不是元凶；
3. 真正的机制：**宽金属间距规则在路由器层面本质不可表达**。违例间隙
   精确为 0.29µm = 通用间距 0.28 + 1 个布线网格 LSB——布线器只按通用
   `SPACING 0.280` 对引脚/OBS 退避。tech LEF 的宽金属规则
   `SPACING 0.300 RANGE 10.005 999.00` 绑定**对象自身宽度**，而路由器
   能看到的 LEF 引脚条只有 5µm 宽（不触发）；真正宽的 mesh（合并后
   >10µm）藏在宏内部，路由器永远不可见。换言之：**无论 LEF 怎么写引脚
   形状，路由器都没有信息推出需要 0.3 退避**；
4. 裸宏自身 DRC 干净（KLayout 单独对宏 GDS 跑 deck：几何项零，仅 3 个
   die-density 类告警；日志 `/tmp/opencode/macrodrc/macro-drc.log`）
   证明违例是宏+顶层组合的抽象失真产物。

修复：`flow/gf180/pdk-patches/gf180mcu_fd_ip_sram__sram256x8m8wm1.lef`
——**仅 M3 层** OBS 矩形越界扩展 0.32µm（-0.32 → 432.18，即布线 halo），
M1/M2 OBS 保持上游原样。推导：布线器按通用 0.28 对 OBS 边退避，halo
外延 0.32 → 线距宏边界净间距 0.28+0.32 = 0.6µm ≫ 0.3µm。安全性论证：
全部 35 个信号引脚都在南边且为 Metal2，M3 halo 不挡任何信号接入
（M3 上只有 VDD/VSS 边界电源条，其接入本就是穿 OBS 的豁免路径）；
pdngen 按引脚形状连接不读 OBS；宏列间距 100µm/50µm，0.64µm 双边 halo
不占布线资源；越界 OBS 经实证被 OpenROAD 完整导入 ODB 并保留外延。
**适用边界**：此补丁只在当前宏间距下无害——若未来设计宏间距
<0.64µm、宏邻接、或有 M3 信号引脚贴边，halo 会封轨道/挡接入，不可
作为其他 gf180 设计的通用补丁（obsfix3 已实证 M1/M2 外延会挡掉 A[7]
接入，DRT-0073）。

迭代史（四版，每一版都贡献了机制认知）：

1. **obsfix1（无效实验）**：从 global routing resume——ODB 在 floorplan
   阶段已烘焙旧 LEF 的 OBS，布线输出与 run3 逐字节相同。教训：resume
   状态内嵌 LEF 衍生数据，LEF 变更必须从 ODB 创建点（Floorplan）之前
   重进。
2. **obsfix2（OBS 仅扩到边界）**：违例 3→2 但间隙仍精确 0.29µm，机制
   不变——证明布线器对 OBS 也只按通用 0.28µm 退避，宽金属规则不生效。
3. **obsfix3（三层 OBS 全外延 0.32µm）**：布线完成但引脚接入被破坏——
   `DRT-0073 No access point` 击中 lane0 实例的 A[7]（M2 引脚，压在底
   边 y0-5）：M1/M2 层的外延挡住了接入轨道。教训：halo 只能加在唯一
   有需求的层上。
4. **obsfix4（终版：仅 M3 外延 0.32µm，M1/M2 保持上游内缩）**：
   **KLayout DRC = 0**（49-klayout-drc lyrdb 空）；LVS PASS（netgen
   `Circuits match uniquely`）；trdrc/illegal-overlap/disconnected-pins
   全零；setup/hold 与 run3 基线同量级（WNS -8.24 vs -8.67ns，TNS
   -1264 vs -1214ns；slew 违例是 5V 慢库固有的基线特性）。天线出现 1
   个边际违例（run3 为 0）——布线被 halo 推离宏边后修复裕量不足，
   已用 `GRT_ANTENNA_REPAIR_MARGIN: 30` 收尾。流程退出码非零仅因
   Magic DRC 假阳性（55,270 项全部位于宏矩形内、KLayout sram deck
   同区干净），已按 sky130 先例在配置中关闭 `RUN_MAGIC_DRC`。

最终 signoff：`vexriscv-signoff-1797978118` 端到端全新运行 **exit=0**：
- KLayout DRC = **0**（60-klayout-drc，lyrdb 空）——用户要求的 3 个
  M3.2b 违例清零目标达成；
- netgen LVS：`Circuits match uniquely`；
- trdrc / illegal-overlap / disconnected-pins / power-grid-violations
  checker metrics 全零；
- Magic DRC 已按 sky130 先例关闭（`RUN_MAGIC_DRC: false`），不再产生
  假阳性噪声；
- 时序与 run3 基线同量级（WNS -7.7 vs -8.67ns，TNS -1206 vs -1214ns；
  slew 违例为 5V 慢库固有基线特性，非本次引入；cap 违例为零）。
  注意 setup 在 ss 角未收敛，见 §4 签核限制。

#### net12 天线违例的根因与 ECO 处置（signoff → ECO run）

signoff 运行残留 1 个天线违例：net12 上 `_25347_/D`（dffq D 输入），M2
侧壁比 603.68 vs 400 阈值。GRT 阶段修复清零、详细布线重布后重现；
post-DRT 修复循环插入 17+2+1 个二极管仍无法消除。根因经对照实验定案：

1. **违例物理上真实**。gf180 tech LEF 的 `ANTENNADIFFSIDEAREARATIO 400`
   + `ANTENNAGATEPLUSDIFF 15` 是 diffusion-aware 规则：M2 刻蚀时 M3 尚
   不存在，按 LEF 5.8 Appendix C 语义，M2 层天线节点的泄放器件只认
   "通过 M2 及以下连通"的 diffusion。net12 的拓扑是长 M2 干线
   （220µm）两端都经 Via2+M3 桥才接到驱动器和 3 个二极管——M2 节点的
   泄放面积为**零**，挂多少二极管分母都不变。硬实证：副本上断开全部
   二极管后 M3 比率精确按比例变化而 M2 保持 603.68 不变。
2. **修复器为何撞墙**：OpenROAD 26Q3 在 detailed-routed 设计上只插
   二极管不插 jumper，且 `countDiodes` 的预测不验证二极管最终是否真
   连进违规层节点——每轮预测"1 个就够"、实际白插在 M3 桥另一侧的
   stub 上。run3 零违例纯属运气（net12 恰走了纯 M2 拓扑，驱动器
   diffusion 直接计入）。
3. **ECO 方案**：在长 M2 干线正下方的空 row 槽位插入新二极管
   `ANTENNA_33`（629.44,1023.12µm，MX/FS），用单颗 `Via1_VV`
   （629.72,1025.00µm）直连干线——via 的 M1 enclosure 完全落在二极管
   I pin 内、M2 enclosure 与干线精确重合，二极管 diffusion 直接进入
   M2 天线节点，预测比率 603.68 → ~36.5。横向 M2 桥方案被否决：会短路
   `clknet_leaf_7`（x624.68µm）和 `net1477`（x627.48µm）两条竖线。
4. **实施**：`flow/gf180/vexriscv/eco/vexriscv-signoff-1797978118/`——
   ODB Python API 补丁（`patch_net12.py`，在 45-DRT 输出 ODB 上操作，
   wire 追加而非覆盖）+ 同一 ODB 重写出 DEF/NL/PNL 保持一致性；LibreLane
   从 `Odb.RemoveRoutingObstructions` resume 全新 run tag 重跑 46→70
   全下游（fill/RCX/STA/streamout/KLayout DRC/SPICE 提取/LVS 全部重新
   生成，原 run 不动）。天线门禁已在 patched ODB 上预验：0 net/0 pin
   violations。

**ECO 重验证 `vexriscv-signoff-eco-1797991928` exit=0，全绿**：
- 天线：**0 net / 0 pin violations**（修复目标达成）；
- KLayout DRC = **0**（M3.2b 清零在 ECO 版图上维持；覆盖范围为
  `all,-antenna,-density` deck 集，见 §4）；
- netgen LVS `Circuits match uniquely`（`ANTENNA_33` 及 PG 连接在
  最终 DEF/PNL/SPICE/GDS 四方一致——GDS 顶层 antenna SREF 数 33，
  提取网表与 PNL 各含 `XANTENNA_33`/`ANTENNA_33`）；
- disconnected pins 0/0 critical、illegal overlap 0；
- 时序实质无影响：WNS 不变（-7.697ns），TNS -1205.87 → -1205.875
  （+0.004ns），net12 路径 arrival +1.8ps——单二极管的扩散电容量级。

至此 gf180 vexriscv M1 的物理 signoff 门禁清零：KLayout DRC 0、
天线 0、LVS match、连接性/重叠检查全零。setup/hold/slew 的开放项与
签核覆盖边界见 §4。


## 4. 已知问题与签核限制

- **setup 时序未收敛（基线 waiver）**：ss 三角合计 1018 个 setup 违例
  端点（max_ss 396 / nom_ss 332 / min_ss 290），WNS -7.697ns、
  TNS -1205.87ns（20ns 周期）；tt/ff 角 setup 干净（WS +4.7 ~ +11.2ns），
  hold 全角干净（WS +0.03 ~ +0.57ns）。flow exit=0 是因为解析配置
  `TIMING_VIOLATION_CORNERS: ['*tt*']`——ss 角违例只打 warning 不报错。
  这是 M1 的显式基线豁免：gf180mcu 是 5V/180nm 慢库，ss 角下 VexRiscv
  的频率目标本就不现实；是否收紧属 M2+ 的频率目标决策。slew 违例同为
  基线特性（nom_tt 14，ss 角更多）；cap 违例为零。
- **DRC 覆盖边界**：KLayout DRC 跑的是 PDK 默认 `all,-antenna,-density`
  deck 集——**density 未验证**（M1 范围决策，tapeout 前必须补），antenna
  由 OpenROAD `check_antennas` 覆盖（ECO run 0/0），非 foundry KLayout
  antenna deck。Magic DRC 已关闭：其违例 100% 位于宏矩形内、为 foundry
  宏 GDS 解析伪违例（KLayout sram_5p0 deck 同区干净），但需注意关闭后
  少一层交叉验证——Magic 曾独立抓到 run3 的 M3.2b。
- **TrDRC 指标为继承值**：ECO resume run 不重跑详细布线，
  `route__drc_errors*` 继承自 pre-ECO 的 45 步（值均为 0 但属陈旧）；
  ECO 新增几何的实际 DRC 覆盖来自最终 GDS 的 KLayout DRC（=0）与 LVS，
  不来自 OpenROAD `check_drc`。
- **LVS 提取基于 DEF 而非 GDS**：`MAGIC_EXT_USE_GDS: false`，Magic 从
  DEF 提取 SPICE。本次已核对 GDS 与 DEF 的 antenna/macro/fill 引用数
  一致（33/16/50784），不构成证据断链，但方法上不是 GDS-based LVS。
- **OBS halo 补丁的适用边界**：见 §3 修复节——仅适用于当前宏间距
  ≥1µm、无 M3 信号引脚贴边的上下文，不作为通用补丁。
- **ECO 脚本为一次性证据**：`flow/gf180/vexriscv/eco/` 下脚本硬编码
  绝对路径与 run tag，是可再生的历史 artifact（README 含重生步骤），
  非可复用 flow 组件。
- RCX_RULES 在 PDK 进程配置中指向不存在的 `rcx_rules.info`（open_pdks
  上游瑕疵）；RCX_RULESETS 覆盖之，min_soc 实证无碍。
- post-route 修复缺位与 sky130 相同（flow 无 detailed-route 后 repair
  步）——net12 天线案例即为该缺口的实证：修复能力止步于 GRT。
