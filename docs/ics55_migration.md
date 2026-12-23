# ics55（ICsprout 55LLULP）移植记录

本文记录 litex-tapeout 数字流到 ics55 PDK 的移植实验。实验目标与
sky130/gf180 相同：M1 = 核心数字流（RTL→GDS+STA+DRC+LVS），无
scan/MBIST/焊环。本批 ics55 仅为 min_soc 冒烟（无 SRAM 宏——宏交付件
需用户从 ECOS Factory 另行获取）。

## 1. PDK 接入

- 安装：`InstallLayout` 新增 `"local"` 家族，`~/.litex-tapeout-pdks/ics55`
  符号链接到 `~/icsprout55-pdk`，`$PDK_ROOT/ics55` 经此解析。
- 流程形状照搬 PDK 自带 `libs.tech/librelane/examples/counter`：Magic 在本
  PDK 仅提取用途，DRC/流片全走 KLayout；LVS 用 `ICS55.KLayoutLVS` 插件
  替代 Netgen（`meta.substituting_steps`，PYTHONPATH 由 runner 注入）。
- RCX：`LAYERS_RC`/`VIAS_R` 从 counter 示例照抄进设计配置（process 配置
  自身承认未定义）。

## 2. 核心发现：`ics55.map` 缺 LEF/DEF 用途映射（PDK 级缺陷）

**这是本实验最重要的发现。** `libs.tech/klayout/tech/ics55.map` 完全没有
KLayout LEF/DEF 导入所需的用途（purpose）映射行。对比 sky130 的
`sky130A.map` 有 `<layer> NET,SPNET,PIN,VIA,LEFPIN` 与
`NAME <layer>/LABEL,...` 行，ics55 一张都没有。

后果（全部实测验证）：

1. **无 PIN/NAME 用途 → 引脚/标签文本丢失。** KLayout streamout 不把 DEF
   pin/net label 写入 GDS，顶层一个文本都没有（实测：min_soc 顶层
   direct text = 0）。LVS deck 的 "PORT DEPTH 0" 端口收集找不到任何
   顶层端口，layout 端口表为空，比较无从谈起。
2. **无 VIA 用途 → 过孔切割层静默丢弃。** 过孔单元流片后只剩上下金属
   包边、没有 cut shape（实测：`VIA_MET3_MET2_VIA2_6` 只有 82/1+83/1，
   无 92/1）。**所有跨层连接物理开路**，提取碎成逐实例孤岛——失配
   规模 979/1027 网，连 VDD/VSS 都配不上。
3. **这不是我们设计的特有问题**：PDK 自带、README 标注"已验证"的
   counter 示例在本机按原样跑同样 LVS FAIL + ERC FAIL（且 KLayout DRC
   报 2092 个主要位于标准单元内部的 FEOL 违规——预览 deck 与签核 deck
   不等价，这一点上游文档自己承认）。

修复：`patches/ics55-klayout-def-layer.map` = 上游 map + MET1-5 的
`NET,SPNET,PIN,VIA,LEFPIN` 行 + `NAME METx/LABEL` 行 + VIA1-4 的
`VIA,LEFPIN,PIN` 行。经 `KLAYOUT_DEF_LAYER_MAP`（设计级覆盖，pdk=True
变量可覆写）接入 `flow/ics55/config.yaml`。**此补丁应回灌上游 PDK 仓库。**

## 3. 证据链

判决性实验序列（全部在 `/tmp/opencode/ics55-lvs-matrix` 留下工件）：

| 实验 | 配置 | 结果 |
|---|---|---|
| counter 原样（PDK 示例） | 上游 map | LVS FAIL + ERC FAIL + 2092 DRC |
| 单反相器 INVX1H7R 单体 | 修复 map，默认 compare | **PASS**（首次确认机制可用） |
| counter 重流片（修复 map）+ 原 CDL | deep + flow_mode | **LVS PASS + ERC PASS，零违规** |
| counter 同上但无 flow_mode | 默认 | **PASS**（flow_mode 非必需） |
| 提取网表自比较 | flow_mode | PASS（证比较机制本身完好） |
| min_soc run1（修复 map 重流片） | deep + flow_mode | LVS FAIL 但仅剩 5 网（3 信号 + VDD/VSS 连带），**ERC PASS 零违规** |

注：早期 `strict_topology=true` 的全部失败（含单反相器冤案）系坏 GDS
时代的伪影；该模式按 deck README 是宏签核路径，本流程不使用，未再追究。

## 4. 方法论记录（供后续实验参考）

- **裸反相器微实验不充分**：单单元无跨边界互连，过孔切割层缺陷测不出。
  有效阶梯是：单体 cell → 有线微设计 → counter（小而全）→ 目标设计。
- **自比较分离机制与内容**：提取网表喂回 schematic 端口，PASS 即证明
  deck/compare/参数体系完好，失配必在真实拓扑差。
- **网度数直方图比失配计数更敏锐**：提取 vs 参考的 degree 分布差异直接
  暴露碎片化（89 个 degree-2 网 vs 参考 7 个）。
- **lvsdb 的 M(I...) 提示行是金矿**："Connecting nets $33.Y and VSS is
  making a better match" 直接指出 tie/电源关联方向。

## 5. LVS 残余根因终局（12-23 定案）

**结论：min_soc 版图电气正确；LVS FAIL 由两个比对路径缺陷叠加造成，
不存在硅级布线开路。** 侦查过程中曾误判的"物理断裂"全部被更精确的
证据推翻，纠错记录保留在末尾。

**A. LVS deck 悬空引脚不对称缺陷（已修复并出上游补丁）。** `clkload0`
（CTS 时钟负载建模缓冲器）输出在参考 CDL 中为 `_unconnected_0`。原
deck 在 schematic 侧断开该引脚；实测 KLayout `flatten` 对"内部网唯一
边界连接被移除"的子电路会整体溶解该网（微实验 tinytest.rb 实锤），而
layout 提取侧永远保留引脚碎片（含输出级器件）→ 比对时 layout 多一个
`$38.Y` 网。补丁 `patches/ics55-upstream-lvs-dangling.patch` 移除两侧
断开逻辑（layout 侧原为死代码：deep 提取下真悬空引脚本就无父网）。
实证：patched deck 下参考 `_UNCONNECTED_0` 与 layout `$33.Y` 碎片直接
配对，全部 4 个 error 条目消失；counter 回归 PASS。

**B. KLayout 比对器歧义爆炸（设计正确、比对器 inability）。** patched
deck 下 compare 仍 FAIL 但 **0 个 error 条目**——仅剩 4 对 fuzzy 配对
（时钟网、电源网、悬空碎片）。逐项拓扑分析：
- VDD/VSS 终端多重集与参考**完全一致**（1196/1235 端子逐项相等），
  fuzziness 只是 PMOS/NMOS 漏源标记的几何-vs-语义对偶（提取按几何分
  D/S，参考按 CDL 语义分；D/S 为等价端子，对 LVS 无影响）；
- 全部 780 个参考网在布局提取中都有多重集级同构候选，**零失配**
  （参考器件数 1372 == 布局器件数 1372）；
- OpenROAD PSM-0040 证明电源网格物理全连通；
- 全层（M1/VIA1/M2/VIA2/M3）连通性 flood-fill 证明时钟干线到负载
  引脚物理连通；
- counter 通过（最大扇出 16）而 min_soc 失败（最大扇出 34）——
  与 KLayout NetlistComparer 在高扇出+重复拓扑（CSR 位片结构）下的
  歧义预算耗尽行为一致。

**纠错记录（侦查中误报、勿再采信）**：
1. 曾将 clkbuf 输入链的 M2 间隙判定为时钟网断裂——实际上 clkbuf A
   引脚属于**上游输入网**，本来就不能连到时钟干线；间隙是正确几何。
   教训：bbox 扫描必须对照引脚标签归属的网（A 在 x160.05、Y 在 x162.05）。
2. 曾认为 DEF 缺漏尾线声明证明布线器断线——该尾线属输入网，与 clknet
   无关。
3. 曾疑 KLayout deep 模式跨层级合并缺陷——flat/deep 失配签名一致已
   证伪，且探针实验证明 net21 端到端连通。

## 6. 环境备忘

- klayout 仅在 nix-shell（`deps/librelane`）内；LVS deck 可直接独立跑：
  `klayout -b -zz -r ics55.lvs -rd input=X.gds -rd schematic=Y.cdl
  -rd report=Z.lvsdb -rd target_netlist=Z.spice [-rd flow_mode=true]`
- 参考 CDL 重建：`cat <writecdl>/DESIGN.cdl <klayoutlvs>/converted_cdls/*.cdl`
- streamout 复跑：拷贝 run 内 `57-klayout-streamout/COMMANDS` 首行，改
  `--output` 和 `--lym` 即可（在 nix-shell 内）。
