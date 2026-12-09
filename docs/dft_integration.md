# Difetto / autoMBIST 集成记录（第一批）

`deps/difetto`（donn/difetto，submodule，`b1add98`）已存在；`deps/autoMBIST`
（ranaumarnadeem/autoMBIST）已 clone 到 `deps/`，尚未注册为 submodule —— 是否把
两个依赖都改成 submodule 需要你决定，我没有改 `.gitmodules`。

因为 `deps/difetto` 是 submodule，直接改它 `tech/` 里的文件无法从本仓库提交，
所以 mapping 文件在**本仓库**里维护一份、由代码安装：

```python
from litex_tapeout.flow import dft
dft.install_mapping("deps/difetto")     # -> deps/difetto/tech/sg13cmos5l_stdcell_mapping.json
```

## 1. SG13CMOS5L Scan Cell Mapping（你列的 2.1）

实测结论（来自 `sg13cmos5l_stdcell.lef`，85 个 cell）：

| 非扫描单元 | 扫描替代 | 该库是否存在 |
|---|---|---|
| `sg13cmos5l_dfrbp_1` | `sg13cmos5l_sdfrbp_1` | ✅ |
| `sg13cmos5l_dfrbp_2` | `sg13cmos5l_sdfrbp_2` | ✅ |
| `sg13cmos5l_dfrbpq_1` | `sg13cmos5l_sdfrbpq_1` | ✅ |
| `sg13cmos5l_dfrbpq_2` | `sg13cmos5l_sdfrbpq_2` | ✅ |
| `dfbbp_1` | `sdfbbp_1` | ❌ 该库只有 `sdfbbp_1`，没有普通 `dfbbp_1` |

所以 SG13CMOS5L **不需要** mux+DFF 替代（这点和 sg13g2 一致）。上游 difetto 的
sg13g2 mapping 里有 `dfbbp_1` 一项，照抄到这个库会产生一个指向不存在单元的行；
`scan_mapping()` 只在**两侧都存在**时生成配对，并把缺口记录在
`missing_scan_cells`，测试会断言这条规则。

### 1.1 `dfbbp_1` 能不能从 sg13g2 移植过来？——donor 里也没有

donor 确认是 `ihp-sg13g2`（同一份 ciel revision 里就有，`libs.ref/sg13g2_stdcell`）。
逐个 view 读过之后的结论是：**没有东西可移植**，因为 sg13g2 同样没有普通
`dfbbp_1`。`litex_tapeout/flow/cell_port.py`（`tests/test_cell_port.py` 覆盖）：

| 事实 | 证据 |
|---|---|
| 两个库各 84 个 cell（LEF），集合完全相同 | `compare()` → `donor_only == target_only == ()`，common 84 |
| 两个库的 LEF / Liberty / CDL 视图互相一致 | `view_gaps() == {}`；唯一被跳过的 MACRO 记录是 `CatenaDesignType` |
| 时序单元清单相同（17 个，含 `sdfbbp_1`） | `sequential_inventory()` 两侧相等；两库都**没有** `dfbbp_1` |
| `sdfbbp_1` 的 LEF 引脚在两侧完全相同 | `RESET_B/SET_B/SCD/SCE/CLK/D/Q/Q_N` 等逐项相等 |

也就是说 `dfbbp_1` 是**整个家族**都没有的单元（`dfrbp/dfrbpq` 有、`b` 变体只有扫描
版），不是 cmos5l 单独缺；HBT / BEOL 的差异在这件事上不起作用。剩下的三条合法路径
（`dfbbp_1_verdict()["routes"]`）：

1. 需要「带 async set + reset 的触发器」时直接用 `sdfbbp_1`，把 `SCE=0`、`SCD=0`
   把扫描 mux 关掉——现有综合网表本来就只出现 `sg13cmos5l_sdfbbp_1`
   （`flow/ihp130/vexriscv/runs/.../06-yosys-synthesis/vexriscv.nl.v.json`），
   所以这并不是新做法，只是把既有事实写清楚；
2. 真的要在 CMOS5L 上做一颗 `dfbbp_1`（= `sdfbbp_1` 去掉扫描 mux），那是版图工作：
   需要在 CMOS5L 的金属栈上重画并过 DRC/LVS/PEX。**引脚相同 ≠ 版图可直接复制**，
   sg13g2 的 GDS 不能字节拷贝（BEOL 不同）；
3. 向库维护方提需求。在这三条落地之前，它必须留在 `missing_scan_cells` 里，
   而不是变成 mapping 表的一行。

## 2. SRAM macro 与 `-macro`（2.3）——已在我们的 fork 里

`sdff_cut` 本来就有 `-macro <instance>`（可重复）和
`-exclude_io <instance>/<port>`（`!` 前缀表示拉高），缺的是 LibreLane wrapper
没有把 instance 列表传下去。这个改动现在是一个真正的 commit，不再是 patch：

| 项 | 值 |
|---|---|
| fork | `https://github.com/luyanaa/difetto.git`（submodule 的 `origin`） |
| 我们维护的分支 | `litex-tapeout` |
| 分支基线 | upstream `b1add98`（`cocotb timescales, better escaping, write logical netlist`） |
| 我们的 commit | `31d8889` |
| 过去的手工 patch | `patches/difetto-macro-cut-list.patch`，已删除（内容即下面三个文件） |

`git submodule update` 之后改动直接就在了，不需要再 `apply` 任何 patch。改动内容：

| 文件 | 改动 |
|---|---|
| `scripts/pyosys/cut.py` | 从 config 的 `DFT_MACRO_CUT_LIST` 生成 `-macro <instance>`，与 `-exclude_io` 一起传给 `sdff_cut`；空 entry 直接报错，不静默 |
| `steps.py` | 声明 `Variable("DFT_MACRO_CUT_LIST", Optional[List[str]])` 与 `Variable("DFT_MACRO_TEST_PORTS", ...)` |
| `tech/sg13cmos5l_stdcell_mapping.json` | SG13CMOS5L 的 scan DFF mapping（4 个 DFF → `sdfrbp/sdfrbpq`），与已有的 sky130 / gf180mcu / sg13g2 mapping 同形 |

日常维护（`origin` 是 fork，upstream 用 URL 直接取，不加第二个 remote）：

```bash
# 跟进 upstream
git -C deps/difetto fetch https://github.com/donn/difetto.git main
git -C deps/difetto rebase FETCH_HEAD        # 在 litex-tapeout 分支上
# 推送（这一步由人来做）
git -C deps/difetto push origin litex-tapeout
```

submodule 的 gitlink 指向 `litex-tapeout` 上的 commit，所以在把该分支推到 fork
之前，别人 clone 会取不到那个 commit——这是 submodule 的常规状态，不是本地
patch 那种"patch 与 worktree 可能不同步"的风险。

第二行是必须的：LibreLane 会拒绝插件没有声明的配置键，所以"只改 cut.py"跑不通。
`tests/test_dft_macro_cut.py::test_every_dft_key_we_emit_is_declared_by_the_plugin`
就是拿我们实际生成的 key 集合去比对 `steps.py` 的声明。

同时修掉一个真实不一致：我们原来生成的是 `DFT_CELL_MAPPING`（inline JSON），
而插件读的是 `DFT_JSON_MAPPING`（**文件路径**）。现在 mapping 由
`ScanMapping.write()` 写成文件，配置只放路径；没有路径时该键直接不出现，
而不是编一个 LibreLane 不认识的键去炸 flow。

`DftContract` 现在如实报告这件事：`macro_cut_supported` 是
`True/False/None`（True=已 patch，False=未 patch，None=submodule 不在），
`blockers` 只在不是 True 时出现，并且会把"未验证"和"未 patch"区分开。

## 3. Analog Contract 保护（2.4）

`dft_contract()` 由已有的 macro 定义生成排除表，而不是手写清单：

- 电气类别属于 `power/ground/analog/reference/bias/clock/reset/test/jtag/highz`
  的 pin 一律排除 boundary scan；
- 名字匹配 `bist|test|scan|tst` 的 pin 也排除（它们是测试通路本身）；
- `sys_rst`/`sys_clk`/`test_mode`/`scan_in`/`scan_out`/`scan_enable` 由调用方传入后排除；
- 若某 pin **没有**电气类别，直接报错（无法判断是否安全），不默认放行；
- 若 macro **没有**任何 test/BIST pin，也报错：这种 macro 必须"带理由地"从 ATPG
  中切除，不能当作普通寄存器扫描。

## 4. 一套 Flow 而不是两套（2.5）

现状是 `LitexAnalog` 与 `DifettoPNR` 各自改 LibreLane Classic Flow。目标是由
litex-tapeout 生成 flow：Classic/Chip + Digital Macro + Analog Integration +
Structural DFT + Signoff Evidence，并且 Difetto 在 CTS 之前的 scan stitching 与
`RepairDesign` 必须经过现有的 analog mutation guard。本批只输出了契约
（`dft_contract()` 的 `macro_cut_list`/`excluded_io`/`scan_mapping` 可直接喂给
生成的 flow），flow 合成尚未做。

## 5. nix override 清单（导入时需要考虑）

difetto 的 `flake.nix` 覆盖了：OpenROAD scan optimization patch、自定义 Yosys
C++ plugin（`sdff_cut`）、Pyosys、nl2bench、Quaigh、cocotb。导入时不要直接用它的
devShell，而是把每一项作为 overlay 输入，避免与我们已锁定的 PDK/librelane
版本冲突；`deps/difetto/default.nix` 应作为 override 的起点，而不是替换我们的环境。

## 6. MBIST（已落地并通过官方模型验证）

`RM_IHPSG13_1P_1024x32_c2_bm_bist` 已有 BIST 访问端口，此前 `ihp_sram.py`
把 `A_BIST_*` 全接 0，等于让宏的这个能力不可达。现在：

1. `ihp_sram.py` 新增 `BistPorts`（`bist_clk/en/men/wen/ren/adr/din/bm`），
   `WishboneSRAM(..., bist=None)` 默认仍接常量 0，现有设计不变；
2. `sim/sram/march.py` 实现 March C-（10N）：6 个 phase、`10*words` 次操作，
   两个 1024×32 宏共 **20,480** 次；另含 March C+（11N）；
3. `sim/sram/test_sram_bist.py` 在官方 behavioral model 上跑完整 March C-，
   并单独验证：BM 生效（`0x12345678` + BM=0x0000FF00 → `0x1234A578`，BM=0
   不写入）、DFT-008（`A_BIST_EN=1` 时 Wishbone 写入不落在阵列上）。

运行：`.venv/bin/python sim/sram/run_sram_tb.py --only bist`（3 passed）。

需要注意的两点（已记录在测试文档串里）：

- 宏在 `A_BIST_EN=1` 时连时钟一起切到 `A_BIST_CLK`，所以 BIST 访问与功能访问
  天然互斥；测试 harness 因此给 BIST 端口独立时钟。
- `A_DOUT` 是 `dr_r` 的一级寄存输出；读操作在采样边沿后立即有效，未写过的
  位置仍是 X，scoreboard 不能把 X 当成 0。

`deps/autoMBIST`（submodule）用于后续生成 RTL controller 与序列；
序列与判据仍以本仓库的 `march.py` + 官方 behavioral model 为准，不以 generator
的输出为准——generator 产生的 March 时序尚未对过宏的真实时序。

### 6.2 RTL controller（`litex_tapeout/ip/mbist.py`）

上一轮只有 Python 侧的序列；芯片上需要有东西真的产生序列、比较和记录错误，
所以加了 `MarchCController`：`BistPorts` 由它驱动，`A_DOUT` 接进比较器，
`start/busy/done/failed/errors/first_fail_{addr,phase}` 是它的接口。

时序是被宏决定的，不是随意选的：

| 环节 | 周期 | 原因 |
|---|---|---|
| 读一个字 | 1 | `MEN&&REN` 在边沿采样，`A_DOUT` 下一周期才有效 |
| 比较 + 同一地址的写 | 1 | 比较看到的是上一拍的 `A_DOUT`，而写在边沿才生效，两者不冲突 |
| 只写的 phase（M0） | 每字 1 | 没有比较 |
| 整轮 1024 字 | **11N+2 = 11,266** | 1 + 4×2 + 2 周期/字；对应 10N = 10,240 次 word 操作 |

验证方式（`sim/sram/test_sram_mbist.py`，`run_sram_tb.py --only mbist`，3 passed）：

1. 完整跑完，`errors == 0`，周期数锁在 11,266；
2. **比较器真的会报错**：内建测试钩子 `mbist_fault_enable/mbist_fault_addr` 把某个地址
   的期望值取反，运行结果是 `failed=1`、`fail_addr=777`、`fail_phase=1`、`errors=5`
   （五个读 phase 各报一次）。这个钩子必须在上片时接 0；
3. 阵列交回：运行前 Wishbone 能写读，运行后 `r0` 收尾使全阵列读回 0，
   证明 phase 0 的 `w0` 真的写了——第一版漏掉这一点时，全部地址都是 X，
   比较结果全是 X 而"通过"，属于假通过，现在被这条测试挡住。

`tests/test_mbist_controller.py` 把 RTL 的 phase 表与 `sim/sram/march.py` 的参考序列
逐项对齐（read/write 值、方向、phase 数），两份实现不允许悄悄漂移。

尚未做：把 controller 接进 `gen_vexriscv_soc.py`（需要 CSR 控制、BIST 时钟选择，
以及与 CPU reset 的 boot 顺序约定）。

### 6.1 `deps/autoMBIST` submodule 的现状与边界

已作为 submodule 引入（`https://github.com/ranaumarnadeem/autoMBIST`，
pin 到 `68e722e`，tag v0.7.0）。它是 OpenRAM SRAM macro + sky130 + LibreLane
方向的 MBIST/BIRA/BISR generator，与本仓库当前的 IHP macro 有两处不匹配，
不能直接接上：

| | autoMBIST | 本仓库 |
| --- | --- | --- |
| macro | OpenRAM，wrapper 由它生成 | `RM_IHPSG13_1P_1024x32_c2_bm_bist`（自有 BIST 端口 + 时钟 mux） |
| 序列 | `rtl/march_c/` RTL，3-bit phase（8 个 phase） | `sim/sram/march.py`：6 phase / 10N March C- |

所以本轮不改用它生成控制器，而是先把「序列 + 判据 + 官方模型」闭环做实。
下一步接它时的验收条件：把它的 phase 表逐项映射到 `march.py` 的 6 phase，
两者 word 操作数必须都等于 `10*words`（1024 → 10,240），并让生成的 controller
驱动同一个 `bist_harness`；在此之前 `meta.mbist` 只描述本仓库实际跑过的序列。

### 6.3 以 `deps/autoMBIST` 为参照：序列对齐 + 2D 失效流

`deps/autoMBIST`（pin `68e722e` / v0.7.0）里与 SRAM MBIST 直接相关的是 `rtl/march_c/`
（`march_c_top` / `_fsm` / `_algo`，由 `src/autombist/templates/sp_controller_*.j2` 生成），另有
MATS+、checkerboard、march_ss、BIRA/BISR 修复等。本轮先做两件能立刻验证的事，其余按依赖顺序排队。

#### 6.3.1 序列：把它当成可逐项对照的表

参照的 `march_c_algo.sv` 是 `(phase, op_step)` 表：6 个 phase；phase 1..4 的 `op_step=0` 读、
`op_step=1` 写；phase 0 只写、phase 5 只读；`phase_dir_up` 依次是 up, up, up, down, down, **down**。

我们的表原来在 phase 5 走 **up**。March C- 的最后一元 `⇕(r0)` 允许任意方向，所以两边都"是
March C-"——但那样只能比较"等价"，不能逐项比较，也就无法用参照来约束自己。本轮把 phase 5 固定为
down，同时把 `sim/sram/march.py` 的 M5 从 `EITHER` 固定为 `DOWN`，于是三份（参照 RTL、我们的 RTL、
我们的 Python 参考序列）逐项一致。

`tests/test_mbist_reference_alignment.py` 是这条约束的执行形式：它**解析**参照 RTL 的 case 分支
（不复制表），得到每个 phase 的方向与读/写值，与 `phase_table()` 比对，并检查两边都是 6 phase、
10 次 word 操作。submodule 升级若改了算法，这条会红，而不是两套实现悄悄不同。

#### 6.3.2 失效输出：采纳参照的 2D BIRA 流

参照除 `busy/done/fail` 外还给 `fail_valid/fail_addr/fail_bitmask`：每遇到一次不匹配给出一个周期的
strobe，含行地址和**哪几位**不同——片上 BIRA/BISR 分析器要的正是这个，粘性聚合位给不了。本轮照抄这套
名字与语义：

| 信号 | 用途 |
|---|---|
| `fail_valid` / `fail_addr` | 每次失败比较的一周期 strobe + 行地址 |
| `fail_bitmask` | 该行哪几位不同（`dout ^ expected`） |
| `_fail_bits`（CSR） | 首个失败字的掩码，粘性保存到下次 `start` |

聚合值（`failed` / `errors` / `first_fail_{addr,phase}`）现在与流来自同一个比较项 `fail_now`，两者
不可能不一致。

一处刻意的改动：故障注入钩子从"整字取反"改为**只翻第 0 位**。整字取反会让 `fail_bitmask` 全 1，
"掩码工作正常"与"掩码卡在 FULL"就无法区分——这本身就是一条会假通过的路径。

#### 6.3.3 证据

| 测试 | 内容 | 结果 |
|---|---|---|
| `tests/test_mbist_reference_alignment.py`（3 条） | 解析参照表 vs 我们的 RTL 表；10N / 6 phase；整表比对 | 3 passed |
| `tests/test_mbist_fail_stream.py`（4 条，migen + 4 字桩内存，46 周期/次） | done 粘性、errors 每个读 phase 记一次、首个失败地址/phase、`_fail_bits == 1`、下次 start 清零 | 4 passed |
| `sim/sram/test_sram_mbist.py`（cocotb + Icarus + 官方模型，4 条，11265 周期/次） | 含新增的流测试：实测 `stream = [(777, 1) × 5]`，掩码恰为第 0 位、地址恰为注入地址 | 4/4 PASS |
| `sim/sram/run_sram_tb.py --only bist` | Python 参考序列（M5 改向后）在官方模型上仍全过 | 3/3 PASS |

全量 `pytest tests` = 468 passed（+7），5 skipped（pyosys 的端到端测试，见 §18.7）。

#### 6.3.4 还没采纳的参照能力（按依赖顺序）

| 参照能力 | 现状 | 说明 |
|---|---|---|
| `READ_LATENCY` 参数化的 ISSUE/WAIT/CHECK 状态机 | 未采纳 | 我们硬编码"读后一拍比较"（= 延迟 1）；参照用 `wait_cnt` 支持任意延迟。要做成参数，先得把宏的时序契约写成参数而不是注释 |
| OpenRAM 命名/极性 wrapper（`csb0/web0` 低有效） | 不适用 | 我们直接驱动 IHP `A_BIST_*`，没有 OpenRAM 层 |
| MATS+ / checkerboard / march_ss / march_b | 未采纳 | 参照有 `rtl/mats_plus`、`rtl/checkerboard` 等；我们 `march.py` 只有 C-/C+ |
| BIRA/BISR（`onchip_*_analyzer`、`repair_remap_row/col`） | 未采纳 | 流接口已按它的形状准备好，分析器与修复是下一阶段 |
| 生成器（模板 → RTL）作为唯一来源 | 未采纳 | 现在是"手写控制器 + 解析参照表"；采纳生成器则 `march_c_*.sv` 由模板产出，`BistPorts` 只是另一种 wrapper |

§6.2 的遗留不变：`MbistCSR` 仍未接进 `gen_vexriscv_soc.py`（CSR 控制、BIST 时钟选择、与 CPU reset 的
boot 顺序约定）。

### 6.4 autoMBIST 能不能当默认：一次一致性实验的结论

问题不是"它的 RTL 好不好"，而是**它的宏边界能不能套在我们的宏上**，以及**代价是多少**。两边的端口模型不同：

| | 生成的 wrapper | IHP `RM_IHPSG13_1P_1024x32_c2_bm_bist` |
|---|---|---|
| 使能 | `csb0` / `web0`（两线，低有效） | `A_MEN` / `A_WEN` / `A_REN`（三线）+ `A_BM`（32 位写掩码） |
| 时钟 | `clk0` | `A_CLK` + `A_DLY`（读占满一拍、`A_DOUT` 是寄存器） |
| 测试口 | 无 | `A_BIST_*`，由 `A_BIST_EN` 把整块阵列接口（**含时钟**）mux 走 |

做法（`sim/sram/run_autombist_conformance.py` + `sim/sram/ihp_mbist_port_shim.v`）：

1. `autombist generate --algo march-c`，配置成我们的几何（1024×32、`read_latency: 1`、`we_active_low`）；
2. 用 shim 把 `csb/web` 翻译成 `MEN/WEN/REN`（`BM=FULL`、`A_DLY=1`、`ADDR_WIDTH/DATA_WIDTH` 供 wrapper 回读），
   并驱动宏的**功能口**；
3. 跑**官方 behavioral model**（不是它生成的理想模型），由它自带的 self-checking tb 判定；
4. 第二轮在 shim 里注入"0x303 的第 0 位恒错"（仿真专用，靠 `stuck.txt` 而非加端口——宏的引脚表不属于测试台）。

结果：

| 检查 | 结果 |
|---|---|
| 干净阵列 | **PASS**，25,601 clk cycles |
| 0x303 第 0 位卡死 | **FAIL**（`bist_fail=1`），25,601 clk cycles |
| 本仓控制器同序列 | 11,266 cycles（`run_cycles(1024)` = 11N+2） |
| 代价 | **2.27×** |

**这 2.27× 从哪来**（逐 phase 拆开，两边操作数相同、都是 10N）：

| phase | 本仓 | 生成的 FSM |
|---|---|---|
| 0（只写） | 1 周期/字 | 2（ISSUE + CHECK） |
| 1–4（读+写） | 2（把同地址的写折进读的 CHECK 那一拍） | 5（读 ISSUE+WAIT+CHECK，写再 ISSUE+CHECK） |
| 5（只读） | 2 | 3（ISSUE + WAIT + CHECK） |
| 合计 | **11/字** | **25/字** |

也就是说：**它的 FSM 每个操作都单独走一遍 ISSUE/CHECK，我们把同地址的写叠在读的比较拍上**。覆盖率相同，测试时间差 2.27 倍。这条优化可以反馈给它的模板（`mem_we` 只在 ISSUE 生效；我们的写在 CHECK 生效），但那是上游的事。

**适配层必须做的四件事**（少一件就跑不通，且失败形态都是"看起来在跑"）：使能三线合成、`BM` 驱动、`A_DLY=1`、让 wrapper 能回读 `ADDR_WIDTH/DATA_WIDTH`。另有一条目前**做不到**的：要用 `A_BIST_*` 测试口，wrapper 必须导出 `bist_busy`（生成的 wrapper 没有），否则没人告诉 shim 什么时候该把宏的整块接口（含时钟）接管过去。本实验走功能口，所以互斥**由 wrapper 自己的 mux 提供**——DFT-008 的落点在 wrapper，而不是宏。

**结论**

- **可行性：是。** 生成器 + 约 60 行适配层，在真实宏模型上通过，比较器和逐位掩码都对。
- **当默认：先解决两件。** 一是 2.27× 的测试时间（要么接受，要么把写折叠反馈上游/在适配层自己改 FSM）；二是用真正的 BIST 口需要 wrapper 导出手柄。
- **建议仍是"contract 做默认、生成器做可选引擎"**：默认流 = 满足 `MacroTestContract` 且在官方模型上过回归的实现；新宏族（1r1w/2rw/其它 PDK）用生成器，IHP 1024×32 暂留本仓控制器（周期更短，且它没有 spare，BISR 不适用）。
- **本实验没有证明**：生成 RTL 的**综合/时序**（一行都没综合过）、BIRA/BISR 在这颗无 spare 宏上的适用性（不适用）、以及"生成物版本绑定"——真当默认流就得把生成 RTL 的 hash 写进 pattern/test contract，否则同一份 flow 在不同机器上会产出不同 RTL。

怎么跑：

```
.venv/bin/python -m pip install --target build/autombist-deps jinja2 typer   # 一次性
.venv/bin/python sim/sram/run_autombist_conformance.py
pytest tests/test_mbist_autombist_conformance.py      # 同样的两轮，作为回归
```

## 7. 两套 flow（DFT 关闭 / 开启），同一份生成源

不做两份 Classic flow 副本。`litex_tapeout/flow/variants.py` 从一份 DFT-free
base config 派生出两个变体：

| 文件 | 内容 |
| --- | --- |
| `config.yaml` | 现有 flow，不含任何 `DFT_*` key |
| `config.dft.yaml` | base + `difetto_config(contract)` + `meta.mbist` |

强制约束（都有测试）：base 里若已经有 `DFT_*` key 直接报错（避免两个真相源）；
开启变体必须给 `DftContract`，其 `DFT_BSCAN_EXCLUDE_IO` 就是 contract 的排除
列表，所以模拟/电源/参考 pin 无法通过手写列表进入 boundary scan reg；
两个变体除 DFT key 外完全一致；`meta.mbist` 的操作数直接来自 `march.py`，
配置和实际测试不会互相漂移。

顺带修掉一个分类错误：`EXCLUDED_ELECTRICAL` 原来写的是 `power`，而本仓库
`ip/macro.py::ELECTRICAL_TYPES` 用的是 `supply`。现在同时接受二者，并且
`analog*` 任意子类（`analog_output` 等）一律排除。

## 7.1 把 MBIST 接进 SoC（DFT-009 的落点）

`examples/gen_vexriscv_soc.py` 现在支持 `LITEX_TAPEOUT_WITH_MBIST=1`：
两颗 SRAM 各接一个 `MbistCSR`（`litex_tapeout/ip/mbist.py`），CSR 为
`mbist_{ram,rom}_{start,status,errors,fail}`，并另加 `mbist.json` 记录这次
构建到底接了什么。

三条设计约束是显式处理的：

| 约束 | 做法 |
|---|---|
| BIST 端口真的连上 | `WishboneSRAM(..., bist=...)` 必须在适配器构造时传入，事后无法补 |
| MBIST 不依赖 CPU 启动 | 除了 CSR，还有 `test_session & mbist_start_sync` 两个同步后的 pad 直接起跑 |
| BIST 跑的时候 CPU 不许取指 | `cpu.reset = soc_rst \| cpu_rst \| mbist_*_cpu_hold \| dft_cpu_hold` |

第三行有个坑：SoCCore 自己就驱动 `cpu.reset`（`ctrl.soc_rst \| ctrl.cpu_rst`），
而 Verilog 里同一组合信号的多次赋值是"后者覆盖"，所以只写 hold 会把系统复位
整个抹掉。现在是把原两项重复出来再 or 上 hold，`test_the_core_is_held_...`
会检查最终表达式里 `soc_rst`、`cpu_rst` 与两个 hold 都在。

`tests/test_vexriscv_mbist_soc.py` 检查的是生成物：两颗宏的 `A_BIST_*`
全部由 `mbist_*` 信号驱动（不是 `1'd0`）、CSR 寄存器/状态线存在、pad 通路
`mbist_start & test_mode` 存在、以及 yosys 综合后没有 `Warning: Wire`
未驱动网表且两颗宏仍在。这条测试抓到一个真 bug：`MbistCSR` 起初把
controller 当普通属性而不是 `self.submodules.ctrl`，migen 不收集它，
BIST 端口就成了无驱动 wire。

尚未做：BIST 时钟与系统时钟仍是同一个（独立 test clock 需要单独时钟域），
以及 ROM 的 March 会擦掉镜像（只能在 test mode 下跑，之后必须重载）。

## 7.2 真正的 DFT flow 入口（`litex_tapeout/flow/dft_run.py`）

```bash
.venv/bin/python -m litex_tapeout.flow.dft_run --profile vexriscv          # 写两套 config
.venv/bin/python -m litex_tapeout.flow.dft_run --profile vexriscv --json   # 证据记录
```

- 契约来自真实引脚：SRAM 的 blackbox 端口表（`ihp_sram._SIGNAL_PORTS`）加
  LEF-only 的电源脚（`VDD!`/`VDDARRAY!`/`VSS!`），所以电源与
  `A_BIST_*` 一定落在 `DFT_BSCAN_EXCLUDE_IO` 里，`A_DOUT`/`A_ADDR` 不会；
- 输出写到 profile 自己的目录：配置用 `dir::` 相对路径引用网表，换个目录就会
  指向不存在的文件；
- `capabilities()` 把"这台机器能做什么"变成数据（nix-shell / openroad / 系统
  yosys 是否有 `sdff_cut` / difetto 源码与 flake 是否存在 / `cut.py` 是否已
  patch），`evidence()` 据此给出 `ready` 或 `blocked`，并列出缺什么；
- **任何规则都不会因为 flow 存在就变成 pass**：`rules_proven` 在真实运行产出
  网表、pattern、coverage 之前恒为空，`measurements` 全为 `null`。这一条是
  针对本轮那个"X 全相等导致假通过"的直接防御。

当前这台机器上的实测：`status: blocked`，缺 `openroad`（在 nix shell 里），
其余能力（`cut.py` 已 patch、difetto/librelane 源码、插件源码）都在。

### 7.2.1 自己组合 shell：仓库根的 `flake.nix`

反向做：不设法用上游的 shell，而是由本仓库组合两者：

```nix
inputs = {
  librelane.url = "git+file:./deps/librelane";
  difetto.url   = "git+file:./deps/difetto";
  difetto.inputs.librelane.follows = "librelane";   # 关键：用我们的 librelane
};
```

`devShells.<system>.default` = `librelane-shell.override { extra-packages = [yosys-difetto openroad python3];
librelane-plugins = ps: [librelane-plugin-difetto]; }`，overlay 由
`difetto.overlays.default` 组合（它带来 `sdff_cut` 的 yosys、打过 scan 优化的 openroad
和 LibreLane 插件）。用：

```bash
nix --extra-experimental-features "nix-command flakes" develop .          # 进 shell
nix --extra-experimental-features "nix-command flakes" develop . -c librelane flow/ihp130/vexriscv/config.dft.yaml
```

`dft_run.evidence()["next"]` 给的就是第二条命令（`shell_command()` 生成）。

三个踩到的坑，都记在这里免得再试一遍：

| 写法 | 结果 |
|---|---|
| `nix-shell deps/difetto` | ❌ `default.nix` 是函数，参数靠外层注入：`cannot evaluate a function that has an argument without a value` |
| `inputs.<x>.url = "path:./deps/difetto"` | ❌ `path:` 会把 submodule 的 `.git`（gitfile）一起拷进 store，nix 顺着它找到上层仓库，报 `path '/flake.nix' does not exist` |
| `inputs.<x>.url = "git+file:./deps/difetto"` | ✅ 可用；nix 会警告相对路径将被废弃，并拒绝写 `flake.lock` |

因为没有 `flake.lock`，版本钉住靠的是**上层仓库的 submodule gitlink**（两个 deps
都是 pinned commit），组合本身（overlay 顺序、插件注入、`follows`）则由 `flake.nix`
唯一描述，这正是"反向组合"想达到的效果。

成本提醒：`difetto.overlays.default` 会给 OpenROAD 打 scan-optimisation 补丁，
而补丁过的 openroad 必须**从源码重建**，所以进完整 shell（`.#default`）比只取 yosys
贵得多。只做 `sdff_cut` 用另一个 shell：

```bash
nix --extra-experimental-features "nix-command flakes" develop .#cut   # yosys + 插件，秒级
nix build .#yosys-difetto-bin                                          # 同上，作为产物
```

`.#cut` 与 `packages.yosys-difetto-bin` 都是 `symlinkJoin [yosys yosys-difetto]`。
这一步是必要的：`yosys-difetto` 产物里**只有插件**
（`share/yosys/plugins/difetto.so`），没有 yosys 可执行文件；而用系统 yosys 加载它会
直接 ABI 失败（`undefined symbol: _ZN5Yosys4Pass14formatted_helpEv`），
因为插件是按 nixpkgs 里那个 yosys 编的。但合并 prefix **还不够**：`plugin -i difetto` 会去 yosys 二进制里编译进去的 datadir
（它自己的 store 路径）找，而不是合并后的 prefix，所以用 `plugin -i difetto` 仍会报
`No such command or cell type: sdff_cut`。可靠写法是显式给插件路径，`.#cut` 的
`shellHook` 已导出该变量：

```bash
yosys -m "$DIFETTO_PLUGIN" -p "help sdff_cut"
```

已实测（`.#cut` 内、真实 VexRiscv 网表）：

```
-- Running command `help sdff_cut' --      ->  sdff_cut      （可用）
sdff_cut -json_mapping scan_mapping.json -test_mode test_mode -clock sys_clk \
         -macro u_ram -macro u_rom ; stat  ->  TRY3_EXIT=0
```

三点经验：`-test_mode/-clock` 对 `sdff_cut` 是**必填但被忽略**（只给一个名字即可）；
`-macro` 每个实例一次。切前切后的实测对比（同一套 read/proc/flatten 命令）：

| | `RM_IHPSG13` 实例数 | 端口声明数 |
|---|---|---|
| 切前 | 2 | 49 |
| 切后（`-macro u_ram -macro u_rom`） | **0** | **83** |

也就是说两颗宏确实被切成 cutaway 电路的输入/输出，`DFT_MACRO_CUT_LIST` 被真正执行
（exit 0，无报错）。

注意这仍然是对**未做 techmap** 的网表跑的：翻转器还是 `$dff`，没有 scan cell 替换，
所以它证明的是"宏切除"这一环，还不是完整 DFT flow，也没有 ATPG coverage。

已实测：`nix eval .#devShells.x86_64-linux.default.drvPath` 成功（EXIT=0，返回一个
`devshell.drv`），说明组合可求值。但完整 shell（`.#default`）会强制**从源码重建打过补丁的
OpenROAD**（小时级）；跑 DFT 链条不需要它，因为 `sdff_cut` 只需要 yosys，ATPG 只需要
quaigh/nl2bench。所以 `.#cut` 现在同时带上这三样：

| 工具 | 来自 | 用途 |
|---|---|---|
| `yosys` + `difetto.so` | `symlinkJoin [yosys yosys-difetto]` | `scan_replace` / `sdff_cut` |
| `yosys-abc` | 同一个 yosys 产物 | `abc -liberty` 工艺映射 |
| `quaigh` 0.0.6 | `difetto.legacyPackages.<system>.quaigh` | 解析式 ATPG |
| `nl2bench` + `pyosys` 0.62 | `difetto.legacyPackages.<system>.python3` | cutaway → BENCH |

`quaigh` / `nl2bench` 不在 LibreLane 的 package set 里（`librelane.legacyPackages.<system>.quaigh`
报 `attribute 'quaigh' missing`），只在 difetto 自己的 `legacyPackages` 里，所以从那里取；
`pyosys` 版本必须与插件所对应的 yosys 一致，实测两边都是 0.62。

### 7.2.2 Scan / ATPG 链条：五步、边界和顺序

`litex_tapeout/flow/scan_chain.py` 把整条链描述成数据（`STAGES`）并生成可复现的命令
（`command()`）；`measure()` 从产物里**读回**结果。五步，其中两步不是 yosys pass：

| 顺序 | 工具 | 命令 | 依赖它成立的原因 |
|---|---|---|---|
| map | yosys | `synth -flatten` → `abc -liberty` → `dfflibmap -liberty` → `techmap` → `opt -fast` → `abc -liberty` | `scan_replace` 按 cell **类型名**替换，网表没映射到库单元就什么都看不到 |
| ports | python/pyosys | `add -input scan_enable 1` / `add -input scan_in 1` / `add -output scan_out 1` | 链要有入口和出口；功能 RTL 里没有这些端口 |
| scan | yosys | `scan_replace -json_mapping <mapping>` | 映射文件由实际使用的库生成（4 对：`dfrbp_1/2`、`dfrbpq_1/2` → `sdfrbp*`） |
| stitch | python/pyosys | 按实例名排序串 `SCD←上一级 Q`、`SCE←scan_enable`、末级 `Q→scan_out`，写 `chain.yml` | 链是"每个 scan cell 恰好一次"可检查的前提 |
| cut | yosys | `sdff_cut … -macro u_ram -macro u_rom` | 每个 scan flop 变成一个输入/输出对，两颗宏变成管脚组 |

然后 `nl2bench`（cutaway → BENCH）与 `quaigh atpg`（BENCH → 图样 + coverage）
各是一步。三个 yosys 调用是**三个进程**，因为端口只能在"综合之后、scan 之前"加进去，
而那不是 yosys pass；边界也正是真实 flow 的 step 边界，落在边界上的网表是可以被人检查的。

四个**实测**出来的坑，都不是靠读文档能看出来的：

1. **顺序错了不会报错，只会静默地什么都不做。** 在没做工艺映射的网表上跑
   `scan_replace`，替换数是 **0**（网表里还是 `$dff`/`$dffe`/`$sdffe`），`sdff_cut`
   随后写出一个 4 端口、flop 还在里面的 "cutaway" —— 文件存在、语法正确、毫无意义。
   映射之后同一份网表是 **2602 / 2602**。
2. **`synth` 自己不做 liberty 映射**：它的 `map` 段结尾是 `abc -fast`，而且**从不调用
   `dfflibmap`**。更隐蔽的是 `dfflibmap` 会把**带 enable 的 flop 变成 flop + `$mux`**
   （这个库没有 enable 单元），于是网表里重新出现 RTLIL 单元；`write_verilog` 把它们写成
   三元 `assign`，`nl2bench` 读回来就是 `$mux`，直接
   `AssertionError: Unknown cell $mux- are you sure the design is combinational?`。
   修法是 `dfflibmap` 之后再 `techmap` + `abc -liberty` 一次。
3. **LiteX 会丢掉没有用到的 pad。** 实测：三个 pad 只 `platform.request()` 一个输入，
   生成的 `vexriscv.v` 里只有 `scan_in` 留下；`scan_out`（输出）因为没人驱动而消失。
   所以三个扫描端口不在 RTL 里申请，而是在**即将被扫描的网表**里加 —— 那里才是它们
   物理上存在的位置。而且必须用 `add -input/-output`：`addWire` + `port_input` 只把
   wire 写进模块体、不写进模块头，下一个 reader 直接报
   `ERROR: Module port \`scan_enable' is not declared in module header.`
4. **宏的 blackbox 定义不会跟着网表走。** 分三个 yosys 进程之后，`sdff_cut` 在只读
   `3-scanned.v` 的会话里报 `ERROR: Macro \u_rom's type … has no definition.`，
   因此 `definitions=`（`sram_bb.v`）在每个 phase 都要重新读一次 —— 这与真实 flow 把宏
   作为独立 view 提供给每个 step 是同一件事。

真实 VexRiscv SoC（`build/ihp130/vexriscv`，`sg13cmos5l_stdcell_typ_1p20V_25C`）实测全链：

| 指标 | 实测值 |
|---|---|
| 映射后 flip-flop | 2602（全部 `sg13cmos5l_dfrbpq_1`），未映射 0 |
| `scan_replace` 替换 | 2602 / 2602 → `sg13cmos5l_sdfrbpq_1` |
| 扫描端口 | `scan_enable`(in)、`scan_in`(in)、`scan_out`(out)，由 ports 步加入 |
| chain | 1 条，长度 2602，**每个 scan cell 恰好一次**（missing 0 / duplicate 0） |
| chain 连线 | 头接 `scan_in`、逐级 `SCD←上一级 Q`、`SCE` 共用、末级接 `scan_out`，全部为真 |
| cutaway 端口 | 2609 输入 / 2636 输出 |
| cutaway 残存时序单元 | **0**（组合网表） |
| quaigh faults | unique 47998 |
| **压缩后覆盖** | **99.25%（1951 条图样；随机图样阶段是 87% 左右）** |

### 7.2.3 chain.yml 与"链是对的"这件事

`chain.yml` 用的是 difetto 的 schema：

```yaml
- name: chain_0
  partitions:
  - name: default
    scan_lists:
    - insts:
      - _15410_
      - _15411_
```

谁是**权威**：网表。`chain_report()` 拿 `3-scanned.v`（有哪些 scan cell）与
`4-chains.yaml`（链声称包含谁）对照，再解析 `4-chained.v` 里每个 cell 的 `SCD/SCE/Q`
连接，得到三个彼此独立的事实：

| 事实 | 缺了它会怎样 |
|---|---|
| `complete` | 链里少一个 flop → 它永远不被 shift，任何工具都不会报错 |
| `connected`：head / 逐级连接 / 共用 `SCE` / sink | 链在文件里"看起来"完整，网表里可能根本没接上 |
| `scan_ports` | 链没有出口（LiteX 就会这样）时先暴露出来，而不是等到缝合失败 |

`connected` 在没有 `4-chained.v` 时是 `None`（**未知**，不是通过）。这一条是被实测出来
才写进去的：最初的 stitcher 自己比较 `SigSpec` 字符串来判断"我接好了"，那个比较在真实
网表上返回 false（pyosys 的 `SigSpec` 表示不同），于是报告说没接上、而网表其实是接上的。
把检查搬到"解析写出来的网表"之后，写的和检查的是同一个东西。

剩下的 gap（下一批；物理链需要 `.#default` 那个小时级 shell，其余都不需要）：

| 缺口 | 说明 |
|---|---|
| 物理链 | `Difetto.Chain`（OpenROAD `chain.tcl`）在 PnR 里按位置/线长优化后缝合；同一份 `chain.yml` 解析器直接可读 |
| 回放 | 见 §7.2.4：12 条图样 × 2917 个对照点 = 35004，**全部匹配**（最后 213 个是宏读数据的位序 bug，已修） |
| SRAM 内部测试 | 宏已被 cut 出 ATPG 网表，内部故障模型仍要靠 MBIST（已实现，见 §6） |

### 7.2.4 把图样真的 shift 过链：`chain_sim`

`chain_sim` 把 quaigh 的图样在**缝合后的网表**上回放，用库自带的 Verilog 模型仿真：

| 阶段 | 做什么 | 对照什么 |
|---|---|---|
| load | `scan_enable=1`，把 `.q` 状态按链序 shift 进去（2602 拍） | — |
| settle | 云逻辑稳定后采样 `serial_tx` 与宏引脚 | golden 输出 |
| capture | `scan_enable=0`，一拍 | — |
| shift out | 2602 拍移出，逐级比较 | 图样的 `.d` 值 |

golden 输出来自 `quaigh sim`（图样文件里只有输入，没有输出）。六个**实测**出来的坑：

1. **PDK 库模型在 iverilog 下全是 x。** 模型把行为挂在 `delayed_CLK`/`delayed_D` 这些
   网上，由 `specify` 段驱动；iverilog 明确说
   `Timing checks are not supported and delayed signal ... will not be driven`。
   实测：单颗 `sdfrbpq_1` 加任何激励都保持 x —— 头几轮"回放 mismatch"因此毫无意义。
   `prepare_models()` 把这些网系回源信号（只丢时序、不丢逻辑）；之后同一颗 flop 的
   行为是 SCE=1 走 SCD、SCE=0 走 D、RESET_B=0 清零。
2. **总线位序。** 字符串按升序放（位置 `offset+bit` 就是引脚 bit），TB 用
   `[offset +: width]` 驱动、`[offset+bit]` 比较。一开始按 MSB 优先放，整条
   `A_ADDR`/`A_DOUT` 全错位，表现正好是"宏引脚全不匹配、flop 全匹配"。
3. **时钟不能由向量给。** 回放自己驱动 `sys_clk`，所以 `u_ram/A_CLK = BUF(sys_clk)`
   这类输出无法用图样里那一位对照，必须显式排除，否则永远记成 mismatch。现在由
   `clock_driven()` 对 bench 求每个宏输出引脚的传递支撑集，把"只由 `sys_clk` 支撑"的引脚
   从对照里去掉，写进 `chain-sim-plan.json` 的 `clock_pins`，TB 里也不再生成它们的比较。
   实测正好是 `u_ram/A_CLK` 与 `u_rom/A_CLK` 两个（原来各 8 条，共 16 个 mismatch）。
4. **`$readmemb` 的顺序陷阱（这一轮定位到的 5% 残差来源）。** 向量数组必须用升序声明：
   `$readmemb` 把最左边的字符填进最左边的位，只有 `[0:N-1]` 才让"字符串下标 = 位下标"。
   `primary` 写成了 `reg [1:0]`，于是图样的 `serial_rx` 位被驱动到 `sys_rst` 上——12 条
   图样里有 7 条把 `sys_rst` 拉成 1，而 367 个 flop 的 D 锥含 `sys_rst`，期望值为 1 的
   那些全部记成 mismatch。改成 `[0:1]` 之后 mismatch 从 1561 降到 213。回归守卫是
   `test_no_vector_the_testbench_reads_is_declared_backwards`：TB 里每个 `$readmemb`
   数组都必须是 `[0:N]`。

5. **驱动时不能和采样边沿同拍（本轮修掉的第二个测试台 bug）。** 原来自 `posedge` 返回后
   立刻赋值 `scan_in` / `scan_enable`，测试台与 DUT 的采样位于同一个 active region。改成
   一律在 `negedge` 驱动、`posedge` 采样之后再到下一个 `negedge` 取稳定点，capture 只保留
   唯一一个 `scan_enable=0` 的上升沿，`scan_enable` 到下一个下降沿才复位。守卫是
   `test_the_testbench_drives_on_the_falling_edge`。实测：改前逐 cell dump Q 会看到状态
   整体错位一格（`state[p] == expected[p+1]`，2601/2602），改后 L1 为 0（见下表）。
   改后 12 条图样的总数仍是 213/35028——所以这个 race 在本例里没有改变结论，但它让测量
   不再依赖事件顺序，下面那张表才有意义。

6. **宏读数据寄存器的位序（213 → 16 → 0 的真正来源）。** TB 用
   `dut.<inst>.dout_reg = macro_drive[k][offset +: width]` 给宏输出赋值，而 `macro_drive`
   声明为升序 `[0:63]`、`dout_reg` 是降序 `[31:0]`：part-select 把字符串位置 0 映射到
   **bit 31**。于是设计读到的是**反序**的 ROM/RAM 字，`rom_bus_dat_r[10]` 顺着
   `slave_sel_r` 传到 `a22oi` 之后的 flop D 上，表现成"捕获值精确取反"。改成逐位赋值
   `dut.<inst>.dout_reg[bit] = macro_drive[k][offset + bit]`，与比较侧（同样按
   `[offset + bit]` 逐位比较）用同一套下标。守卫：
   `test_the_macro_read_data_is_driven_bit_by_bit`。坑 2 当时只修了比较侧和 `A_DOUT` 的
   `[offset +: width]` 驱动，宏输出寄存器这一侧没改；两个方向都对齐，位序才真正一致。

实测（12 条图样 × 2917 个对照点 = 35004）：

| 指标 | 实测值 |
|---|---|
| 图样 | 12 条（另有 4 条因 `sys_rst=1` 跳过：异步复位会清掉链，无法 shift） |
| 链载入/移出 | 12 × 2602 拍，`scan_out` 逐级比较 |
| 装载后的 Q | 与图样的 `.q` 逐 cell 一致 |
| 宏引脚 + `serial_tx` | 314 + 1 位，**全部匹配** |
| 捕获的 `.d` | 12 × 2602 位，**全部匹配** |
| 合计 | `checks=35004, mismatches=0`（`8-chain-sim.json`） |

所以这一步现在是**通过项**：`checks=35004, mismatches=0`，写进 evidence 的
`pattern_mismatches` 为 0。"是不是图样的问题"另外用独立 oracle 否掉过一次，这条 oracle
仍然有效：

| 事实 | 怎么得到 |
|---|---|
| 网表、golden、bench 三者一致 | 直接用 Python 对 `6-cutaway.bench`（30137 个门）求值，12 条图样 × 2920 个输出与 `8-golden.txt` **逐位相同**（`cutaway_eval.py`）。没有 Verilog、没有链、没有 TB |
| 直接仿真 `5-cutaway.v` | 12 条图样 × 2920 输出只差 `scan_out` 一位，其余与 golden 逐位一致（`scan_out` 是链的输出，cutaway 里没有链） |
| 所以残差在回放侧 | 上面两条排除了"图样带 don't-care""时钟/复位语义不同""宏输出没驱动""库模型极性" |

这一条通过项**覆盖什么、不覆盖什么**（evidence 的措辞按这张表写）：

| 覆盖 | 不覆盖 |
|---|---|
| `sg13cmos5l_stdcell` 库模型 + 缝合后的网表 + quaigh 图样三者一致 | 物理链：PnR 里按位置/线长缝合后的链（还是 `.#default` 那条小时级路径） |
| 2602 级链的装载、capture、移出全通 | ATPG 故障覆盖率（那是 `8-golden.txt` 之前的事） |
| 314 个宏引脚边界 + `serial_tx` | SRAM/ROM 内部故障模型（宏已被 cut 出 ATPG 网表，内部靠 MBIST，见 §6） |
| 4 条 `sys_rst=1` 的图样被跳过并计数 | 那 4 条图样确实没有被验证 |

### 残差定位：宏读数据位序（已定案）

上一轮停在"26 个 flop 的 D 输入不一致，差异在 Yosys 拼接 `assign` 之后"。这一轮把锥走完，
结论是**回放侧的一个位序 bug**，既不是 `sdff_cut`、也不是库模型：

| 步 | 做法 | 结果 |
|---|---|---|
| 1 | `cone_diff.py` 逐层比对两侧共享网（2602 个状态位 + 全部总线） | 差异沿 `slave_sel_r` 收敛到一颗 `a22oi` 门，其输入 `rom_bus_dat_r[10]` / `ram_bus_dat_r[10]` 不一致 |
| 2 | 这两个网由宏的读数据驱动（`u_rom/dout_reg` / `u_ram/dout_reg`） | chained 侧 = 1，cutaway 侧 = 0 |
| 3 | 看 TB 怎么给 `dout_reg` 赋值 | `dout_reg = macro_drive[k][offset +: width]` |
| 4 | 位序 | `macro_drive` 升序 `[0:63]`、`dout_reg` 降序 `[31:0]`：part-select 把字符串位置 0 映射到 bit 31，设计读到的是反序的字 |

四级定位（同一次仿真里每级都 dump，2602 个 cell 各一位）这一轮全部重跑：

| 级 | 比较 | 修复前（第 1 条图样） | 修复后 |
|---|---|---|---|
| L1 | 装载后的 Q vs 图样的 `.q` | 0/2602 | 0/2602 |
| L2 | 仿真里每个 cell 的 D 网 vs 由 L1 状态算出的 bench `.d` | **26/2602** | **0/2602** |
| L3 | capture 后的 Q vs L2 的 D | 0/2602 | 0/2602 |
| L4 | 移出流 vs capture 后的 Q | 0 | 0 |

L2 的 26 个正是位序 bug 的直接证据：反序的宏数据经过 `slave_sel_r` 之后只污染了 26 个
flop 的 D。这也解释了当初"精确取反"的错觉——`a21oi`/`oai` 这类门碰巧与被反序的数据位落在
同一批 flop 上，于是 `sdff_cut` 和库模型被无辜怀疑了一轮。

## 8. Coverage 报告方式

不输出单一百分比。分别报告：eligible scan flop coverage、目标 fault 检测率、
testable fault coverage、excluded/aborted/undetected/untestable 数量、SRAM
fault-model coverage、analog specification coverage、pad/interconnect coverage。
`DftContract.report()` 目前只承载 `unproven` 规则与排除理由，等 ATPG/MBIST 结果
落地后再由 EvidenceRecord 汇总成该结构。

## 9. 与母本 Fault 的对照：本轮补的两处

目标是把 `deps/difetto` 补到母本 `AUCOHL/Fault` 的状态。为了不靠印象，这一轮先把母本
clone 下来逐文件对照（Fault 是一个 Swift 包，`Sources/Fault/*.swift`），再把差距分成三类：
difetto **真的没有**的、**底层工具已经有只是没接**的、**路径不同但等价**的。

### 9.1 对照表（源码级）

| 能力 | Fault | difetto（本轮前） | 本轮之后 |
|---|---|---|---|
| ATPG 后端 | Atalanta / PODEM（外部进程，`Entries/atpg.swift`） | Quaigh（SAT） | 不变 |
| 静态图样压缩 | 自己实现：`Compaction.swift`，先取 essential faults 再贪心覆盖 | 依赖 Quaigh 内部压缩 | 不变；但**报出去的覆盖率改成压缩后的那个数**（见 9.2） |
| 黄金输出仿真 | `Simulator`（pyverilog 内核） | `quaigh sim` | 不变 |
| 独立 fault simulation | 有：`Simulation.swift` | 无 | **仍缺** |
| Per-fault 覆盖率 | 有：`CoverageMeta { ratio, faultPoints, sa0Covered, sa1Covered, sa0Uncovered, sa1Uncovered }` | 只有 quaigh 打印的一个总数 | **仍缺**（现在至少总数可核对：unique / detected / patterns 三个指标一起报） |
| Fault site 枚举 | 有（`faultPoints`） | 无 | 仍缺 |
| PRNG / 随机图样 | `RNG.swift` + `TVGenerator.swift` | 调用了 Quaigh 的随机阶段，但**无法配置** | **可配置**：`DFT_ATPG_NUM_RANDOM` / `DFT_ATPG_SEED` / `DFT_ATPG_NUM_CYCLES` |
| Redundant fault | 有分类 | Quaigh 默认先删掉，无法保留 | **可保留**：`DFT_ATPG_REDUNDANT_FAULTS` → `--with-redundant-faults` |
| 外部图样导入 | `Entries/asm.swift`（`asm` 子命令） | 无通用入口 | 仍缺 |
| JTAG TAP 插入 | `JTAG.swift` + `Entries/tap.swift` | 无 | 仍缺 |
| SVF 生成 | `SerialVectorFormat.swift` | 无 | 仍缺 |
| 边界扫描 | `BoundaryScanRegister.swift` | Yosys pass `boundary_scan.cc` | 不变 |
| 扫描链缝合 | 静态顺序：内部链 + BSR 拼成一条，`-cellModel` 校验 | OpenROAD `chain.tcl` + `scan_opt`（物理感知 + 线长优化） | 不变（这一侧 difetto 更强） |
| 多链 | 也是单链（`chainInternal` / `chainTop` 各一条） | 单链，而且是**硬断言**（`assemble.py`、`chain.py`、`validate_chain.py`、`run_tvs.py` 各一处） | 仍单链 |
| Macro / blackbox | 有 | 已打通 `sdff_cut -macro`（本仓库上一轮） | 不变 |
| 图样 ↔ 产物的绑定 | `Metadata.swift`（Swift Codable） | 无：`zip()` 到短的一方就停 | **新增 contract**（见 9.3） |
| DFT 专用 LEC / STA | 无 | 无 | 两边都缺 |

两条结论，都是读源码得到的，不是猜的：

1. **多链不是"difetto 落后于 Fault"**——`chainInternal`/`chainTop` 也是各一条链。它是两边
   共同的缺口，所以 P0-A 的活是为 difetto 建 Scan Architecture IR，而不是"照抄母本"。
2. 真正落后的是 **fault simulation / per-fault 报告 / JTAG / SVF** 这四项，以及一条被忽略
   的**数据完整性**问题——那一条比前四项都便宜，而且先修它，其余四项的结论才可信。

### 9.2 覆盖率报的是哪一个数（已修）

`QuaighATPG` 原来用 `coverage_rx = re.compile(r"([\d.]+)% coverage")` 逐行找，**第一处匹配
就 break**。Quaigh 每个阶段都打一行，第一行是随机阶段：

| 阶段 | 图样 | 检出 | 覆盖率 |
|---|---|---|---|
| 随机（`Generated … random patterns`） | 448 | 42328/48000 | 88.18% |
| 静态压缩后（`Kept … patterns`，真正写进文件的那批） | 1949 | 47640/48000 | 99.25% |

也就是说，写进 `design__atpg__coverage` 的是**压缩前**的数（88.18%），而后面
`QuaighSim` / `AssemblePatterns` / `SimulateTestVectors` 跑的是那 1949 条。

现在 `scripts/common/atpg_report.py` 读**整个**日志：保留每个阶段，取最后一个作为覆盖率，
并且交叉校验——各阶段声明的 fault universe 必须一致、detected 不能超过总数、`Kept N
patterns` 必须等于文件里实际的图样条数（`check_pattern_count`）。指标变成：

| 指标 | 含义 |
|---|---|
| `design__atpg__coverage` | 压缩后（即真正被验证的那批图样）的覆盖率 |
| `design__atpg__coverage__random` | 压缩前随机阶段的覆盖率（对照用） |
| `design__atpg__faults__unique` | 唯一故障数（48000） |
| `design__atpg__faults__detected` | 检出数（47640） |
| `design__atpg__patterns` | 写出的图样条数（1949） |

日志里没有覆盖率行、或者数与文件对不上，现在会让步骤**失败**，而不是报一个静默的数字。

### 9.3 图样与产物的绑定（新增）

`assemble.py` 的重写完全是位置式的：某一位的含义由它在
`chain.partitions[0].scan_lists[0].insts` 里的下标决定，而比较侧是 `zip(tvs, au)` ——
**到短的一方就停**。所以一个被截断的、或者来自另一次运行的图样文件，看起来和好文件一样，
而且"通过"的图样条数比 ATPG 生成的少。

新增 `scripts/common/contract.py`（只用标准库）：`assemble.py` 在写图样时同时写一份
`<design>.pattern-contract.json`：

| 字段 | 内容 |
|---|---|
| `schema_version` / `fault_model` / `bit_order` | 1 / `stuck-at` / `msb-first`，不认识就拒绝，不猜 |
| `pattern_count` / `input_width` / `output_width` / `chain_length` | 计数与宽度 |
| `inputs` | cut 网表、bench、chain YAML、config、raw_tvs、raw_au、工艺 mapping 的 SHA-256 |
| `outputs` | tvs / au / mask 的 SHA-256 |

| 谁 | 做什么 |
|---|---|
| `assemble.py` | 先用名字解析全部端口（缺一个就报错并列出名字，不再 `KeyError`），再按宽度逐条检查图样；`zip(..., strict=True)`；写出 contract |
| `run_tvs.py` | 起仿真前 `load` + `check_files(groups=("outputs",))`（输入侧的 digest 由持有它们的步骤负责）+ `check_batch`；两路图样用 `itertools.zip_longest` 并显式拒绝长度不等；`mask` 长度必须等于 `chain_length`；一个图样都没跑也不许算通过 |

### 9.4 本轮验证

| 项 | 结果 |
|---|---|
| 新单测 `tests/test_dft_pattern_contract.py` | 23 passed（contract 的往返/digest/宽度/计数/批次、ATPG 日志解析、以及"步骤确实用了这两个模块"的源码守卫） |
| 全量 `pytest tests` | **373 passed, 2 subtests passed**（254 s；本轮之前 350） |
| 真实日志解析（`build/ihp130/vexriscv/dft/atpg.log`，带 `\r` 进度条的原文件） | `coverage=99.25`、`random_coverage=88.18`、`unique=48000`、`detected=47640`、`patterns=1949`；同一目录 `7-test-vectors.txt` 里正好 **1949** 条图样，`check_pattern_count` 通过 |
| 端到端 `deps/difetto` 自带 `test_spm`（sky130A，PnR→ATPG→Test 三段） | **本轮未完成**：`nix develop .#default` 需要现场构建/拉取 cocotb 等派生包，卡在 nix 的 source 下载上（16 分钟 0.3% CPU），已终止 |

因此本轮**验证了什么、没验证什么**要说清楚：

| 已验证 | 未验证 |
|---|---|
| `contract.py` / `atpg_report.py` 的行为（23 个用例，含真实日志原文） | `assemble.py` / `run_tvs.py` 走真实 nix 环境的端到端（依赖上面的 dev shell） |
| 两个模块确实被 `assemble.py` / `run_tvs.py` / `steps.py` 调用（源码守卫） | 新加的 4 个 config 变量在真实 flow 里的取值与效果 |
| 五个文件语法可编译（`py_compile`） | LibreLane 对新增 `DesignFormat("contract")` 与新增 `inputs` 的实际调度 |

### 9.5 下一轮（按依赖顺序）

1. **独立 fault simulation + per-fault 报告**（P0）：在 BENCH 上做 stuck-at 枚举与模拟，
   输出 Fault 里 `CoverageMeta` 那种结构（faultPoints / covered / uncovered 分 sa0/sa1），
   再用它复核 Quaigh 报的 99.25%。这一步和 difetto 现有的 `WriteBench` 输出天然对接。
2. **多链**：Scan Architecture IR，然后改 `assemble` / `validate_chain` / `run_tvs` 里那四处
   单链断言，`chain.tcl` 的 `-max_chains 1` 才只是其中一个开关。
3. **JTAG TAP + SVF**：Fault 的 `tap` 子命令与 `SerialVectorFormat.swift` 是参考实现。
4. **DFT 专用 LEC 与 STA**：`quaigh check-equivalence` 已经可用，可以先做 test_mode=0 的
   功能等价，再补 shift/capture 的独立 SDC。

## 10. 独立 fault simulation：让覆盖率不再是自己给自己打分

上一轮把"报哪个数"和"数是否属于这批图样"都修好了，但那个数仍然只有一个来源：`quaigh
atpg`。工具如果读错网表、折叠错、或者写错图样，覆盖率和错误会是同一个方向的，下游看不出
来。Fault 的解法是**自己再算一遍**（`Simulation.swift` + `CoverageMeta`：逐故障列出
sa0/sa1 的 covered / uncovered）。这一轮给 difetto 补上同一件事。

### 10.1 做法

`scripts/common/faults.py`（纯标准库）+ `scripts/common/fault_coverage.py`（驱动 + 自检），
新步骤 `Difetto.FaultCoverage` 接在 `DifettoATPG` 的 `QuaighSim` 之后：

| 决定 | 为什么 |
|---|---|
| **不做自己的等价折叠** | 故障表就是**未折叠**的那份（165726 条）。折叠可以让一个故障因为某条没人验证过的规则消失；折叠以后要加，也是加在这张表**之上**的归约，而不是替换它 |
| **位并行到图样** | 一条网的值是一个整数，bit *i* = 该网在第 *i* 条图样下的值。整个图样集的操作次数和一条图样一样 |
| **只重算扇出锥** | 一个 stuck-at 只能改变它可达的网，所以只重算锥内的门，其余沿用一次算好的好值 |
| **先自检再报数** | 用网表算出的好值必须**逐位复现 golden 输出**（`raw_au`）。对不上就报错退出，因为此时任何覆盖率都没有意义 |
| **不改动词表和网表** | 只读 `bench` / `raw_tvs` / `raw_au`；故障名用网表的名字（`_1234_`、`_5678_/A1`） |

### 10.2 实测（IHP VexRiscv，1949 条图样）

| 项 | 独立仿真（本轮） | Quaigh 自报 |
|---|---|---|
| 故障表 | **165726**（未折叠） | 48000（等价折叠，且默认去掉冗余） |
| 检出 | **165381** | 47640 |
| 未检出 | **345**（sa0 184 / sa1 161） | 360 |
| 覆盖率 | **99.79%** | 99.25% |
| 自检 | 2920 个输出 × 1949 条图样，**逐位全部复现** | — |
| 用法 | `DFT_FAULT_SIM`（默认开）、`DFT_FAULT_SIM_MAX_FAULTS` 截断、`DFT_FAULT_SIM_UNDETECTED_EXAMPLES` 列出未检出项 | — |

指标：`design__faultsim__coverage` / `…__faults` / `…__faults__detected` /
`…__faults__undetected`，以及把 Quaigh 自己的数并排放进来的
`design__faultsim__coverage__atpg_reported` 与 `…__atpg_detected`。

**这两组数不是同一个集合**（一个是未折叠 165726，一个是折叠后 48000，且默认去掉了冗余
故障），所以不能按相等比较。但**未检出数量落在 345 vs 360（差 4%）**，这件事本身是有信息
的：如果 Quaigh 的网表读取、折叠或图样写出有问题，它的"未检出"不会和一个独立实现的
"未检出"落在同一个量级上。这是第一次有独立证据说那 99.25% 不是自己评的。

未检出集合里最值得注意的四条是 **`scan_enable` / `scan_in` 各两个极性**：`sdff_cut` 把扫描
mux 从组合网表里切掉以后，这两个输入在 cutaway 里**没有扇出**，于是它们的 stuck-at 永远
不可观测。这不是设计缺陷，是故障表里不该存在的四项——下一步要么在 `sdff_cut` 侧去掉它们，
要么在故障枚举里按 `DFT_BSCAN_EXCLUDE_IO` 剪掉。其余未检出项是真实的再汇聚冗余
（`_01220_`、`_02188_`、`_02533_` 一带），正是 Quaigh 默认会当"redundant"移除的那类。

一条时间花费的参考：全量 165726 个故障 × 1949 条图样，**单核约 4 分钟**（同一台机器上两次
先后产物的文件时间戳 01:53:12 → 01:57:04；前 10 秒左右是准备：读网表、转置图样、算一遍好值）。
截断到 20000 个故障用 `time` 实测 2 分 34 秒——注意前 20000 条里包含全部 5342 个主输入故障，
它们的扇出锥最大，所以"前 20000 条"并不比平均更便宜。这个量级进得了 flow，CI 里可以用
`DFT_FAULT_SIM_MAX_FAULTS` 截断。

### 10.3 这一层明确不做什么

| 不做 | 说明 |
|---|---|
| 等价折叠 / 冗余分类 | 所以它的 ratio **不能**和商业 ATPG 的 "testable coverage" 直接比；要可比，得在未折叠表上做折叠归约（下一步） |
| transition / bridging / cell-aware 故障 | 只有 stuck-at；和 Quaigh 同一模型，所以两边可比 |
| 宏内部的故障 | SRAM/ROM 内部仍然是 MBIST 的事（§6） |
| 诊断（哪个图样测到哪个故障的说明） | 引擎内部有每条故障的检出掩码，报告只给计数；需要时再加 |

## 11. 等价折叠 + 冗余证明：把 99.79% 变成可比的 99.99%

§10 的 99.79% 是**未折叠**故障表上的数，不能和商业 ATPG 的 "testable coverage" 比：后者的
分母里已经去掉了**冗余故障**（任何图样都测不到的故障）。这一轮把这一步做完，而且要求每一步
都有证据。

### 11.1 两步，每一步都可以被反驳

| 步骤 | 做法 | 它怎么被检验 |
|---|---|---|
| **等价折叠** | 经典规则：AND 的输出 sa0 ≡ 各输入 sa0；NAND 输出 sa1 ≡ 各输入 sa0；OR 输出 sa1 ≡ 各输入 sa1；NOR 输出 sa0 ≡ 各输入 sa1；NOT 输出 sa0 ≡ 输入 sa1、输出 sa1 ≡ 输入 sa0；BUF 同极性；XOR/XNOR 与常数不折叠。其余各自成类 | 每条规则都是一个"任何输入下都分不开"的断言，因此**用本轮自己的检出掩码检验**：同一类的成员必须掩码完全相同。不同意就**不折叠**，并把这条规则报成 `violations`。实测 106480 个类、**violations 为 0** |
| **冗余证明** | 对每个"未检出的类"，把故障写进网表（`faulty_bench`，按故障类型分别改驱动器 / 改所有消费者 / 改一个引脚），让 `quaigh check-equivalence` 与好网表比对：等价 ⇒ 任何图样都测不到，**证明为冗余**，从分母里去掉 | 等价判定的输出不是自证的，所以：(a) 不等价时工具会打印一条图样，我们**反转**（quaigh 按最后一个输入在前打印）后**用我们自己的仿真复核**它确实测到该故障，才记成 `missed`；(b) 复现不了的记成 `witness_unverified`，**不给分** |

### 11.2 实测（IHP VexRiscv 的 cutaway，1949 条图样）

| 项 | 数值 | 说明 |
|---|---|---|
| 未折叠故障 | 165 726 | §10 |
| 等价类 | **106 480** | 折叠规则全部通过掩码检验（`violations: 0`） |
| 检出类 | 106 235 | 99.770% of classes |
| 未检出类 | 245 | |
| 其中**证明冗余** | **237** | 245 次等价调用，245 × ~0.4 s |
| 其中未证明 | 8 | 工具说"不等价"，但它打印的图样仿真后测不到；不给分 |
| 其中**证明被漏测** | **0** | 没有一条能被证明可测而图样没测到 |
| **testable coverage** | **99.9925%** | = 106 235 / (106 480 − 237) |
| Quaigh 自报 | 99.25% | = 47 640 / 48 000（它自己的、已折叠且已去冗余的集合） |

时间：全量约 4 分钟仿真 + 245 次等价检查约 1.5 分钟。

### 11.3 这组数意味着什么

`quaigh` 声称先去掉冗余故障（`--with-redundant-faults` 用来说明这一点），也就是说它的
48000 里本不该含冗余故障，于是它的 360 个"未检出"应当是**可测但没测到**。但我们把 245 个
未检出类拿去证明，**237 个是可证明的冗余故障**——它们本不该出现在任何分母里，也不该出现在
"未检出"里。

也就是说：两个数的差（99.25% vs 99.99%）不是我们更会出图样（图样就是它的），而是**它的
冗余判定不完整**，把 237 个证明可冗余的故障留在了"未检出"里。这一条有证据（每条都有一次
SAT 等价证明），也有边界（剩下 8 条我们既没证明冗余、也没证明可测）。

### 11.4 这一层仍然不做什么

| 不做 | 说明 |
|---|---|
| **dominance 折叠** | 只做了等价折叠。商用工具还会做 fault dominance（部分故障覆盖后另一条自动覆盖），所以我们的 106 480 个类仍然偏多、ratio 偏保守 |
| 解释 8 条未证明的图样顺序 | 工具打印的图样在 8 条上复现不了（至少 1 条上"反转"是对的），所以图样的输入顺序还要单独查；在那之前它们停在 unproven |
| 把证明结果写回 ATPG | 现在只是"报告"，还没有把 237 条冗余故障交给 `quaigh` 让它少花力气，也没有把 8 条的图样补进图样集 |
| transition / bridging / cell-aware | 仍然只有 stuck-at |

## 12. dominance 折叠、可供给下游的排除表，以及"证明可测却没测到"的 8 条

§11 里那 8 条被记成 "unproven"，这一轮把语义改对了，并补上 dominance 与可消费的产物。

### 12.1 等价判定的两种结果都是**证明**

`check-equivalence` 说"不等价"这件事本身就是证明：**存在**能区分两个网表的输入，也就是存在
能测到该故障的图样。所以那 8 条不是"未知"，而是**证明可测、但当前图样集没覆盖**——`missed`。

工具随判定打印的那条图样并不可靠（8 条里 7 条在我们的网表上测不到任何差异，输入顺序仍未
解释），所以另加一步：**用位并行随机图样自己找一条**（默认 4096 条，约 1 秒）。找到就给出一条
真图样；找不到就记 `witness_unverified`，不假装有。

实测（1949 条 ATPG 图样）：`missed = 8`，其中 **1 条由随机搜索拿到真图样**
（`_00567_.0/A0 stuck-at 1`，4096 条随机图样里 2 条能测到），7 条仍未拿到。这 7 条 4096 条
随机图样也测不到，说明它们是"难测但可测"，不是冗余——与等价判定一致。

### 12.2 dominance 折叠（同样自我检验）

| 规则 | 关系 |
|---|---|
| AND | 输出 sa1 被各输入 sa1 **支配**（测到任一输入 sa1 必然测到输出 sa1） |
| NAND | 输出 sa0 被各输入 sa1 支配 |
| OR | 输出 sa0 被各输入 sa0 支配 |
| NOR | 输出 sa1 被各输入 sa0 支配 |

被支配的类可以从**待测目标表**里去掉（不必单独出图样），但**不能**从覆盖率的分母里悄悄去掉——
它仍然属于"如果没人测到它，覆盖率就没到 100%"。检验方式与折叠相同：支配者类别的检出掩码必须
**包含**被支配类别的掩码；不包含就报 `dominance_violations`，不采用。

实测：**drop 19 894 个类** → 待测目标表 86 586 个类；`dominance_coverage = 99.9907%`；
**dominance violations 为 0**（所有支配规则在真实网表与真实图样下都成立）。

### 12.3 排除表：给下游的一份产物

`<design>.fault-exclusions.json`（新的 DesignFormat `fault_exclusions`）：

| 字段 | 内容 |
|---|---|
| `schema` / `fault_model` / `fault_list` | 1 / `stuck-at` / `equivalence-collapsed` |
| `bench_sha256` | 与这份名单对应的网表摘要（换网表就失效） |
| `faults` | **237 条**证明冗余的故障名（`_01220_`、`_02533_.0/A0` 这样的网表名） |

注意一件事：`quaigh atpg` **没有**"给一份故障名单"的入口（`--help` 只有 `--output`、
`--seed`、`--num-cycles`、`--num-random`、`--with-redundant-faults`），所以这份表暂时不能被
喂回它。要让它真的更快/更一致，只有两条路，都还没做：

1. **先优化 ATPG 网表**（`quaigh optimize` 先跑一遍，让冗余锥消失，故障表随之变小）——需要
   同时保证 `raw_tvs` 的位序与做 golden 的 bench 是同一份；**已做，见 §13**；
2. 或者**在 cut 阶段就删掉冗余逻辑**（`sdff_cut` 侧），但那会改变网表，属于另一个决定。

### 12.4 汇总（本轮之后）

| 指标 | 数值 | 含义 |
|---|---|---|
| 未折叠故障 | 165 726 | 全部列出 |
| 等价类 | 106 480 | 折叠规则 100% 通过掩码检验 |
| 证明冗余 | 237 | SAT 等价证明，进排除表 |
| 证明可测但未覆盖 | **8** | 等价判定"不等价"；1 条有随机搜索找到的真图样 |
| **testable coverage** | **99.9925%** | 106 235 / 106 243 |
| dominance 后待测目标表 | 86 586 | 支配规则 100% 通过掩码检验 |
| **dominance coverage** | **99.9907%** | 去掉被支配类后的覆盖率 |
| Quaigh 自报 | 99.25% | 它的 48 000 集合里留着 237 条证明冗余的故障 |

一句话：**图样是它的，网表是同一份，99.25% → 99.99% 的差全部来自"哪些故障算数"**；真正被
证明漏测的只有 8 个类，其中 1 个我们现在有图样。

## 13. `quaigh optimize`：把冗余从网表里去掉，以及两边还差在哪

§12.3 留了两条路。这一轮把第一条（先优化 ATPG 网表）跑完了，并把结论落成代码与默认值。
下面所有数字都是在 `build/` 里直接实测的，不是推算。

### 13.1 工具本身确实变好了

```
quaigh optimize --output build/probe/opt.bench build/ihp130/vexriscv/dft/6-cutaway.bench
quaigh atpg     --output build/probe/opt-tvs.txt  build/probe/opt.bench
```

| 指标 | 原网表 | `optimize` 之后 |
|---|---|---|
| 门数 | 30 137 | 28 123 |
| `optimize` 用时 | — | 0.6 s |
| ATPG 用例总数 | 48 000 | 43 064 |
| ATPG 自报覆盖率 | 99.25% | **99.90%** |
| 保留图样 | 1949 | **1570** |
| ATPG 用时 | 34 s | 34 s |

方向是对的：常数传播与外环去重把 177 个此前要逐个用 SAT 证明才算冗余的锥直接删掉了，
故障表随之变小，覆盖率随之上升。

### 13.2 先证明它没有改变电路

优化过的网表要能用来判断别人，前提是它和原网表是**同一个电路**。独立仿真器自带这项检查：
good circuit 必须逐列复现 `7-golden.txt`。

结果：**1949 条图样 × 2920 个输出，0 列不符**。这同时是一条跨工具的功能等价证据——它比
"`optimize` 不该改逻辑"这种说法强得多，因为它是在真实激励下逐输出比对的。

但要能跑出这个结论，读取端得先适配三处（见 §13.6），否则文件连解析都过不了。

### 13.3 在优化后的网表上跑独立 fault simulation

同一条命令、同一份 `7-test-vectors.txt`（1949 条，**是在原网表上生成的**，所以这次比的是
"优化后的电路 + 为等价电路生成的图样"）：

| 指标 | 原网表 | `optimize` 之后 |
|---|---|---|
| 未折叠故障 | 165 726 | 151 808 |
| 等价类 | 106 480 | 98 090 |
| 证明冗余 | 237 | **60** |
| 证明可测但未覆盖（`missed`） | 8 | 23 |
| **testable coverage** | **99.9925%** | **99.9765%** |
| dominance 目标表 | 86 586 | 83 244 |
| **dominance coverage** | 99.9907% | 99.9748% |
| 等价证明调用次数 | 245 | **83** |
| 图样带来的 witness 已验证 / 未复现 | 1 / 7 | 4 / 19 |

注意：这一节的 `missed` 仍按 §12 的两态口径统计。§14 查明其中一批"检查器说可测"的判定本身
是误报，于是引入 `unproven` 第三态并重算；重算后的三行数字见 §14.4，口径以 §14 为准。

两件事值得单独说：

1. **证明成本降到三分之一**（245 → 83 次 SAT 调用），这正是 §12.3 想要的效果——冗余锥在
   优化阶段就消失了，不必再逐条证明它冗余。
2. **`missed` 从 8 涨到 23，但这不是退化**。§12.1 里那批"工具说可测、我们的图样测不到"的
   现象在优化后同样出现（23 条里 19 条拿不到真图样），比例与原网表一致，说明它是**图样打印
   顺序**的问题，与网表无关。这一点本来只是怀疑，现在被两个独立网表证实了。

### 13.4 真正可比的一次对照：同一网表、同一图样

上表的图样来自原网表，严格说还是"跨电路"。所以再跑一次：用 **Quaigh 自己在优化网表上
产出的 1570 条图样**（`opt-tvs.txt`），在我们的网表与仿真器上评估。

| 指标 | Quaigh 自报 | 独立仿真（同一网表、同一 1570 条图样） |
|---|---|---|
| 故障宇宙口径 | 43 064 unique | 98 090 等价类 / 151 808 未折叠 |
| 检出 | 43 020 | 151 701 未折叠（99.9295%） |
| 覆盖率 | 99.90% | **99.9725%** testable（98 003 / 98 030） |
| 残差 | 44 | 60 证明冗余 + 27 missed |
| 用时 | 34 s（ATPG） | 200 s |

结论：**在同样的网表和同样的图样上，独立仿真没有比工具自报更低的数**。所以 §11 里那句
"99.25% → 99.99% 全在'哪些故障算数'上"，优化之后仍然成立，只是差额从 0.74 个百分点缩到
0.07 个百分点。

### 13.5 为什么优化之后宇宙还是对不齐

| 网表 | Quaigh unique | 我们的等价类 | 比值 |
|---|---|---|---|
| 原网表 | 48 000 | 106 480 | 0.45 |
| optimize 后 | 43 064 | 98 090 | 0.44 |

比值几乎不动，说明这不是优化留下的东西，而是**枚举约定**的差：我们对每个门的每个 pin 都
列故障（输入侧与输出侧分别在册，再靠等价/dominance 收敛），Quaigh 用的是更粗的 checkpoint
口径。这决定了下一步的方向——继续 optimize 不会改变比值；要对齐只能**按 Quaigh 的口径重算
我们的宇宙**，或者干脆承认两套数只在自己口径内可比。

在那之前，把两个百分比放进同一张表里比较是不诚实的；所以本文件里凡出现 Quaigh 自报数，
都单列一行并注明口径。

### 13.6 决策：能力留下，默认关闭

读取端的三处适配保留（它们让任意一份 `optimize` 输出都能被检验，§13.2 就是这么得到的），
但**默认不启用优化**：

```yaml
DFT_ATPG_OPTIMIZE_BENCH: false   # 默认
```

打开后 `Difetto.WriteBench` 会在 `nl2bench` 之后再跑 `quaigh optimize`，并且：

1. **检查端口数**（输入、输出各自），变了就 `StepException`。下游 `raw_tvs` 是按端口顺序写的
   位串，端口数一变，网表与图样就不再描述同一个电路，而这会**静默**地重排每一条图样；
2. 写出 `<design>.bench-port-map.json`：`inputs` / `outputs` 是原网表的名字，
   `optimized_inputs` / `optimized_outputs` 是优化后的名字，二者按索引对应（顺序已验证保持不变，
   见 §13.2 的 0 列不符）。

默认关闭的三条理由：

| 理由 | 说明 |
|---|---|
| 故障名失去设计含义 | 端口与内部网被改成 `i0…`、`x5885`，报告里再看不到 `_01220_.d`、`state_*` 这类名字 |
| 网表不再是"要流片的那一份" | 独立仿真的价值一部分来自它检查的对象与流片网表一致 |
| 同样的结论可以用更贵的方式得到 | 245 次 SAT 调用换来的是"零假设"，而优化带来的是"少 177 个锥"，两者结论一致 |

所以两种 flow 都保留：默认 flow 在带名字的网表上做独立验证，`DFT_ATPG_OPTIMIZE_BENCH` 打开时
在优化网表上做，并留下 port map 供人工对照。

### 13.7 `quaigh optimize` 输出与 BENCH 标准的三处偏差

给以后读这份文件的人（也记在这里，因为它们是"能解析但会算错"的那一类）：

| 现象 | 后果 | 现在的处理 |
|---|---|---|
| 端口被重命名成 `iN` / `xN` | 报告里的故障名不再指向设计 | `bench-port-map.json`，按索引对应 |
| **不是拓扑排序**（`x1 = AND(i83_n, …)` 出现在 `i83_n = NOT(i83)` 之前） | 按索引走锥会静默算错 | `Bench.parse(..., strict=False)` 用 `_sort_gates` 排序；非 DAG 抛错 |
| 引入 882 个 `MUX` 门 | BENCH 里没有这个门，`_apply` 会抛 `unknown gate function` | 支持 `MUX`/`MUX2`，**参数顺序是 `(select, then, else)`**——不是学界常见的 `(then, else, select)`；这一条由 §13.2 的 0 列不符证实，并写成一条对四种赋值逐一比对的回归 |
| `OUTPUT(gnd)`、`OUTPUT(vdd)` 没有对应的 `gnd = VSS()` | 解析直接失败（`output gnd is not driven by anything`） | `CONSTANT_ALIASES` 补常量门，并把补了哪些记在 `Bench.filled_constants` 里；非别名仍拒绝 |

`strict=True`（默认，`nl2bench` 的输出就是有序的）行为没有放宽：未排序仍然拒绝、未驱动的
输出仍然拒绝，这两条都有回归守着。

## 14. 等价检查器会误报"不等价"：三态分类

> **本节的结论已在 §15.1 作废。** 这里说检查器"误报不等价"是错的：加上第二个后端（Yosys SAT
> miter）之后，那两条判定都被证明正确，错的是它打印的图样。本节保留是为了记录三态分类怎么来的，
> 以及"随机图样找不到差异"为什么不足以证明等价。**引用请用 §15。**

§12.1 把"检查器说可测、我们的图样测不到"记成 `missed` + `witness_unverified`。这一轮把
这个问题查到了底，结论是**那条判定本身有时是错的**，因此它不能单独作为"该故障可测"的证据。

### 14.1 三个故障、两种结果、一个共同原因

在优化后的网表上挑三个 `missed` 类，各用两把独立的尺子量：20 000 条随机图样（逐输出比较
好网表与故障网表），以及 `quaigh simulate`（检查器自带的仿真器）在 1570 条图样上的输出文件。

| 故障 | 20 000 随机图样下有差异的输出 | `quaigh simulate` 输出文件 | 真实结论 |
|---|---|---|---|
| `x13762_n stuck-at 1` | **0** / 2920 | **完全相同** | 冗余；检查器的"不等价"是误报 |
| `x13775_n stuck-at 1` | **0** / 2920 | **完全相同** | 冗余；误报 |
| `x855/A1 stuck-at 1` | **93** / 2920 | 完全相同（这 1570 条没覆盖到它） | 确实可测，只是图样集没覆盖 |

第三行很重要：它证明这些故障里**确实有真的漏测**，所以不能一律改判。第一、二行则证明
检查器的"不等价"不是证据——**连它自己的仿真器都不同意**。

再排除"是不是我们注入故障的写法有问题"：同一个故障用三种写法（`net = BUF(VDD())`、
`net = AND(VDD(), VDD())`、保留驱动但让所有消费者读常量）交给检查器，**三种都给"不等价"**。
所以这是检查器/其 SAT 编码侧的问题，不是我们改写网表引入的假象。

顺带解释了 §12.1 那句"打印的图样对不上"：打印的图样既不是网表输入顺序、也不是其逆序的
有效测试，因为它对应的"差异"根本不存在（前两行）或者图样集没覆盖（第三行）。

### 14.2 于是把分类改成三态

| 分类 | 判据 | 是否进覆盖率分母 | 是否进排除表 |
|---|---|---|---|
| `redundant` | 检查器判定等价（这是"证明无差异"，方向安全） | 否 | 是 |
| `missed` | 检查器判定不等价，**并且**我们仿真出一条真能测到它的图样 | **是** | 否 |
| `unproven` | 检查器判定不等价，但图样集、4096 条随机、16 384 条随机（换种子）以及它自己打印的图样，都测不到 | 否（单独报告） | 否 |

`unproven` 不并入 `redundant`：那会把一个 claim 洗成 proof。它也不留在分母里：那会让设计
替检查器的误报背锅。它单独一行、逐条列出，并且在报告里写明"未获证词"。

同时把随机搜索加了**一次升级**（`random_tries × 4`、换种子）。这不是锦上添花：`x855/A1` 就是
在更多图样下才被抓到的，"可测但少见"和"不可测"在没有足够图样时长得一模一样。

### 14.3 新数字（原网表，1949 条图样）

| 指标 | §12（两态） | 现在（三态） |
|---|---|---|
| 等价类 / 已检出 | 106 480 / 106 235 | 106 480 / 106 235 |
| `redundant` | 237 | 237 |
| `missed` | 8（1 条有真图样） | **2**（2 条都有真图样） |
| `unproven` | —（混在 `missed` 里） | **6** |
| **testable coverage** | 99.9925% | **99.9981%**（106 235 / 106 237） |
| **dominance coverage** | 99.9907% | **99.9977%** |
| 等价证明调用 | 245 | 245 |

### 14.4 优化网表上的同一套算法（§13 的数字按三态重算）

| 网表 / 图样 | 类 | 检出 | `redundant` | `missed` | `unproven` | testable coverage | dominance coverage |
|---|---|---|---|---|---|---|---|
| 原网表，1949 条 | 106 480 | 106 235 | 237 | 2 | 6 | 99.9981% | 99.9977% |
| `optimize` 后，1949 条 | 98 090 | 98 007 | 60 | 5 | 18 | 99.9949% | 99.9964% |
| `optimize` 后，自身 1570 条 | 98 090 | 98 003 | 60 | 3 | 24 | **99.9969%** | 99.9976% |

三行都在 99.99% 以上，且**每一行的残差都被分开计数**：`redundant` 是真没有差异，
`missed` 是有图样却没进图样集，`unproven` 是检查器说可测而无人能复现。

### 14.5 对自己的要求

剩下那 6 条（原网表）/ 18–24 条（优化网表）`unproven`，现在的状态是"没有证据"，不是"已证明
冗余"。要结案只有两条路，都还没做：

1. 用一个**独立**的等价引擎仲裁（Yosys `sat`、或把这些故障写成 CNF 自己求解），看它说等价
   还是不等价；
2. 或者接受它们是"未覆盖但缺乏证据"，在签核报告里以 `unproven` 的名义列出。

无论哪条，都不允许把 `unproven` 计入覆盖率分母——这一轮的核心结论就是：**一个会误报的
检查器，和没有检查器，对覆盖率的分母来说是一样的。**

## 15. 覆盖率改为上下界；**§14 的结论作废**

这一节先更正上一节，再讲这一轮的三处改动。更正的部分很重要，因为它说明§14 的方法论不够。

### 15.1 更正：§14 说"检查器误报"，这个说法是错的

§14 用两把尺子（20 000 条随机图样、`quaigh simulate` 的输出文件）判断 `x13762_n sa1` 与
`x13775_n sa1` "其实是冗余、检查器误报"。这一轮加了第二个后端（Yosys SAT miter）之后：

| 故障 | 20 000 随机图样 | `quaigh simulate` | **Yosys SAT miter** | 结论 |
|---|---|---|---|---|
| `x13762_n stuck-at 1` | 0 / 2920 输出不同 | 完全相同 | **SAT，witness 2671 位里 24 个 1** | **可测** |
| `x13775_n stuck-at 1` | 0 / 2920 | 完全相同 | **SAT，witness 16 个 1** | **可测** |

两条 witness 都被本模块重新仿真确认能测到（并且逐输出比对也确认有 1 个输出不同）。也就是说：
**`quaigh check-equivalence` 的两条"不等价"判定都是对的，错的是它打印出来的图样。**

§14 的教训因此要改写，而且新版本更严格：

- 20 000 条随机图样 + 一个仿真器说"没有差异"，**不足以证明等价**——这些故障需要把约 16–24 个
  特定输入置 1，随机图样几乎碰不到。只有 SAT 的 UNSAT 才是等价证明。
- "判词对、图样错"意味着：判词可以用来决定 `missed`（啃下分母），但**必须配上一条我们仿真
  验证过的图样**；拿不到图样时只能是 `unproven`，不能改判 `redundant`，也不能算作已覆盖。

顺手把 §12.1 那句"打印的图样对不上"也说清了：不是输入顺序的问题，是那条判词对应的输入极难
随机命中，而工具打印的图样本身无效。

### 15.2 P0-3 采纳：覆盖率给上下界，signoff 用下界

```
coverage_lower = 已检出 / (全部等价类 - 已证明冗余)              # 正式 signoff
coverage_upper = 已检出 / (全部等价类 - 已证明冗余 - 未确定)      # 只用于分析
```

上一轮把 `unproven` 从唯一分母里去掉，等于**让检查器的猜测替设计抬高了覆盖率**——这正是我批评
检查器的那种错误，方向相反而已。现在 `testable_coverage` 保留为 `coverage_lower` 的别名（兼容
旧报告），但报告里同时给出 `coverage_lower` / `coverage_upper`，签核只认前者。

按上一轮数据重算（`unproven` 分别 6 / 18 / 24 个）：

| 网表 / 图样 | 保守 coverage_lower | 乐观 coverage_upper |
|---|---|---|
| 原网表，1949 条 | 99.9925% | 99.9981% |
| 优化网表，1949 条 | 99.9765% | 99.9949% |
| 优化网表，1570 条 | 99.9725% | 99.9969% |

### 15.3 P0-4 采纳：dominance 分母按 class id 算

原实现 `min(redundant, len(kept))` 把全局计数当作 `kept` 的子集来减。若被 dominance 删掉的类里
正好有 redundant 类，就会**重复扣减**，分母偏小、覆盖率偏高。现在每个类都有状态
（`statuses`，与 `classes` 同序），分母用集合交：

```python
kept            = all_classes - dominance_dropped
kept_redundant  = kept & redundant_classes      # 按 id，而不是按数量
kept_unproven   = kept & unproven_classes
kept_lower      = kept - redundant_classes
kept_upper      = kept_lower - unproven_classes
```

回归 `test_dominance_does_not_subtract_a_redundant_class_twice` 构造了"同一个类既冗余又被
dominance 删掉"的情况：旧实现会给出一个偏高的分母覆盖结论，新实现给出 100%。

### 15.4 `FaultClass`：类不再只是四个计数器

```python
FaultClass(id, representative, members, detection_mask, status,
           witness, source, dominated_by, note)
```

`status` 取 `detected | redundant | missed | unproven`。`--classes-out` 会写出所有非
`detected` 的类（代表故障、成员、状态、witness、是否被 dominance 删掉），这就是后面 per-fault
报告、排除表和诊断需要的数据结构——不必等整个 DFT IR。

### 15.5 P0-5 采纳：第二个后端（Yosys SAT miter），并且把证明闭环

新增 `scripts/common/miter.py`，只在故障的 cone 上建 miter：

```
diff(x) = 1  ⇔  故障网表与好网表在被故障影响到的某个输出上不同
```

- **SAT** → 把 Yosys 打印的模型还原成图样，交给本模块重新仿真确认；
- **UNSAT** → 等价证明，故障冗余（这是唯一能证明冗余的东西）；
- **报错/超时/没删干净** → `None`，保持未定。
- 结构性冗余（cone 不触达任何输出）不需要 SAT：直接判冗余并说明原因。

两个后端的裁决规则（`_reconcile`）：

| 情况 | 处理 |
|---|---|
| 第二后端给出 witness，且我们仿真确认能测到 | `missed`（进分母，是设计的漏测） |
| 第二后端证明等价 | `redundant`（进排除表；若第一后端说法不同，note 里记下分歧） |
| 第二后端给出 witness 但测不到 | 仍 `unproven`，note 写"两个后端都说可测、都拿不出可用图样" |
| 第二后端失败/超时 | `unproven`，note 写清原因 |

### 15.6 实测：原网表 1949 条图样，245 个未检出类逐个过两个后端

```
--prove --quaigh ... --second yosys --yosys /usr/bin/yosys
```

| 指标 | 数值 |
|---|---|
| 等价类 / 已检出 | 106 480 / 106 235 |
| `redundant`（quaigh 判等价，**yosys 逐个 UNSAT 复核，无分歧**） | 237 |
| `missed`（quaigh 判不等价，**yosys 出 witness，我们仿真确认**） | **8** |
| `unproven` | **0** |
| `coverage_lower` = `coverage_upper` | **99.9925%** |
| `dominance_coverage_lower/upper` | **99.9907%** |
| 第二后端调用 | 245 次，单次 1–7 s（cone 20–30 门） |

同一套命令在**优化网表 + 它自己的 1570 条图样**上（`--allow-unsorted`）：

| 指标 | 数值 |
|---|---|
| 等价类 / 已检出 | 98 090 / 98 003 |
| `redundant`（两后端一致） | 60 |
| `missed`（全部有真图样） | **27** |
| `unproven` | **0** |
| `coverage_lower` = `coverage_upper` | **99.9725%** |
| `dominance_coverage` | 99.9675% |
| 第二后端调用 | 87 次 |

注意这里的 27 条**不是**上一轮那个 27 条：上一轮是 `missed 3 + unproven 24`，其中 24 条拿不到
图样；现在 24 条全部由 Yosys 拿到真图样，所以 `missed` 变成 27、`unproven` 归零，而覆盖率数字
恰好等于上一轮算出的 `coverage_lower`——上下界合并到同一个值，就是"没有未确定项"的样子。

三点结论：

1. **237 条冗余现在有两个独立后端背书**，不再是一家之言；
2. **8 条漏测全部拿到了真图样**（含上一轮判成 `unproven` 的 6 条），所以 §12 的 99.9925% 是
   真实可达的覆盖率，而不是"扣掉不确定项"的结果；
3. `unproven` 归零说明它只是"还没有第二后端"的暂态。**默认就该开 `--second yosys`**，签核报告
   里出现 `unproven > 0` 应当被视为未完成，而不是可接受的误差。

### 15.7 miter 实现踩到的坑（都写成了回归）

| 坑 | 症状 | 现在 |
|---|---|---|
| 两侧各生成一套输入名（`good_i*`/`bad_i*`） | bad 侧成了隐式 wire，恒判 SAT，witness 全 0 且测不到 | 两侧共用 `i<k>` 端口；SAT 结果必须被仿真复核才接受 |
| `yosys -q` | model 表被日志层吞掉，解析不到 | 用 `-Q -T`，解析表格最后一列（Bin） |
| cone 之外的输出放进 miter | SAT 问题无谓变大 | 只比较 cone 能触达的输出 |
| 故障把一个 PI 直接当 PO 观察（§P0-5 提到） | 注入网表只改消费者，观察点不变，故障看起来"更不可测" | `faulty_bench` 改名为 `a__fault_obs` 并驱动常量；输出按**位置**比较 |
| 后端抛异常 | 整个 run 崩掉，覆盖率丢失 | `_ask()` 把异常降级为"未知 + note" |

`test_the_injected_netlist_detects_exactly_what_the_simulator_says` 把"注入语义 = 仿真语义"
变成对每个故障、每个图样都检查的不变式，PI-当-PO 那个 bug 就是它守住的。

### 15.8 §6.1 已接，§6.2 与三层 contract 的落点

- **§6.1 已修**：`fault_coverage.py` 的 CLI 默认仍是 strict，`--allow-unsorted` 才放宽；优化网表
  的运行就是走 CLI 的 `--allow-unsorted` 完成的，不再依赖"实验脚本里恰好用了 strict=False"。
- **§6.2 待做**：`WriteBench` 现在仍把优化结果覆盖回同一个 `bench` artifact。正确的做法是拆成
  `bench`（原网表，用于 golden 校验、fault grading、冗余证明）与 `bench_optimized`（仅用于 ATPG
  搜索），并让 `raw_tvs` 的 bit 序绑定到**原网表**端口顺序。这一步会改 `steps.py` 的
  DesignFormat 依赖图和 `contract.py`，属于下一轮。
- **三层 contract**（ATPG / Scan / Execution）与"`assemble.py` 先写文件后检查"的原子提交问题，
  以及 §8 的 DFT Signoff Flow，都排在 §6.2 之后：它们都依赖同一套 artifact 绑定。

## 16. Multi-chain → DFT STA → LiteX Test Access：先建 Scan Architecture

数字 DFR 剩下三件事，三件事解决不同的问题，不该混在一起做：

| 模块 | 核心职责 | 落点 | 本轮状态 |
|---|---|---|---|
| Multi-chain | 如何组织、连接和驱动扫描寄存器 | Difetto + OpenROAD | **IR 已完成**，消费端未迁移 |
| DFT STA | 如何证明 shift/capture 时序合法 | Difetto + OpenSTA | 未做，设计已定（§16.4） |
| LiteX Test Access | 如何提供统一的 SoC 测试入口 | LiteX + litex-tapeout | 未做，接口已定（§16.5） |

当前 `chain.tcl` 仍写死 `-max_chains 1`，但**问题不在链数**。在链数之前，上下游缺少一个共同的
数据结构：ATPG 只认识"逻辑状态"，OpenROAD 只认识"实例与位置"，测试执行器需要"位序与 padding"。
没有这层，改 `-max_chains 4` 只会让三处各自猜。

### 16.1 已完成：`scan_arch.py`（schema_version 2）

```yaml
schema_version: 2
architecture: parallel | bank
scan_enable: scan_enable
test_mode: test_mode
clock_mixing: no_mix | clock_mix
chains:
  - id: 0
    clock_domain: sys
    shift_clock: sys_clk
    capture_clock: sys_clk
    edge: rising
    scan_in: scan_in_0
    scan_out: scan_out_0
    length: 2602
    cells: [{logical_id, instance, position, bits}, ...]
protocol: {shift_parallel: true, capture_cycles: 1, max_shift_cycles: 0}
```

三个标识分开存，这是整件事的关键：

| 标识 | 谁决定 | 变了要不要重跑 ATPG |
|---|---|---|
| `logical_id` | 逻辑/ATPG | 会 |
| `instance` | 综合 + 扫描替换 | 会（或重新映射） |
| `position` | stitching / `scan_opt` | **不会**，只需重新 assemble |

`scan_opt` 重排链、或 OpenROAD 换链数，都只动 `position`；`raw_tvs` 的位串不变，变的只是
`assemble` 的落点。这正是"多链不需要重跑 ATPG"的准确含义（前提：full-scan、同一 capture 协议）。

同时把过去藏在 Tcl `lreverse` 里的东西写进数据：

- `shift_plan()`：`scan_in → 0 → 1 → … → n-1 → scan_out`，所以**先进入的第一位落在最高位**，
  两位序都是 position 的逆序；`input_order` / `output_order` 显式给出。
- `padding`：并行 shift 时短链补 `最长链 - 本条长度` 位，在**前面**补，让所有链同时开始、同时结束。
- `bank`：`ScanExecutor.select()` 只允许 bank 型选子集；未选中链不允许 shift、不允许 capture。

**实测（真实产物，不是构造的例子）**：`build/ihp130/vexriscv/dft/4-chains.yaml`
→ 1 条链、2602 cells、长度 2602，与 `4-chains.json` 的 `chain_lengths: [2602]`、
`scan_cells: 2602` 一致；`shift_plan` 的 `shift_cycles = 2602`；JSON 往返完全一致。
v1 YAML 既能用 flow 里的 marshmallow 对象读，也能用 `yaml.safe_load` 的 dict 读（宿主机没有
marshmallow 时也能生成 manifest）。

`budget()` 是为两阶段 contract 准备的硬件侧:  `{chains, scan_in_pins, scan_out_pins,
clock_domains, shift_clocks, longest_chain, cells, bank_selected}` —— LiteX 生成 RTL 时只需要
这份预算，不需要最终 manifest；若 stitching 需要超出预算的链数，应报错而不是凭空造测试端口。

13 条回归在 `tests/test_scan_architecture.py`，覆盖：三个标识不混用、位序显式且为逆序、
不等长链的 padding 与 load/unload 往返、差一位图样被拒绝、未选中 bank 不动、并行架构不能选子集、
position 有空隙被拒绝、pin/id 重复被拒绝、protocol 短于最长链被拒绝、JSON 往返、v1→v2、budget。

### 16.2 尚未做：把消费端迁到 IR

`assemble.py`、`chain.py`、`contract.py`、`scan_chain.py`、测试执行器仍然按单链写
（`chain.py::get_length_of_uniform_chain` 里三处 assert、`assemble.py::_locations` 假设
`partitions[0].scan_lists[0]`）。迁移顺序建议：

1. `chain.tcl` / `chain.py` 产出 schema v2 manifest（v1 YAML 保留一版做兼容）；
2. `assemble.py` 从 manifest 读 `{position: cell}`，逐链生成流，写 per-chain `valid` mask；
3. `scan_chain.py` / `run_tvs.py` 用 `ScanExecutor` 的语义实现多链执行（并行 shift、逐链 unload）；
4. `contract.py` 绑定 manifest digest（见 §15.8 的三层 contract）。

顺序不能颠倒：先有 manifest，执行器才有东西可依；否则又会退化成两处各自解释一份 YAML。

### 16.3 关于 OpenROAD 的 `-max_chains`（复用，但要自己验）

上游已提供 `-max_chains` / `-max_length` / `-clock_mixing no_mix|clock_mix` /
`-scan_in_name_pattern` / `-scan_out_name_pattern` / `scan_opt`（含 `-rebalance_chains`）。两个
容易误读的语义：`no_mix` 下 `max_chains` 是**每个 clock-edge group** 的上限，不是全芯片上限；
`max_chains` 优先于 `max_length`。因此实际结果必须由 manifest 自己校验（本 IR 的 `validate()`
就是干这个的），不能相信 Tcl 参数表达了意图。

Difetto 自带的 OpenROAD scan optimization patch 与上游新版能力是否重复，需要针对当前 nix pin
实测后再决定是否保留——这一项本轮没有动，属于 Multi-chain 的第二步。

### 16.4 DFT STA：四种 mode，hold 不能靠降频修

目前 `flows.py` 把 `Difetto.Chain` 放在 `OpenROAD.CTS` 之前，这个次序是对的（stitching 必须早于
最终时钟树），但 CTS/repair 只看到 functional SDC，test clock tree 与 shift path 没有参与优化。
第一版不需要改 OpenROAD 的优化算法，只要**多模式分别分析**：

| mode | test_mode | scan_enable | 时钟 |
|---|---|---|---|
| functional | 0 | 0 | 功能时钟 |
| scan_shift | 1 | 1 | sys_clk（ATE 直接驱动，慢速） |
| capture_stuck_at | 1 | 0 | 慢速测试时钟 |
| capture_at_speed | 1 | 0 | 功能时钟 / OCC |

关键点（写进约束生成器，不靠人记）：

- **hold 与频率无关**，降 scan clock 修不了 `t_cq,min + t_data,min ≥ t_skew + t_hold`；短链、近距离
  scan FF 在成熟制程上常常先撞 hold。
- shift SDC 必须显式给 `scan_in_*`/`scan_out_*` 的 input/output delay，并在 TAP 于下降沿采样时
  加对应边沿约束。
- 禁止用 blanket `set_false_path` 掩盖跨域 scan path；只有在 test protocol 证明两条路径不会时序
  交互时才可设 exception。
- 分链策略分三阶段：A 按时钟域与边沿独立分链（默认，`no_mix`）→ B 不同域共用受控 test clock
  → C 混链 + lock-up latch（极性与位置由 launch/capture 边沿与时序决定，不能解决完全异步）。

建议新增 Step（第一版各自独立 STA session，避免 case analysis 相互污染）：
`Difetto.GenerateTestSDC`、`STAPreCTS`、`STAScanShift`、`STAScanCapture`、`CheckTestClock`、
`CheckTestReset`、`CheckScanTiming`、`Signoff`。

验收不能只看 WNS/TNS，报告至少要有：`unconstrained_scan_endpoints`（是否有扫描端点没进 timing
graph）、`missing_scan_clocks`、`clock_gating_violations`、`recovery_removal_violations`，以及
每个 mode × corner 的 setup/hold 违规计数。

### 16.5 LiteX Test Access：导出 endpoint，不导出 TAP

`DftContract`（DFT-002～009）、`ip/mbist.py`（MarchCController / MbistCSR / CPU-independent
start）与 SRAM wrapper 已经存在，不需要在 Difetto 里再写一套 MBIST。分工应是：

- **Difetto 导出**一个可被任意 TAP / ATE / 控制器接的 endpoint（参数化 `NCHAINS`，端口
  `test_mode / scan_enable / scan_capture / scan_in[N] / scan_out[N] / test_reset`），外加 manifest；
  Difetto 不依赖 LiteX。
- **LiteX 提供**测试入口（建议 API `soc.add_asic_dft(access="jtag", scan_chains=4,
  clock_domains=["sys"], with_jtagbone=..., with_mbist=..., with_boundary_scan=...)`），复用现有
  `JTAGTAPFSM` / `JTAGPHY` / JTAGBone，新增的是 ASIC soft TAP backend 与多 DR endpoint router。
- **两阶段 contract**：综合前用 `budget()`（§16.1）预留硬件；PNR 后用实际 manifest 驱动 host 侧
  测试程序。链数不超过预算就不必重新生成 SoC；超过就报错。

TestController 进入测试模式时必须处理（每项都是"不处理就会烧片"的级别）：CPU hold 或 reset、
DMA/Wishbone master 隔离、SRAM 功能口与 MBIST 口互斥、GPIO 输出安全态、功能 PLL bypass、clock
gating override、异步 reset 可控。退出制造测试模式后建议做**整芯片 reset**，而不是试图恢复测试
前状态。

JTAG 侧功能要分开：JTAGBone 做 CSR/内存/LiteScope，RISC-V DTM/DMI 做 CPU debug，Scan DR 做
结构测试，MBIST DR 做 SRAM 测试，Instrument DR 做 PLL/ADC 访问。DFT scan 能读写几乎所有寄存器
状态，量产之后需要 lifecycle control / debug unlock / scan access disable。

### 16.6 顺序

1. **本轮**：IR + 执行器模型（已完成，13 条回归 + 真实产物比对）；
2. 下一步：消费端迁移（§16.2 的 4 步），并把 `-max_chains` 真正打开到 4，验证 manifest 与实际
   链数一致；
3. 再下一步：DFT STA 的多模式 Step（§16.4），先只做 scan_shift 的 setup/hold 与
   `unconstrained_scan_endpoints` 两项；
4. 最后：LiteX endpoint + 两阶段 contract + TestController（§16.5）。

一个提醒：多链本身不会让外部 JTAG 测试变快（TDI/TDO 仍是一条），它的价值在布线、时钟域隔离、
shift power 控制、故障定位，以及将来做 compression 的前提。若目标是降低测试数据量，那要等到
§1.2 的 D（compressed scan），不属于这一批。

## 17. 消费端迁移、`-max_chains`、LiteX endpoint

§16.6 的第 1、2、4 项已完成，第 3 项（DFT STA）仍未动。这一节只记录实际落地的东西，以及哪些
环节真的被测试覆盖、哪些只是语法上通了。

| 项 | 状态 | 落点 |
|---|---|---|
| 1. 消费端迁移 | **已完成**（到 assembler 与 contract） | `scan_arch.py`、`assemble.py`、`steps.py` |
| 2. `-max_chains` | **已完成**（配置 + 警告 + metric） | `steps.py`、`chain.tcl` |
| 3. DFT STA | 未做（设计见 §16.4） | — |
| 4. LiteX endpoint | **已完成**（端口 + 预算校验） | `litex_tapeout/ip/asic_dft.py` |

### 17.1 消费端：manifest 成为 artifact，assembler 按链装图样

新的 DesignFormat `scan_architecture`（`<design>.scan-architecture.json`），由 `Difetto.Chain`
在写完 YAML 之后**立刻**转换生成：

- 转换放在同一个 step 里，是因为 YAML 与 manifest 必须来自同一次 stitching；分成两个 step 生成
  两份文件，就可能一份是旧的。
- 同时把 `len(chains)` 和总 cells 写成 metric：`design__dft__scan_chains`、
  `design__dft__scan_cells`。

`Difetto.AssemblePatterns` 现在把 manifest 一起传给 assembler（`--scan-architecture`，由输入列表
自动拼出命令行）。assembler 的行为：

1. 先用 YAML 建一份 v1 架构（这是本次 run 自己写下的下限），再读 manifest；两者 cell 数不一致
   直接报错——**stale manifest 比没有 manifest 更危险**，它会把图样放到不存在的链上；
2. 用 `PatternLayout` 把每个 netlist 名字解析成 `(chain, position)`，逐链放位；
3. 文件里按 `packed_order` 把各链首尾相接，contract 里记录
   `{type, chains:[{id,length,padding,scan_in,scan_out}], packed_order, shift_cycles}`。

单链时 packing 与旧格式逐位一致（只有一条链、链内仍是 position 序），所以已有产物格式不变；变的是
contract 多了一段布局信息。

### 17.2 `DFT_SCAN_CHAINS` / `DFT_SCAN_MAX_LENGTH`

`chain.tcl` 不再写死 `-max_chains 1`：

```tcl
set dft_args [list -max_chains $::env(DFT_SCAN_CHAINS) ...]
if { [info exists ::env(DFT_SCAN_MAX_LENGTH)] && $::env(DFT_SCAN_MAX_LENGTH) ne "" } {
    lappend dft_args -max_length $::env(DFT_SCAN_MAX_LENGTH)
}
set_dft_config {*}$dft_args
```

两个语义写进了 Variable 文档，也写进了代码检查：

- `no_mix` 下 `-max_chains` 是**每个 clock-edge group** 的上限。所以 `Difetto.Chain` 在
  `stitched > DFT_SCAN_CHAINS` 时 `warn`，而不是假装成功——那说明这个设计的 clock-edge group
  比请求的链数还多。
- `-max_chains` 优先于 `-max_length`。
- `DFT_SCAN_IN_PATTERN` / `DFT_SCAN_OUT_PATTERN` 里的 `{}` 现在真的会被链号替换（原文档写
  "只有一条链，没必要"）。多链时必须写成 `scan_in_{}`。

### 17.3 LiteX 侧：endpoint 与预算校验（不是 TAP，也不是 MBIST）

`litex_tapeout/ip/asic_dft.py`：

| 对象 | 作用 |
|---|---|
| `ASICDftEndpoint(chains=N)` | `test_mode / scan_enable / scan_capture / test_reset / scan_in[N] / scan_out[N]`；`cpu_hold = test_mode_sync`，`scan_reset = test_reset_sync`，两者独立。链的 shift clock 是 ATE 驱动的 `sys_clk`，endpoint 不预留独立 scan clock |
| `add_asic_dft(soc, ...)` | 挂到 `soc.submodules`，并记下 `endpoint.reserved` 预算 |
| `budget_from(...)` / `check_budget(...)` | 两阶段 contract 的 SoC 侧 |

三个刻意的选择：

1. **没有 CSR**。制造测试必须在固件从未启动的芯片上也能做，所以控制只来自引脚。
2. **scan 端口带 `keep` 属性**。RTL 里没有任何东西驱动 `scan_in`（链到插入时才存在），不标 keep
   会被综合掉，结果是一条没人能驱动的链。
3. **scan_in/scan_out 在 RTL 里悬空**，不接任何功能逻辑：接上去会让扫描路径看起来像功能逻辑。

`check_budget` 拒绝三种情况（各有回归）：引脚数超过预留、出现未预留的 clock domain、预留的是
并行扫描却拿到 bank-selected 架构。预留多于实际是允许的——这正是"预算"的意思。

### 17.4 尚未做，以及本节的验证边界

- **执行器**：本轮仍是单链（`[0]` 硬编码、单个 SI/SO）。**下一轮已迁移**，见 §18。
- **实际链数**：`-max_chains 4` 的真实效果需要重跑 PNR 才能证明；本轮只保证配置能传下去、结果
  会被记录、超出请求会被警告。
- **验证边界**：`scan_arch.py`（含 `PatternLayout`）20 条回归；`asic_dft.py` 10 条回归（含 migen
  仿真验证 `cpu_hold`、verilog 端口名与 keep 属性）；`steps.py` 的改动由既有 step/flow 回归覆盖。
  `assemble.py` 的新路径**没有**端到端回归（依赖 pyosys 环境）：打包与解析逻辑搬进 `PatternLayout`
  就是为了让它能在宿主机被测到，但这不等于 assembler 本身被跑过。签核证据里必须如实标注这一点。

## 18. 执行器迁移、契约 schema 2，以及位序这次被真正定下来

### 18.1 契约升到 schema 2：几何按链记录

`scripts/common/contract.py`：

| 字段 | 含义 |
|---|---|
| `chains[]` | 每链 `id / length / padding / scan_in / scan_out / edge`，按 `packed_order` 排列 |
| `pattern_width` | 一个图样的总位数（所有链长度之和） |
| `shift_cycles` | 一次 load（或 unload）的周期数 = 最长链长度 |
| `architecture` | `parallel` / `bank` |

三处刻意的不省事：

1. **padding 记录而不重算**。它是 length → shift 计划的转换；读者若自己算，两条不等长的链会用同一个
   周期数，于是比较到从没在第 n 拍相遇过的位。`build()` 与 `check_shape()` 都对
   `length + padding == shift_cycles` 做强制校验，来自另一次运行的 padding 被拒绝。
2. **几何写两处，互相校验**。顶层 `chains` 给只要宽度的读者，`scan_architecture` 块给要重建计划的
   执行器；`packed_order` 与逐链 `length/padding` 都比对，不一致直接拒绝——两份会漂移的副本比一份更糟。
3. **schema 1 不兼容**。旧契约只有一个 `chain_length`，按链列表去读它会静默丢掉除了第一条以外的所有链，
   所以旧 schema 的判词是 `regenerate the patterns rather than guess`。

### 18.2 顺手修掉一个真 bug：`_locations(chain)`

`assemble.py` 里 `locations = _locations(chain)` 的 `chain` 在那个作用域并不存在（应为
`architecture`）。也就是说上一轮的 assembler 多链路径**从未被执行过**：NameError 会发生在第一个图样
写盘之前。这正是"没有端到端回归"必须写进签核边界的理由——它也顺手说明了：没有实际跑过的路径，
即使逻辑读起来对，也可能在第二行就崩。

同时把写盘改成 `*.partial` + `os.replace`：三份 artifact 全部通过宽度/数量检查后才获得最终文件名，
中途失败不留半截 `.tvs` 让下游当成真的。

### 18.3 位序：两个独立来源，结论一致

- `scripts/openroad/chain.tcl` 用 `lreverse $insts` 写 YAML，而 OpenROAD 的 `getScanInsts()` 是
  SI→SO 顺序 ⇒ **YAML（也就是 manifest 的 `position`）索引 0 是最靠近 `scan_in` 的那个 cell**。
- 因此两个方向都必须反：装进链 `load_stream = padding + reversed(bits)`（position 0 的位最后到达），
  取出 `place_samples = reversed(samples)`（第一个出来的位属于最高 position）。
- 独立证据：`build/ihp130/vexriscv/dft/8-chain-sim.log` 是 `patterns=12 checks=35004
  mismatches=0`。那个 harness（`litex_tapeout/flow/chain_sim.py`）按"YAML 第一个实例靠 scan_in、
  capture 用 `reversed(in_chain)` 比较"写的，在 2602 位真实网表上 0 mismatch —— 这比任何注释都硬。
  同目录 `8-chain-shift.log` 全 mismatch，但那是早期 shift 自检 harness（`got=x`），不是位序证据。

第一版实现里 `load_stream` 忘了反向，`ScanExecutor.load` 的参数语义也含混（按流顺序收、按反向吐）。
新增的性质测试（把 `PatternSplit.load_stream` 的输出喂给 `ScanExecutor`，再把 `unload` 的输出经
`place_samples` 还原，要求逐位回到原图样）正好在这一点上失败——这就是它存在的理由。修完，
`ScanExecutor.load` 的参数被明确称为 `stream`（"在 `scan_in` 上逐拍呈现的状态"），而不是"图样"。

### 18.4 执行器：并行多链、每链自己的边沿

`scripts/cocotb/scan_chain.py`：

- `run_scan(tck, tm, sce, ports, split, tv, au, mask)`，`ports` 是 `ChainPorts(chain_id, scan_in,
  scan_out, edge)` 的列表。一条测试时钟，链可以各自在上升或下降沿：load 逐周期并行驱动、unload 并行
  采样，两种边沿的链在同一拍内完成，谁也不多打一拍。
- 比较前 `place_samples` 把每条链的采样顺序还原成 position 顺序，再整体 `au ^ (observed & mask)`；
  diff 文件按链打印"哪条链、多少位不同、多少 padding"，而不是"4000 位里有不一致"。

`scripts/cocotb/run_tvs.py`：

- 几何来自契约（`PatternSplit.from_manifest`），掩码宽度对 `pattern_width` 校验。
- 引脚来自 step 配置的 pattern（`pin_name`，"有 `{}` 就填链号，没有就直接用"），与 manifest 记录的
  引脚名不一致时 **warning 而不是失败**：真正命名端口的是 stitching 时的 pattern。

`scripts/cocotb/validate_chain.py`：不再依赖 marshmallow 的 `chain.load_chains`，改用
`Architecture.from_v1`；多链各自随机图样、不 capture 直接 shift 回去。

### 18.5 真实数据上的验证

| 检查 | 结果 |
|---|---|
| 真实 2602-cell 链（`build/ihp130/vexriscv/dft/4-chains.yaml`）单链 round trip | 2602 bits / 2602 cycles，逐位一致 |
| 同一批 cell 重切成 4 条不等长链（651/650/650/651） | padding 0/1/1/0、651 cycles，round trip 逐位一致 |
| 契约几何 == 架构几何（含 `from_manifest` 重建） | 一致 |

回归：`tests/test_scan_pattern_io.py` 14 条（打包/解包、padding、位序、契约拒绝项、`pin_name`）；
`tests/test_dft_pattern_contract.py` 迁到 schema 2 后 23 条仍全绿；全量 `pytest tests` = 461 passed
（+14，2 subtests）。

### 18.6 仍未做，也是下一轮该补的

- **新执行器没在真实 RTL 上跑过**。没有 Verilator/iverilog 的多链回归，cocotb 侧目前的证据只有
  "纯算术 + 契约"这一层：位序、padding、拒绝项都对，但"C 侧驱动真的这么跑"还没被仿真证明。
- **`-max_chains 4` 的真实分链仍要重跑 PNR**。`/grid` 只剩 7.3 GB（94%），一次 librelane run 大概
  吃不住，需要先清理 `build/` 下的旧运行目录再跑——这件事需要先确认，不能顺手删。
- **assembler 仍无端到端回归**（依赖 pyosys）。§18.2 那个 bug 就是它没跑过的证据；真正跑一次
  `Difetto.AssemblePatterns`（哪怕只在一个小设计上）是最该补的一项。

### 18.7 assembler 的端到端回归：它现在真的跑过

§18.2 的 `_locations(chain)` 说明了一件事：没有跑过的路径读起来再对也是空的。所以这一节补的是
**执行证据**，而不是又一个静态检查。

**怎么让它跑起来。** 宿主机 venv 里没有 pyosys（`yosys` 需要 `-y`/pyosys 支持，系统的 0.52 没有）。
可用的组合是 difetto 自己的 `legacyPackages` 里的 python 3.13 + pyosys + bitarray + click + pyyaml：

```
nix build --impure --print-out-paths --expr '
  let f = builtins.getFlake "path:deps/difetto";
      pkgs = f.legacyPackages.x86_64-linux;
  in pkgs.python3.withPackages (ps: with ps; [pyosys bitarray click pyyaml])'
```

（注：顶层 `flake.nix` 的 `devShells.default` 原先进不去：`mkShell system` 返回的是
`devshell.mkShell` 的老式 derivation，没有 `overrideAttrs`，`nix develop` 直接报
`attribute 'overrideAttrs' missing`。现在把 `DIFETTO_PLUGIN` 作为 `extra-env` 传给
`librelane-shell.override`（`create-shell.nix` 会把它转发给 `devshell.mkShell` 并 export），
`default` 就是 `mkShell system` 本身；`nix eval .#devShells.x86_64-linux.default.name` 通过，
生成的环境脚本里 `DIFETTO_PLUGIN` 指向 `<yosys-difetto>/share/yosys/plugins/difetto.so`。
`.#cut` 的 python 同时补了 `pyyaml`，所以下面的 `run_chain.py` 命令可以直接跑。）

**真实产物上跑出什么。** 用 `build/ihp130/vexriscv/dft/{5-cutaway.v,4-chains.yaml,7-test-vectors.txt,
7-golden.txt}` 直接跑 `assemble.py`：pyosys 读入网表、`hierarchy` 通过、端口枚举完成，然后在名字解析处
**拒绝**：

```
Error: 69 test vector name(s) in the cutaway netlist have no place in the scan chain:
'serial_rx[0]', 'sys_clk[0]', 'scan_enable[0]', 'scan_in[0]', 'u_rom/A_DOUT[31]', ...
```

这不是回归，而是**正确的拒绝**：那个 `4-chains.yaml` 里只有 2602 个 `_1xxxx_` 触发器，没有任何
boundary-scan cell，而 cutaway 网表要求每个顶层引脚（以及被 `-macro` 切开的 `u_rom` 引脚）都有一条链上
的位置。真正的 flow 顺序是 `Synthesis → BoundaryScan → Resynthesis → ScanReplace → Cut → Chain`
（`flows.py`），`build/ihp130/vexriscv/` 那套是手写 `build_asic.sh` 跑出来的，跳过了 BoundaryScan。
所以：**那次拒绝证明 assembler 的守卫有效，也证明那套产物不是完整 flow 的产物**。

**BSR 的真实命名（实测，不是猜）。** 在 `nix develop .#cut` 里用 pyosys 加载 `difetto.so` 跑
`boundary_scan -test_mode … -clock …`：实例名是 `<port>.ibsr` / `<port>.obsr`（模块
`_difetto_ibsr` / `_difetto_obsr`），且带 `keep_hierarchy`，所以链里出现的是 BSR 内部 store 触发器的
**层次化名字** `<port>.ibsr/rising.bits\[N\]._store_`——正是 assembler 里 `BSR_RX` 期望的形状，
方括号是 yosys `str()` 的转义形式。

**回归（`tests/test_assemble_end_to_end.py`，5 条）。** 没有 pyosys 时整文件 skip（不假装通过）；
`DIFETTO_PYOSYS_PYTHON=<that python>` 时：

| 测试 | 内容 |
|---|---|
| `..._writes_patterns_a_reader_can_place[flops]` | 两个 `<inst>.q/.d` 伪端口的 cutaway：跑完、产物齐全、契约几何 == 架构几何、**每一位都落在它该在的链位置** |
| `..._writes_patterns_a_reader_can_place[boundary]` | 同一件事再加一条 `input [1:0] a` / `output b` 与真实 BSR 层次化名字 |
| `..._a_name_without_a_place_stops_the_assembly_before_it_writes` | 少一个 cell：非零退出、**不留任何最终或 `.partial` 产物** |
| `..._manifest_has_to_agree_with_the_chain_yaml` | 过期 manifest：拒绝 |
| `..._pin_name_of_a_multi_chain_run_still_resolves` | `pin_name` 的单链/多链两种写法 |

位序断言是**写死的**（`OWNERS = {链位置: 该位置对应的原始 tv 名字}`），而不是从 assembler 自己的
`_locations` 推出来——否则测的只是内部自洽。为此把网表端口遍历抽成了 `assemble.port_names()`，
测试通过 pyosys 子进程问它"原始图样的顺序是什么"，再用自己的映射对位。

**仍未证明。** ①一个真正包含 BoundaryScan 的完整 flow 产物还没被 assemble 过（要么重跑 flow，要么
手工补 BSR 插入）；②`-max_chains 4` 的真实分链仍要重跑 PNR（磁盘不够，见 §18.6）；③新执行器仍没有
仿真器回归。

## 19. 带 BoundaryScan 的完整链：① 做完了，方法是把顺序的六条错误一条条量出来

§18.7 的 ① 是：**没有任何一份包含 BoundaryScan 的产物被 assemble 过**。这一节做完了它，用的不是
SoC，而是一个能读得完的四个触发器的小设计（`sim/dft/small.v`）：一个输入、两个输出，正好让
ibsr 和 obsr 两种寄存器都出现。

```
nix develop .#cut --command env \
    DIFETTO_PYOSYS_PYTHON=<pyosys 解释器> \
    python sim/dft/run_chain.py --out build/dft-small
```

`run_chain.py` 走的就是 `scan_chain.STAGES` 那六步（真的 pass、真的 `nl2bench`、真的 `quaigh`），
然后调 **difetto 自己的 `assemble.py`**，最后把这六步的产物、合同、链拓扑写进 `evidence.json`。
`tests/test_dft_chain_end_to_end.py` 里 5 条不需要工具的断言查链的**形状**（每一步的顺序、排除项、
进程边界），另外 5 条在有工具时查**产物**。实测 3.1 s，10 passed。

### 19.1 实测结果

| 项 | 值 |
|---|---|
| 链 | 6 个 cell，其中 4 个是 boundary scan（2 ibsr + 2 obsr） |
| cutaway | 16 个端口，**0 个时序 cell 残留** |
| 装配产物 | `8-tvs` / `8-au` / `8-mask` / `8-contract.json` 四件齐全 |
| 合同 | `pattern_width = 6`、`chains[0].length = 6`、`bit_order = msb-first`，每个输入都有 sha256 |
| ATPG | 6 条图样，76.3% 覆盖（四个触发器的小设计，覆盖率的绝对值没有意义） |

这是第一次：**一个经过 `boundary_scan` 的网表，被装配成图样并且合同自洽**。§18.7 那次拒绝
（`69 test vector name(s) ... have no place in the scan chain`）现在有了正确的对照组。

### 19.2 让这条路走通的六个顺序问题（每个都先看到失败，才改）

**① `boundary_scan` 插入的 `$eq`/`$mux` 必须和它插在同一个 Yosys 进程里映射掉。**
pass 用 `$mux` 做 TEST 选择、用 `$eq` 算选择信号。写成 Verilog 之后它们是 `\$eq`，再读回来
**不是内部 cell 而是"一个不存在的模块的实例"**——`techmap`、`simplemap`、`opt -full` 都不会再动它，
`nl2bench` 直接拒绝：

```
AssertionError: Unknown cell $eq- are you sure the design is combinational?
```

同一个进程里 `boundary_scan; techmap; opt; abc` 跑完，coarse cell 是 0（实测）。因此
`STAGES` 里 `boundary` 阶段的脚本把"插入 + 映射"写在一起，不是两个阶段。

**② 这一步写网表必须带属性（`write_verilog -noexpr`，不是 `-noattr`）。**
pass 给 BSR 实例打了 `keep`，obsr 的输出**按定义**没人接（它只负责把引脚值抄进链里），
所以任何一次 `opt_clean` 都会把观察寄存器全删掉。属性一被 `-noattr` 抹掉，下一步就救不回来了：
`2b-bounded.v` 里 `dout.obsr` / `parity.obsr` 直接消失，链只剩 4 个 cell。
difetto 的 `Difetto.Resynthesis` 里那句 `SYNTH_WRITE_NOATTR` 必须是 `false`，说的是同一件事。

**③ 因此 `boundary` 阶段不做 `opt_clean`。** 映射要（`techmap` + `abc`），清不要。

**④ `cut` 必须读**链上**的网表，并且在 `flatten` 前清掉 `keep_hierarchy`。**
`bsr.v` 的模块带 `(* keep_hierarchy *)`，`flatten` 尊重它；`sdff_cut` 内部虽然会 flatten 一次，
但"被切的 flop 该有 `.q`/`.d` 端口"这件事，在扫描模块还没摊平时做不到。实测差距是
**16 个端口对 8 个端口**，而 8 端口那份 cutaway 里留着 `din.ibsr.rising.bits[0]._store_.q`
这种"net 还在、驱动被删了"的网——`quaigh` 于是 panic：

```
thread 'main' panicked at src/io/bench.rs:44:9:
Gate input din.ibsr.rising.bits[0]._store_.q is not generated anywhere
```

这条在原来的 `scripts()` 里就存在（`"cut": ... scanned`，读的是未上链的网表），只是没有
BSR 时看不出来。改成读 `4-chained.v` 并加 `setattr -mod -unset keep_hierarchy` 之后，
端口数 16、残留时序 cell 0。

**⑤ `ports` 阶段必须先 `select -module <top>`。**
`add -input` 作用于**当前选择**，而没有选择时是"所有模块"。带 BSR 的网表有子模块，于是三个访问
端口被加到每个子模块上（日志里 `Added wire scan_enable` 逐模块重复），那些子模块随后就成了
"有一堆没人驱动的端口"的模块。摊平后无伤，但摊平之前它是错的。

**⑥ 时钟、test_mode、三个 scan 访问口：既要从 BSR 排除，也要从 cutaway 里删掉。**
只排除不删，`assembler` 依然要为它们找链位置：

```
Error: 2 test vector name(s) ... have no place in the scan chain: 'scan_enable[0]', 'scan_in[0]'
```

它们是"链自己驱动"的引脚，本来就不该出现在组合真值表里；`sdff_cut -exclude_io` 只把它们拉成常量、
端口还在。于是 `cut` 阶段在 `opt_clean` 之后 `delete w:<pin>`，cutaway 只剩链真正承载的东西。

### 19.3 difetto 侧的那一刀：一个 cell 的名字不是唯一的

§18.7 里测到的 BSR 实例名是 `<port>.ibsr/rising.bits\[N\]._store_`（OpenROAD 保留层次，方括号是
`IdString::str()` 的转义）。我们这条链是拓扑链，先摊平再连，同一个 cell 的名字是
`<port>.ibsr.rising.bits[N]._store_`——**分隔符和转义都不一样**。`assemble.py` 只认前一种，
于是拒绝了一份完全正确的链（第一次实测：8 个名字解析不出来）。

在 fork 里改了三处，都只在 `_locations`/`_resolve` 这一层：

| 改动 | 原因 |
|---|---|
| `_plain()`：比较前去掉 `\[` / `\]` 转义 | cutaway 端口名是未转义的，链名是转义的，不归一化就永远对不上 |
| `BSR_RX` 同时接受 `/` 和 `.` 作层次分隔 | 名取决于**生产者**（OpenROAD 保留层次 / 拓扑链已摊平），不取决于设计 |
| 一个 BSR cell 登记两个键：`<pin>[bit]` **和**实例名 | 它既是"引脚的第 N 位"，也是一个被切开的 flop（cutaway 用 `<inst>.q`/`.d` 称呼它），两个名字指同一个位置 |

改完，8 个解析失败降到 2 个（只剩上面 ⑥ 的访问口），删掉访问口后装配通过。

### 19.4 仍未证明的三件事

- **仿真器回放还没有跑通**（§18.6 的 ③）。`run_tvs.py --replay` 的调用路径是对的，卡在工具链：
  cocotb 2.1 生成的 `cocotb_iverilog_dump.v` 过不了 icarus 12 的预处理（`$dumpvars(0, small)`
  那一行）；换 `verilator` 则被 PDK 的 Verilog-1995 UDP 表挡住（`%Error-UNSUPPORTED: Verilog 1995
  UDP Tables`）。这两条都是环境缺口，不是链的问题，所以 `--replay` 目前是**可选项**，跑不通就
  fail，不假装通过。
- **多比特引脚不行。** 引脚宽度 >1 时，cutaway 里会有一个网同时是"模块输入"和"某个被切 flop 的
  `.d`"，`nl2bench` 拒收（`splitnets did not split this mf net`），加 `splitnets -ports` 之后又在
  `setundef -zero -undriven` 里撞上 yosys 的 `Assert '++it == cs.end()'`。这个设计和这份链都只要
  单比特引脚；多比特需要先解决上游。
- **这条链不是 SoC 的链。** 这里的分链是拓扑排序，SoC 上的是 OpenROAD 的物理链（`Difetto.Chain`），
  两条链的 YAML 由同一个 parser 读，但"物理链上 BSR 命名也如上"只是 §18.7 的实测，不是这次的。

### 19.5 与 litex-tapeout 的关系

`sim/dft/run_chain.py` 用的是仓库自己的 `scan_chain.command()`，也就是说 §19.2 的六条修正落在
**两条 flow 共用的那套脚本生成器**上，而不是只落在这个小设计上。SoC 侧的手跑链（
`build/ihp130/vexriscv/dft` 那套）如果重跑，同样会经过这六个阶段；`-max_chains 4` 的真实分链仍要
等磁盘（§18.6 ②）。

### 19.6 接手修正：分层网表的链完整性不再误报

§19.1 的产物里 `scan_chain_complete` 是 `false`、`scan_chain_missing` 是 1，但链本身是完整的：
`4-chained.v` 里 6 个 cell 都在。原因不在链，而在"谁是名字的权威网表"：

- `boundary_scan` 把 `_difetto_ibsr` / `_difetto_obsr` 的模块**定义**留在 `3-scanned.v` 里，
  定义内部的 store flop 叫 `\rising.bits[0]._store_`；
- 链文件里的名字是摊平后的实例路径 `din.ibsr.rising.bits[0]._store_`。

拿前者去比后者，一条完整的链会被判成"少一个 cell"；`scan_flops` 也只数到 4（两个模块定义各算
一次）而不是 6。这是检查器的误报，不是链的缺陷。

修正两处，都是同一件事的两面：

- `chain_report()` 在 `4-chained.v` 存在时用它作名字权威——它才是 stitcher 摊平、命名的那份网表；
  不存在时才退回 `3-scanned.v`。比较前去掉 Yosys 转义标识符的前导 `\`。
- `measure()` 的 `scan_flops` 用同一份权威网表，因此分层 BSR 设计上报的是实例数（6），不再把
  模块定义当成实例数（4）。

`tests/test_scan_chain.py` 新增两条：分层网表按摊平名比较后 `complete=True`；把 YAML 里的
`din.ibsr.rising.bits[0]._store_` 删掉后仍然 `complete=False`、`missing=1`。后者是这次修正的
**反向对照**——改的是名字权威，不是把检查放水。用 `build/dft-small` 的真实产物重算：
`scan_flops=6`、`scan_chain_flops=6`、`missing=0`、`complete=True`、`connected=True`。

## 20. MbistCSR 接入：CSR 能启动、第二个时钟域、以及哪一步真的被证明了

§19 之前，MBIST 在 SoC 里的接线（`a9efac3`）就已经在了：两个 `MbistCSR`、两个
`WishboneSRAM(bist=...)`、CSR 组、CPU hold、`mbist.json`。但那时它有一处自己写在注释里的
缺口，和一处没有证据的地方：

| 缺口 | 这一轮的处理 |
|---|---|
| `A_BIST_CLK` 等于 `sys_clk`，注释写的是 "documented gap" | `bist_clk` pad + `cd_bist`；March 引擎、阵列、`A_DOUT` 一起搬到测试时钟 |
| 没有"CSR 启动一次真实 March 运行并读回结果"的仿真 | `sim/sram/test_sram_mbist_csr.py`：**真的 IHP 模型 + 真的 CSR 写通路 + 两个不整除的时钟** |

为什么这件事值得单独做，而不是改一句注释：IHP 宏自己会切时钟

```
assign CLK_MUX = (A_BIST_EN==1'b1) ? A_BIST_CLK : A_CLK;
```

也就是说 `A_BIST_EN` 一拉高，**整个宏（包括 `A_DOUT` 的寄存器）就换到 `A_BIST_CLK` 上**。
所以"控制器的读延迟按 BIST 周期算"不是风格选择，而是宏的语义；反过来，控制器留在 `sys` 上、
把 `A_BIST_CLK` 接成另一个频率，只是把一个错误藏起来。

### 20.1 两个域之间只过事件，不过电平

> 本节记录的是上一版 toggle 方案；§21.2 已把它换成 request/acknowledge 电平握手。下面关于
> “电平不能直接用”的理由仍然成立，但结论不再是“用 toggle”，而是“用保持到应答的请求”。

`MbistCSR(bist_clock_domain="bist")` 时：

* sys 侧留 `start_toggle`（每次启动翻转一次）、`done_sync`/`done_sync_prev`（收另一边的事件）、
  `run_active`（进行中标志）、`done_sticky`，以及四个快照寄存器；
* bist 侧留引擎本身，加 `start_sync`/`start_sync_prev`（收启动事件）、`done_toggle`（发完成事件）、
  以及**首次失败掩码的锁存**。

电平不能用的理由是具体的：一次启动在 sys 侧只有一个周期宽，被慢 3.7 倍的时钟采样时，
要么一次看不到（周期太长），要么在 FSM 已经离开 DONE 之后又被看一次（如果接收侧直接用电平）；
而完成信号本来就只有**一个 BIST 周期**宽。翻转一次的事件无论哪一边更慢都恰好被看到一次，
接收侧再从边沿重新生成**自己域宽度**的脉冲——这就是 LiteX 在两个无关时钟之间传脉冲的做法。

`cpu_hold` 因此不再引用 `ctrl.busy`（那在 bist 域），而是引用 sys 侧的 `run_active`：
一个 11N+2 周期宽的电平跨域同步，是这个设计最容易埋进去的 bug，而它只在综合后
两条时序路径"碰巧"对上时才失败。

### 20.2 migen 的一个陷阱：`ClockDomainsRenamer` 只改一层 fragment

第一版想的是 `ClockDomainsRenamer({"sys": "bist"})(MarchCController(...))`。它不成立：
`rename_clock_domain()` 只重写**一个** fragment 的 `sync` 字典，而 `migen.genlib.fsm.FSM`
把 `state <= next_state` 注册在**它自己的** fragment 里。结果是引擎的寄存器去了 bist 域，
**状态机留在了 sys 域**——综合能过、端口能对、仿真在单时钟下也能过。

现在的写法是把两种东西分别处理：控制器自己的语句用 `getattr(self.sync, clock_domain)`，
FSM 则换**类**（`ClockDomainsRenamer({"sys": cd})(FSM)`），因为类的一层就是它自己的全部。
`tests/test_mbist_clock_domain.py` 把这件事变成断言：展开网表，按 `always @(posedge ...)`
切块，直接检查每个寄存器落在哪个时钟上，并且 sys 域里**只许**有握手寄存器——
不是"应该有"，是"有别的就失败"。

### 20.3 结果总线为什么要在完成时快照一次

`errors`(16 bit)、`fail`(13 bit)、`fail_bits`(32 bit) 都是多比特。逐位打两拍是错的
（同一次变化的不同位会在不同周期到），正确做法是**在事件上整块复制一次**。所以：

* bist 域里锁存"首次失败的位掩码"（那个 strobe 只有一周期，必须在那里锁）；
* `run_done` 到达 sys 域时，把 `failed`/`errors`/`fail`/掩码一次性拷进 sys 侧寄存器；
* CSR 读的永远是 sys 域的快照。

代价是"跑到一半读 CSR 读到的是上一轮的值"——这是**故意**的：跑到一半时 CPU 被 held，
本来就读不到；而一个能在中途读到半新半旧数值的接口，是更糟的选择。

### 20.4 SoC 侧：pad、域、约束

`examples/gen_vexriscv_soc.py`（`LITEX_TAPEOUT_WITH_MBIST=1`）现在加 `bist_clk` pad、
`self.clock_domains.cd_bist`、`A_BIST_CLK = cd_bist.clk`，并在 SDC 里写：

```
create_clock -name sys  -period 20.000 [get_ports {sys_clk}]
create_clock -name bist -period 40.000 [get_ports {bist_clk}]
set_max_delay -datapath_only 2.000  -from [get_clocks {sys}]  -to [get_clocks {bist}]
set_max_delay -datapath_only 15.000 -from [get_clocks {bist}] -to [get_clocks {sys}]
set_false_path -from [get_pins {u_ram/A_CLK u_rom/A_CLK}] -to [get_clocks {bist}]
set_bus_skew 2.000 -from [get_clocks {bist}] -to [get_clocks {sys}]
```

五个说明：

* 40 ns 是**占位**（25 MHz）。真实值来自 ATE/JTAG 接口契约：慢时钟费测试时间，快时钟费
  shift power 和 IR drop。
* sys→bist 的 2 ns 是给启动/abort 请求的同步器输入一个到达上限。bist→sys 不再用 2 ns：
  结果快照要等 `run_done` 过两拍同步后才整块拷贝，数据是准静态的；真实的物理要求是
  各位之间的 skew。2 ns 会把 fail/error 归约锥（CTS 后实测 4.9 ns）压进同一个预算，
  15 ns 仍保证一个 20 ns sys 周期内稳定。
* `u_ram/u_rom/A_CLK` 到 bist 域是结构上的假路径：功能模式下宏由 A_CLK=sys 驱动，但
  MBIST 时阵列由 A_BIST_CLK=bist 驱动，`A_DOUT` 只被 March 比较器在测试时钟域采样。
  不排除的话，sys→bist 的 2 ns 预算会覆盖 4.4 ns 的宏读出加比较器锥（实测 7.6 ns），
  物理上不可能收敛。
* 这里不再用双向 `set_false_path` 当 CDC 证明。启动是 request/acknowledge 电平握手，
  结果是 bundled-data 总线；`set_max_delay -datapath_only` 给同步器输入一个到达上限，
  `set_bus_skew` 给结果总线的各位一个偏斜预算。它们仍然只是约束，不是 CDC 证据——证据是
  §20.5 的仿真和 §21 的重复启动/超时测试。
* `mbist.json` 里 `bist_clock_domain=bist`、`bist_clock`、`bist_handshake` 三个字段记录实际
  接线，判断依据是**生成时**有没有 pad，不是配置文件里写了什么。

### 20.5 三层证据，各证明一件事

| 文件 | 规模 | 证明了什么 |
|---|---|---|
| `tests/test_mbist_clock_domain.py` | 13 条，1.7 s | 跨域握手在 migen 仿真里成立（stub 存储，同宏时序）；网表里每个寄存器落在哪个时钟上；单时钟路径不回归；重复启动拒绝；超时 abort |
| `sim/sram/test_sram_mbist_csr.py` | 3 条，16 s | **官方 IHP 模型**上：CSR 写通路启动 March C-、两时钟不整除、阵列交还、模式残留（全 0）、第二次运行能重新触发、故障钩子的位掩码跨域 |
| `tests/test_vexriscv_mbist_soc.py` | 11 条，14 s | VexRiscv SoC 上：`A_BIST_CLK` 追到 `bist_clk` pad、引擎寄存器在测试时钟域、CPU hold 用 `run_active`、SDC 的 max_delay/bus_skew、yosys 无 undriven |

实测数字（`--only mbist_csr`，sys 10 ns / bist 37 ns）：

| 项 | 值 |
|---|---|
| 一次完整 March C- | 11266 个 BIST 周期 = **41689 个 sys 周期** |
| 若跑在 sys 上应该是 | 11266 个 sys 周期（断言的下界是 11266×37/10 = 41684） |
| 干净运行 | `done=1 failed=0 errors=0 fail_bits=0 busy=0`；`A_BIST_EN` 高 41677 个周期后拉低 |
| 故障注入（地址 2，翻转 bit0） | `failed=1 errors=5 fail=0x402=1026 fail_bits=1` |
| 交还后功能读 | 之前写进 0x10 的 `0xDEADBEEF` 被 March 的最后一个写相位清零 |

第二条断言是这一节里最有价值的一条：**如果引擎还在 sys 域，它会用 11266 个周期跑完，
测试立刻失败**。这不是"看起来跑通了"，是把"跑在哪个时钟上"变成了可测的量。

### 20.6 仍未证明的事

- **时钟切换仍不是库级 glitch-free。** 宏内部是 `assign CLK_MUX = EN ? BIST_CLK : CLK`，一个纯
  mux；SoC 侧的所有权协议保证 `A_BIST_EN` 只在功能桥空闲、`A_BIST_MEN/WEN/REN` 全低时变化，
  但纯 mux 仍可能吐出一个窄脉冲。协议能保证这个脉冲不伴随存储操作，不能替代一个带同步的
  时钟 mux 单元。真芯片要么用库里的 clock-mux/ICG，要么由 tester 在切换时同时停住两路时钟。
- **at-speed / March capture STA 仍未跑。** 现在有 `set_max_delay -datapath_only` 和
  `set_bus_skew`，但没有在真实 PnR 后报告过 `A_DOUT` 到比较器、以及 2FF 同步器的 MTBF。
- **CSR 读写只到 `wr_stb` 一级。** harness 里没有 CSR bank，用的是 `finalize()` + 直接驱动
  `wr_stb`/`wr_data`（地址译码以外的全部路径）。SoC 上"真的 CPU 写这个寄存器"仍只有结构测试
  （寄存器被 `CSRStorage` 的写分支驱动、CSR 出现在 `mbist.json`），没有 firmware 级证据。
- **阵列交还后不检查内容以外的东西。** 只验了一个字被清零，没有做全阵列比对；March C- 的
  最后一个写相位写 0，所以"全 0"是可用但不强的判据。

上面几条里，reset synchroniser、重复启动拒绝、超时 abort、功能口 ACK 隔离已经在本轮补上，
见 §21；剩下的时钟 mux 与 at-speed STA 是下一轮的前置条件。

## 21. 本轮修正：hold / handshake / ownership / test access

### 21.1 CPU hold 不再是 CSR storage 的电平

原来的 `cpu_hold` 是 `busy | external_start | _start.storage`。当 CPU 写 1 到 start CSR 后，
`run_active` 把 CPU 拉进 reset，而 `storage` 只有 CPU 自己能清——死锁。现在四个概念分开：

| 名字 | 是什么 | 谁驱动 |
| --- | --- | --- |
| `START_COMMAND` | CSR 写入或 `mbist_start` 的边沿，一次性 | `start_req` |
| `RUN_ACTIVE` | 一次 March 运行正在进行 | sys 侧寄存器，start 事件置位，完成/abort 清除 |
| `TEST_SESSION` | 外部 test mode 整个会话 | 同步后的 `test_mode` pad |
| `CPU_RELEASE` | `~(RUN_ACTIVE \| TEST_SESSION \| TEST_RESET)` | 组合输出 |

`cpu_hold = RUN_ACTIVE | TEST_SESSION | TEST_RESET`，`_start.storage` 不再参与。运行结束就
释放 CPU，即使 start 位还是 1；`tests/test_mbist_clock_domain.py` 和
`sim/sram/test_sram_mbist_csr.py` 都把这个条件写成了断言。

### 21.2 start：request / acknowledge，而不是 toggle

`start_level` 是 sys 侧的请求电平，保持到 BIST 侧回答；BIST 侧 2FF 后：

* 引擎空闲且已拿到 array grant → 接受，拉 `start_ack`；
* 引擎忙 → 拉 `start_reject`，不启动；
* 请求撤销后，ack/reject 一起撤销。

sys 侧只在 `run_active == 0` 且没有未完成的 `start_level` 时发新请求；运行中再次写 start
只置 `start_rejected`（status bit 3），不会排队、不会产生第二次 toggle。`start_ack` 和
`start_reject` 都是电平，跨域后再边沿检测，两个事件不可能在接收域互相抵消。

### 21.3 reset / pad / timeout

* `cd_bist.rst` 由 `AsyncResetSynchronizer` 驱动，`ASICPlatform` 把它 lower 成
  `litex_tapeout_reset_sync`（异步置位、两级同步释放，`async_reg` + `keep` 属性）。测试时钟
  停住时，reset 仍然可以异步拉高。
* `test_mode`/`mbist_start` 在 SoC 侧各有一组 2FF（`async_reg` + `keep`），之后才参与
  `external_start` 和 `TEST_SESSION`；DFT endpoint 自带 `test_mode`/`test_reset`/
  `scan_enable` 的 2FF。
* 这些属性覆盖综合与 STA：`keep` 防止同步器被优化/合并，`async_reg` 供 STA 识别；SDC 用
  `set_max_delay -datapath_only` 和 `set_bus_skew` 约束跨域路径与结果总线。**尚未做**的是
  同步器之间的相对布局约束（例如 `set_dont_touch`/手工摆放），这要在真实 PnR 后检查。
* sys 侧 watchdog 以 `run_cycles*8 + 256` 为上限；超时后置 status bit 4 并发 abort 请求。
  BIST 时钟恢复后 FSM 回 IDLE、`A_BIST_EN` 拉低、`abort_ack` 回 sys，CPU 才释放。如果测试
  时钟**永远不回来**，sys 在超时后再等 256 个周期就主动撤掉 `bist.req`：`grant` 随之下拉，
  `A_BIST_EN/MEN/WEN/REN` 全部被门控为 0，CPU 也释放；BIST FSM 仍停在原状态，等时钟恢复后
  再由 abort 送回 IDLE。强制释放会置 `stale_run`，在旧 BIST 侧给出 abort ack 之前拒绝新的
  start，避免把旧运行的迟到 `done` 当成新运行的结果。测试里用 200 ns 的 BIST 周期验证
  `timeout=1, done=0, hold=0`，并用完全不驱动 BIST 时钟的用例验证最后这条强制释放路径。

### 21.4 SRAM ownership

`BistPorts` 增加 `req`/`grant`。`MbistCSR` 在 `run_active` 期间拉 `req`；`WishboneSRAM`
只在功能桥没有 pending、也没有 CYC/STB 时拉 `grant`。`A_BIST_EN` 及整组 `A_BIST_MEN/WEN/REN`
都被 `grant` 门控，功能口：

* `accepted` 被 `req`/`grant`（以及控制器的 `en`）挡住；
* `response_valid` 被同一个 lockout 挡住，BIST 期间不回 ACK，也不回 ERR；
* 已经接受的 functional 事务允许完成，grant 等它完成后再拉高。

`sim/sram/test_sram_bist.py` 的 `bist_excludes_functional_access` 现在要求 master 在 BIST
期间**拿不到 ACK**（`hold_cyc` 事务返回 `aborted`），而不是像以前那样要求一个假 ACK。
`sim/sram/test_sram_mbist_csr.py` 新增了端到端版本：从 CSR 启动一次运行，在
`A_BIST_EN` 为高时发起 Wishbone 写，断言没有 ACK/ERR，然后等运行完成。

时钟 mux 仍是宏内部的纯 mux；协议保证切换时 MEN/WEN/REN 全低、功能桥空闲，但不声称
glitch-free。库级 clock mux/ICG 或 tester 同时停两路时钟仍是下一轮的事。

### 21.5 DFT endpoint 真正接进 SoC

`examples/gen_vexriscv_soc.py` 新增 `LITEX_TAPEOUT_WITH_DFT=1`：

* 例化 `ASICDftEndpoint(chains=1)`，接 `test_mode/test_reset/scan_enable/
  scan_in/scan_out` pad；
* `cpu.reset` 加 `dft_cpu_hold`，但 `dft_scan_reset` 是独立输出，不参与 CPU hold；
* `ASICDftEndpoint.cpu_hold = test_mode_sync`，`scan_reset = test_reset_sync`；
* `mbist_*_test_session` 使用 endpoint 的 `test_mode` 2FF 输出；
* `check_budget()` 现在比较 `shift_clocks` 集合，未路由的 shift clock 直接报错；
* `tests/test_vexriscv_dft_soc.py` 检查生成网表里的 hold/scan_reset 分离、2FF、pad 接线和
  yosys 无多驱动。

在 §21 这一轮，真正的 `TestModeController`（JTAG DR router、loader access、analog test
access）还没有实现；当时接到 SoC 的只是 endpoint + scan reset policy。 §22 补上了策略层和
SoC 的 MBIST/CPU-hold 接线；JTAG TAP、loader 总线和 analog pad 仍按 §22.8 的边界处理。

### 21.6 DFFRAM

保持 deps 子模块，不在任何 flow 路径上；适用/不适用场景见 `docs/dffram.md`。大容量主 SRAM
替代需要 PPA 比较，非易失 Boot ROM 不适用。

## 22. TestModeController：从预算端点走到策略层

`ASICDftEndpoint` 只负责“预留资源 + 同步测试引脚”，它不知道 scan、MBIST、loader 和 analog
之间的所有权关系。 §21.5 留下的空位现在由 `litex_tapeout/ip/test_access.py` 中的
`TestModeController` 填补。控制器不实现 TAP，也不把 LiteX 的 debug 系统重写一遍；它只把
一个已经同步到 `sys` 域的 `TestRequest` 翻译成各模块的 enable/start/reset，并在任何不一致
时选择“谁都不许动”。

### 22.1 request / status 与单一 owner

`TestRequest` 的字段是电平：

| 字段 | 含义 |
| --- | --- |
| `test_mode` | 整个测试会话；CPU hold 只由它驱动 |
| `mode` | `IDLE/SCAN/MBIST/LOADER/ANALOG`，同一时刻只能有一个 owner 请求 |
| `scan_session` | scan 所有权窗口；capture 期间 SCE 拉低也要保持 |
| `scan_enable` | scan 链 shift 使能，不等于 session |
| `scan_reset` | scan 链 reset，独立于 CPU hold |
| `capture_request` | ATE capture 电平标记；保持 scan session 打开，不生成时钟脉冲 |
| `mbist_start` / `mbist_abort` | MBIST 命令 |
| `loader_enable` | loader 总线授权 |
| `analog_enable` / `analog_select` | 模拟测试总线 |

`MbistOwnership` 把 `mode + scan_session` 解码成
`scan_owner/mbist_owner/loader_owner/analog_owner`。它不信任“模式字段”和“组件 enable”
一定一致：如果 `mode=SCAN` 而 `mbist_start=1`，或者 `scan_enable`/`capture_request=1`
出现在 MBIST 模式，或者 scan 控制位没有对应的 `scan_session`，`conflict` 拉高。所有
grant 都从
`owner_valid = test_mode & ~conflict` 派生，因此 scan/MBIST/loader/analog 不可能对“当前
owner 是否有效”给出不同答案。`conflict` 同时进入 `TestStatus`。
`mode > MODE_ANALOG` 也按冲突处理，避免保留编码落进某个 owner。

### 22.2 CPU hold、scan reset 和 scan enable 是三条独立策略

`TestModeController.cpu_hold` 由内部锁存的测试会话驱动，而不是直接等于 transport 的 `request.test_mode`：

* `scan_reset` 不参与 CPU hold。 把 scan reset 接到被扫描 FF 的异步 reset 是 scan 插入的
  正常要求；如果它同时参与 CPU hold，shift 期间就会把 CPU 一直按住或把链清零。 这两件事
  必须分开。
* 链的 shift clock 是 ATE 直接驱动的 `sys_clk`；RTL 里没有独立 scan clock，也没有
  scan clock gate。 控制器只输出 owner 限定的 `scan_enable` 和 `scan_reset`
  （`request.* & ACTIVE & scan_owner`）。 因而 MBIST/loader 模式即使有人把
  `scan_enable` 留在 1，SCE 也不会到达链。
* `scan_session` 是独立的锁存会话位：先由 `scan_enable` 或 `capture_request` 打开，
  只在 `test_mode` 撤销且当前 owner 已 drain 后关闭。 capture 时可以把链 shift
  enable 拉低，同时拉高 `capture_request`，仍保持 `MODE_SCAN`；不能用 SCE 去切换 mode。
* `capture_request` 是 **ATE 控制的电平标记**，不是 SYS 域自动生成器，也不产生时钟。
  tester 在 capture 窗口内自己给 `sys_clk` 有效的 capture edge(s)，然后撤销该标记。
* `TestStatus` 的 bit 2 报告 `scan_active`（scan session 由当前 owner 持有），不再报告
  一个不存在的时钟门状态。

### 22.3 MBIST：session 和 start 继续分离

`mbist_session = request.test_mode`，它是 CPU hold 的会话条件；`mbist_start` 只在
`mode=MBIST`、`test_mode=1`、且没有 conflict 时有效。 `mbist_start` 保持电平，由
`MbistCSR` 自己的边沿检测变成一次命令，控制器不再叠加第二级边沿检测。 这避免 §21.1 的
死锁，也避免两个边沿检测器在慢时钟下把命令宽度变成不可预测的值。

`TestModeController` 还收集 `mbist_busy/done/failed/timeout`。 `MbistCSR` 现在公开
`busy/done/failed/timeout` 四个状态信号。 SoC 用 `done_sticky` 的 AND 表示两块 SRAM 都完成，
避免一块先完成就把整个测试报告成 PASS；`failed/timeout` 仍是 OR。 公开的 `done` 一周期
strobe 不能跨时钟域直接 AND。

`TestModeController` 不再把 transport 的 `request.mode` 直接交给 ownership decoder：它在
IDLE 接受请求时锁存 `owner_mode`/`owner_transport`，然后经过
`IDLE -> QUIESCE -> ACQUIRE -> ACTIVE -> DRAIN -> RESTORE -> IDLE`。  `test_mode` 和
`cpu_hold` 在 QUIESCE/ACQUIRE/ACTIVE/DRAIN/RESTORE 全程保持；`policy_request` 的
scan/MBIST/loader/analog 字段只在 ACTIVE 曝光，RESTORE 结束才清 owner。

QUIESCE/ACQUIRE 不再无条件前进：SoC 把 `quiesce_ack` 接到 ROM/RAM 功能桥和 loader
master 的 CYC/STB 为空，`mbist_grant` 接到两颗 SRAM 的 `bist.grant`，`restore_ack`
接到两颗 SRAM 的 grant 都已撤销。控制器从 QUIESCE 就拉高 `mbist_acquire`，让 SRAM
wrapper 先封功能口，等 ACQUIRE 看到真实 grant 后才进 ACTIVE；DRAIN 同时检查
`mbist_run/mbist_busy/loader_active/capture_busy/analog_enable`，RESTORE 等 grant
撤销后才释放 owner。这样首次 start 不会与 functional Wishbone 事务竞争，超时/abort
后也不会在数组仍归 BIST 时把 CPU 放回。  MBIST 完成且
host 已切换到另一个 mode 时，ACTIVE 进入 DRAIN；DRAIN 等 `mbist_busy`/`mbist_abort`
消失，RESTORE 期间 loader 若仍是 owner 会继续 enable 以排空 in-flight frame，否则 flush。
所以 start 脉冲结束而 March engine 仍在 `busy` 时，direct-pad 的 `mode` 仍保持 MBIST，
loader 请求被挡在 `loader_enable`/`conflict` 之外。  `transport_id` 由 SoC 的
`test_transport_owner` 驱动：0=none、1=direct pad、2=JTAG；没有 owner 时控制器不接受
新的 test_mode 请求。

### 22.4 loader：未授权时 flush 常高

`LoaderAccess` 包装现有的 `WishboneStreamLoader`，`flush = ~enable | flush_ext`。 控制器
没有把 loader 选为 owner 时，flush 常高：loader 状态被复位，CYC/STB 被清掉，已经在传输
中的帧也会被丢弃，不会在总线上留下半截事务。 这比只挡新帧更接近 `WishboneSRAM` 的 abort
约定。 当前 SoC 以 `with_loader=True` 例化控制器，`serial_loader` 是专用 UART；loader
Wishbone master 的地址窗口固定为 SRAM word aperture。

### 22.5 analog：只保证数字安全态

`AnalogTestAccess` 只在 `test_mode & enable` 时拉高 `analog_enable`，未使能时
`analog_select` 清零。 RTL 无法建模模拟传输门，真正的 analog switch 是库单元；这里能做
的是保证错误传输状态不会把参考源或探针接进功能模拟岛。 模拟 pad/开关还没有在 SoC 中接线。

### 22.6 JTAG IR / DR router

`JtagDataRegister` 只实现 capture/shift/update 三个 TAP stroke：capture 采样
`capture_value`，shift 把 TDI 从 LSB 移入，update 把当前 shift 值锁到 `update_value`，
TDO 是当前 LSB。 `JtagInstructionRegister` 单独保存 IR，reset 回 IDCODE；IR 和 DR 不共用
移位寄存器，否则 Update-IR 后一个 TCK 里指令会作为数据被看到。

`JtagDRRouter` 按 instruction code 选择 DR，未选中的 DR 不收到 capture/shift/update，TDO
由 `Case` 多路选择；未知 code 回退到 1-bit bypass（TDO=TDI）。 它只消费 TAP 的三个 stroke，
**不产生 TAP 状态机**；TCK/TMS/TRST 的 TAP 仍应复用 LiteX 的 JTAG 组件，而不是在 Difetto
里重写一套 SoC debug。

### 22.7 SoC 接线

`examples/gen_vexriscv_soc.py` 在 `LITEX_TAPEOUT_WITH_DFT=1` 时：

* 仍然例化 `ASICDftEndpoint` 接
  `test_mode/test_reset/scan_enable/scan_capture/scan_in/scan_out` pad；
* 新增 `TestRequest` 和 `TestModeController(with_loader=True)`；
* `test_mode` 用 endpoint 的 2FF 输出，`scan_enable` 用 endpoint 的 2FF 输出，
  `scan_capture` 是同步后的 ATE capture 电平窗口，`scan_reset` 用 endpoint 的独立输出，
  `mbist_start` 用 SoC 的 2FF；
* `scan_session` 由 `test_mode & (scan_enable | scan_capture)` 置位，只在 `test_mode`
  撤销且 owner drain 后清除；`mode` 由 `mbist_start_sync | test_mode.mbist_busy` 优先选
  `MBIST`，否则由 `scan_session` 选 `SCAN`，否则 `LOADER/IDLE`；start 脉冲结束但 March
  busy 时不会被 loader 抢走；
* CPU reset 使用 `test_mode_cpu_hold`，`mbist_*_test_session` 使用
  `test_mode_mbist_session`，`mbist_*_external_start` 使用 `test_mode_mbist_start`；
* `test_mode.conflict`、`scan_active`、MBIST 状态写入 `TestStatus`；目前 status
  已通过 CSR 和 JTAG status DR 可读。

`tests/test_vexriscv_dft_soc.py` 因此改成检查控制器路径：CPU reset 必须出现
`test_mode_cpu_hold`，MBIST session 必须来自 `test_mode_mbist_session`，start 必须经过
`test_mode_ownership_mbist_start`，scan enable/reset 必须带 `test_mode_scan_owner`，且生成
网表中不存在 `scan_clk`，并且 yosys 无多驱动。 `tests/test_test_access.py` 用 migen 仿真覆盖：CPU hold 与 scan reset 分离、
冲突请求谁都不使能、MBIST session/start 分离、loader 未授权 flush、analog 安全态、JTAG
DR 的 capture/shift/update、IR 的 LSB-first 移位。

### 22.8 仍未完成的部分

这一轮让控制器成为**可仿真的策略层并接入 SoC 的 MBIST/CPU hold 路径**，但不是完整的
manufacturing test controller：

* §24 已实现带 TCK/TMS/TDI/TDO/TRST 的 ASIC soft TAP；这里描述的是当时仅有 DR 侧协议的状态。
* §24.4 已通过 request/acknowledge CDC 把 `TEST_CONTROL` 和 `MBIST_STATUS` 接到
  `TestModeController`；多比特 request/status 不再直接打两拍。
* analog select 仍未接 pad/开关；§23 没有把模拟开关纳入默认 SoC。
* §23.3 的独立 scan clock 路径已删除：首版链直接在 ATE 驱动的 `sys_clk` 上 shift，
  不存在 `scan_clk` pad、门控输出或时钟切换证明需求。
* §23.2 已把 `TestStatus` 接成 CSR；§24.4 已实现 JTAG status DR 的 CDC 路径。
* 自动 capture generator 不提供：SYS 过采样不能保证 minimum pulse width；capture edge
  由 ATE 直接给 `sys_clk`。

## 23. Test access expansion: loader, status CSR, scan clock and the next transport

§22 left loader, analog, status and JTAG transport at the boundary.  This round moves the
items that do not depend on a new SoC debug subsystem into the RTL and records why the
remaining two need a transport design rather than another pin-level mux.

### 23.1 Loader is now a real bus master with a transport

`examples/gen_vexriscv_soc.py` now instantiates `TestModeController(with_loader=True)`.
The loader is added as a second Wishbone master (`self.bus.add_master("loader", ...)`) and
gets a dedicated `serial_loader` UART through `RS232PHY`, not the console UART.  The
`serial_loader` pins are only requested in DFT builds, so a non-DFT SoC keeps its old pin
list.

The loader window is the SRAM word aperture, not the full bus:

* `loader_base = self.cpu.mem_map["sram"] >> 2` (word address; the host frame carries a
  word address, not the byte address used by the CPU memory map);
* `loader_limit = loader_base + (4096 // 4) - 1`;
* a frame outside `[base, limit]` gets `STATUS_ERR` and **no** `CYC/STB`; this is checked
  in `WishboneStreamLoader` before the bus, not left to the SoC decoder.

This matters because `adr_limit` alone was only an upper bound.  A loader frame below the
SRAM base could otherwise select ROM or the CSR bridge even though it was “inside” the
limit.  Both bounds are now driven constants in the netlist; an ASIC netlist has no
register initialisers, so `Signal(reset=...)` without a driver is not a bound.

`test_mode` with neither scan nor MBIST selected selects `MODE_LOADER` and asserts
`loader_enable`; the CPU is already held by `cpu_hold = test_mode`.  Asserting test mode
for scan opens a `scan_session`; MBIST busy keeps ownership until March completes, and
loader is disabled while the session or busy is held.  If both scan and MBIST request at
once, the existing conflict rule still wins.

### 23.2 TestStatus is a CSR

`TestStatusCSR` maps the 16-bit status to `test_status_status` and adds
`test_status_clear`:

| bit | meaning |
| --- | --- |
| 0 | test_mode |
| 1 | ownership conflict |
| 2 | scan session owned (scan_active) |
| 3 | loader active |
| 4 | MBIST busy |
| 5/6/7 | MBIST done/failed/timeout (live) |
| 8 | analog enabled |
| 9-11 | mode |
| 12/13/14 | done/failed/timeout sticky |

The live bits are current values; the sticky bits latch the controller's one-cycle
`done/failed/timeout` strobes so a CSR read after the event still sees it.  Writing 1 to
`test_status_clear` clears the sticky bits.  This is deliberately separate from the
`mbist_*_status` CSRs: the test controller reports *policy* state (owner/conflict/loader),
while the MBIST controller reports its engine state.

### 23.3 Scan clock: removed in favour of the ATE-driven system clock

First silicon has no independent scan clock.  The 3405 scanned flops all keep their
functional `sys_clk`, and the ATE drives that clock during shift and capture.  There is no
`scan_clk` pad, no gated `dft_scan_clk`, and no `ScanClockControl`/`IhpClockGate` instance
in the SoC.  The DFT contract declares `DFT_TEST_CLOCK_WIRE: sys_clk`, so the manifest and
the ATPG shift schedule name the clock that really moves the chain.

What the controller still owns is the shift *enable* and the scan reset:

```
assign test_mode_scan_enable = (request.scan_enable & ACTIVE & scan_owner);
assign test_mode_scan_reset  = (request.scan_reset  & ACTIVE & scan_owner);
```

The tester protocol is therefore: assert `test_mode`, open a scan session
(`scan_enable` or `scan_capture`), pulse `sys_clk` N times for shift with `scan_enable=1`,
drop `scan_enable` for the capture cycle(s), then shift out.  Doing this required no
glitch-free clock mux because the tester replaces, rather than adds to, the system clock
during the scan session.

### 23.4 ICG: `sg13cmos5l_slgcp_1` on the `dft` and `uart` domains

The IHP SG13CMOS5L standard-cell library has two relevant cells:

* `sg13cmos5l_lgcp_1`: `CLK`, `GATE`, `GCLK`; the Liberty marks it `dont_use`.
* `sg13cmos5l_slgcp_1`: the same plus `SCE`; Liberty marks it `dont_touch` **and**
  `dont_use`, so it is only ever used as an explicitly instantiated gate.

A power revision now uses the second cell: `IntegratedClockGate` in
`litex_tapeout/ip/clocking.py` gates the `dft` domain (test endpoint, test-mode
controller, loader UART, test-status and MBIST CSR banks, JTAG bone) and the
console `uart` domain.  `SCE` is tied to the raw `test_mode` pad, so scan shift,
capture and every test mode still see the ungated clock and the gated flops stay
on the chain (3 552 cells, 0 mismatches).  `GATE` is `activity_hold | reset`,
where the 13-bit hold counter lives on the ungated clock, and every event that
can change a gated block appears as an activity source (RX synchroniser, TCK
edges, gated stream levels, gated CSR bank decode).

Two flow consequences are recorded here because they are not obvious:

* The Verilog attribute `(* dont_touch *)` must **not** be put on the instance.
  This OpenROAD build (dcf36133) throws `std::stoi` from `link_design` on any
  instance carrying it, which aborts floorplan before placement.  The Liberty
  `dont_touch`/`dont_use` on the cell itself protects the gate instead.
* A route resumed with `--from OpenROAD.GlobalRouting` on the chain state skips
  `RepairDesign`, CTS and post-CTS resizing.  Resume at `OpenROAD.RepairDesign`
  like `physical_route_command.json`; without CTS the gated clock nets are
  unrouted, GRT reports them as large-fanout signal nets, and antenna repair
  spends 20+ minutes in `grt::RepairAntennas::checkNetViolations`
  (`ant::wiresToPolygonSetMap`) instead of 3.

Area, timing and functional-power deltas against the post-fix baseline are in
`docs/ppa_progress.md`.  The gated domains were measured idle in the CRC
workloads, so the measured saving is the idle-domain case only.

### 23.5 ASIC TAP: reuse `JTAGTAPFSM`, add `ASICJTAGTAP`

The TAP is not a second state machine.  `litex_tapeout.ip.asic_jtag.ASICJTAGTAP`
wraps LiteX's `JTAGTAPFSM` in a real TCK domain and adds the register behaviour the
state machine does not provide:

* Capture-IR loads the required `...01` pattern; the IR shift register and the
  active instruction are separate, so a Shift-IR value cannot select a DR or test
  mode before Update-IR.
* Update-IR commits the active instruction on the falling TCK edge.
* IDCODE, BYPASS and the registered DRs are selected by the active instruction;
  unknown or unimplemented instructions fall back to BYPASS.  Capture/shift/
  update are qualified per selected DR at the router boundary, so scanning one
  register cannot alter another register or give an unselected endpoint side
  effects.
* `trst_n` is mandatory in this first ASIC TAP revision: a TRST-less power-up
  sequence has not been proven against the ASIC register initialization rules.
  In the standalone TAP, TRST is an asynchronous reset synchronised into both
  the rising and falling TCK domains.  In the nested `add_asic_jtagbone()` mode,
  the falling domain still resets from TRST, but the shared rising domain uses
  the PHY's system reset; asynchronous TRST reset of the shared TAP state is an
  open item.

`ASICJTAGEndpoint` presents the same `tck/tdi/tdo/reset/capture/shift/update` view
that `JTAGPHY` receives from an FPGA BSCAN primitive.  `add_asic_jtagbone()` is
the SoC-side opt-in adapter; it does not guess an FPGA device or inspect
`platform.jtag_support`.

### 23.6 Multi-bit request CDC: hold, handshake, then apply

A raw 2FF on `mode`/`analog_select` is not a CDC.  The request is a multi-bit command;
the receiver can see a mixture of old and new fields for one or more cycles.  The
transport should use one of these, in order of preference:

1. **Async FIFO / `stream.ClockDomainCrossing`**: pack `TestRequest` into one 16-bit word,
   push it from `cd_jtag` when `UPDATE_DR` fires, and pop it in `sys`.  The FIFO's
   Gray-coded pointers make the word stable before the receiver sees `valid`.  Backpressure
   gives the host a defined “controller busy” answer.
2. **Toggle + acknowledged payload**: the JTAG side holds a payload register; `UPDATE_DR`
   toggles `req_toggle` only when the previous transaction is acknowledged.  The sys side
   2FFs the toggle, waits two sys clocks, samples the held payload, applies it, then
   toggles `ack_toggle` back.  The JTAG side must not update the payload until `ack` is
   seen.  A second `UPDATE_DR` while busy is rejected, not allowed to overwrite the first.

In both cases the sys side must apply the request atomically: one `mode`, one owner, and
one `mbist_start` edge.  `TestModeController` already rejects conflicting fields; the CDC
must not create a transient that looks like a new `mbist_start` pulse or a mode change
while `run_active` is true.

The current `TestControlCDC` in `test_access.py` implements the second scheme for the
32-bit `TEST_CONTROL` register: `strobe` is accepted only while `busy` is low, the held
command word and one request toggle cross together, and `sys` applies the word only after
the synchronised request is stable.  `TestStatusCDC` uses the same stable-payload
acknowledge pattern in the reverse direction, one status snapshot at a time.

Status is the reverse direction: a `sys -> jtag` snapshot (or async FIFO) of
`TestStatus`, captured into a status DR.  Do not comb `TestStatus` directly into the
TCK-clocked shift register: MBIST status bits are sys-domain and can change while the
host shifts.

### 23.7 What is deliberately still open

* No `serial_loader` pin budget check yet; the pad count is in `ASICDftEndpoint.budget()`
  only for the DFT endpoint, not for the loader UART.
* The loader window is hard-coded to the 4096-byte SRAM in this SoC.  A platform with a
  different SRAM aperture must compute `loader_base/limit` from its `mem_map`, not reuse
  these constants.
* The scan chain shifts on the ATE-driven `sys_clk`; there is no on-chip scan clock
  switch or gate, so no clock-switching proof is required for first silicon.
* A real `ASICJTAGTAP` is implemented in `asic_jtag.py` and can be instantiated with
  `LITEX_TAPEOUT_WITH_ASIC_JTAG=1`; `TEST_CONTROL` and `MBIST_STATUS` are now bridged
  through request/ack CDC into `TestModeController`.  A host-side OpenOCD/protocol test
  is still open; the TAP alone is not manufacturing test access until the full test
  campaign exists.

## 24. ASIC JTAG TAP implementation status

This round adds `litex_tapeout/ip/asic_jtag.py` and `tests/test_asic_jtag.py`.
The module is deliberately separate from `test_access.py`'s policy controller:

| Layer | Owner | Status |
|---|---|---|
| Pad PHY | IHP/PDK adapter | not implemented; TDO/TDO_OE are explicit pads |
| TAP | `ASICJTAGTAP` + `JTAGTAPFSM` | implemented in RTL |
| IR/DR router | single opcode registry + `dr_tdo` mux | implemented; TEST_CONTROL/TEST_STATUS wired, unimplemented opcodes BYPASS |
| Stream PHY | LiteX `JTAGPHY` | endpoint adapter exists; opt-in SoC wiring implemented |
| Wishbone bridge | LiteX `UARTBone` | `add_asic_jtagbone()` and opt-in SoC wiring implemented |
| DFT policy | `TestModeController` | implemented; driven through TEST_CONTROL CDC |

### 24.1 Instruction map and register behaviour

The initial IR is 5 bits, with the map recorded in `asic_jtag.py`:
`0x00 EXTEST`, `0x01 IDCODE`, `0x02 LITEX_STREAM`, `0x03 TEST_CONTROL`,
`0x04 SAMPLE/PRELOAD`, `0x05 INTERNAL_SCAN`, `0x06 MBIST_CONTROL`,
`0x07 MBIST_STATUS`, `0x08 ANALOG_TEST`, `0x09 SCAN_CONFIG`, `0x13 TEST_CONTROL_STATUS`, `0x10 DTMCS`,
`0x11 DMI`, `0x1f BYPASS`.  The RISC-V DTM codes are reserved for future use;
this does **not** claim compliance with the RISC-V JTAG DTM specification.

IDCODE is parameterised with `make_idcode()`; the default is the test value `1`,
not an IHP or other vendor JEDEC ID.  EXTEST/SAMPLE currently select BYPASS because
there is no pad-level boundary-scan register; a real boundary path needs boundary
cells, direction/safe-state control and a BSDL file.

The router is the only opcode authority.  `register_dr(opcodes, endpoint, width)`
registers one data register under one or more aliases; every opcode has exactly
one owner and the same endpoint may have several opcodes (EXTEST and SAMPLE are
registered together when a boundary register is supplied).  `add_endpoint()`
delegates to the same registry and rejects built-in/reserved opcodes, out-of-range
opcodes and duplicate claims.  `MBIST_CONTROL`, `ANALOG_TEST`, `SCAN_CONFIG`,
`INTERNAL_SCAN`, `DTMCS` and `DMI` are intentionally not instantiated in this
revision: their opcodes resolve to BYPASS rather than exposing an unwired register.

### 24.2 Shift orientation and a real bug

The TAP exposed a bug in the existing `JtagDataRegister`: it shifted TDI into bit 0,
so a captured value left TDO as only its first bit followed by the newly entered
TDI (an IDCODE read returned `0x00000001`, not the captured IDCODE).  The register
now shifts TDI into the most-significant end (`shift_reg[1:] + tdi`), so the captured
LSB leaves first and a 32-bit IDCODE scan is correct.  `JtagInstructionRegister` and
`TapInstructionRegister` use the same orientation.  Existing JTAG router tests were
updated to the corrected values (`0xA5` shifted with TDI=1 becomes `0xD2`).

### 24.3 Clock domains and physical-design caveats

A standalone `ASICJTAGTAP` has two clock domains: `cd_jtag` (rising TCK) and
`cd_jtag_neg` (falling TCK).  The TAP creates the rising domain and binds its
reset to `trst_n`; the falling domain has its own reset synchroniser.  A
generated SoC has one `assign jtag_clk = jtag_tck;` and one
`assign jtag_neg_clk = (~jtag_tck);`, with no `jtag_tap_jtag_clk` or
`jtag_phy_jtag_clk`.

`add_asic_jtagbone()` requires `own_jtag_domain=True`; it creates the PHY with
`create_jtag_domain=False` and nests `UARTBone -> JTAGPHY` below the TAP.  The
local LiteX submodule needs the small `patches/litex-jtag-phy-create-domain.patch`
change for this keyword; without it the call fails rather than silently making
a second same-source domain.  The generated hierarchy is
`soc.jtag_tap.jtagbone.phy` (the old parent-PHY direction remains supported for
standalone use with `own_jtag_domain=False`).

`jtag_rst` is now driven by the TAP's `trst_n` through
`litex_tapeout_reset_sync`; `jtag_neg_rst` is the falling-edge synchroniser.
The PHY's system-side CDC reset is still visibly `sys_rst | jtag_rst`, so a
TRST assertion flushes the stream transport as well.  This is intentional for
the first revision: the host must re-synchronise after TRST.  The TAP FSM, IR,
active instruction and TDO state are in the TRST-reset domain; ordinary
`sync.jtag_neg` registers do not claim asynchronous reset by themselves.  TDO
and TDO_OE are therefore combinationally gated by `trst_n`, so a TRST assertion
with TCK stopped forces TDO low and output enable off.

The falling-edge domain is still emitted as a Migen domain whose clock is an
inverted TCK net, not a hand-written `always @(negedge tck)` block.  The
inverter is a real cell (`ClockInverter`), and the SDC deliberately does
**not** create a generated clock on its output:

* CTS runs `repair_clock_inverters`, which clones the inverter per sink and
  removes the original `jtag_neg_clk` net.  A generated clock bound to that
  net is left dangling; OpenSTA 2.7 then aborts with SIGSEGV inside
  `checkFanoutPreamble()` when TritonCTS characterises the clock tree.
* The falling edge is still timed: TCK is the only constrained clock, and
  clock propagation through the inverter covers the `cd_jtag_neg` flops.
  `tests/test_vexriscv_dft_soc.py` asserts that the SDC contains
  `create_clock -name tck ...` and does **not** contain
  `create_generated_clock -name jtag_neg`.

### 24.4 TEST_CONTROL and TEST_STATUS CDC

`TestControlCDC` carries the 32-bit `TEST_CONTROL` DR into the system-domain
`TestRequest`; `TestStatusCDC` carries the system-domain status word back into
the TCK domain.  Both use a request/acknowledge handshake with a stable
payload, not a per-bit 2FF on a changing bus:

* TCK Update-DR writes a held command word and toggles one request bit.  The
  CDC samples the stable `shift_value`, not `update_value`: `update_value` is
  registered on the same TCK edge as `update`, so sampling it would deliver
  the previous command.
* `sys` synchronises the request, captures the held word only after the
  synchroniser has settled, applies it, and toggles the acknowledge.
* A second command while `busy` is high is rejected; the previous payload is
  not overwritten.  The bit-16 cancel word is also rejected while busy; send
  it only after the ACK, when it is an ordinary teardown command.
* Status uses `status_current`, `status_inflight` and `inflight_valid`: a new
  snapshot starts only when the mailbox is idle, and a value changed during
  the transfer remains current for the next snapshot instead of competing with
  the pending bit.  The TCK-side `busy`, `rejected_sticky`, `link_ready`,
  `cancel_sticky` and the accepted payload sequence are mapped into the read-only
  `TEST_CONTROL_STATUS` data register (opcode `0x13`).
* Each side exports a link epoch (`link_ready` in TCK, `link_up` in SYS).  A
  SYS link loss clears the entire request and re-baselines the acknowledge to
  the current request toggle; a TCK reset drops `link_ready` and SYS clears the
  link.  This prevents a reset-induced toggle from being consumed as a new
  command.  A cancel is a command word with bit 16 set; it is rejected while
  busy and otherwise tears down the accepted request exactly like release.
  The full commit/query-only protocol is still open.

The read-only `TEST_CONTROL_STATUS` word is `{busy, rejected_sticky,
link_ready, cancel_sticky, command_sequence_hold[3:0],
last_accepted_sequence[3:0], 20'b0}` from bit 0 upward; it reports both
the TCK-submitted sequence and the SYS-accepted sequence, not the
system-domain status word.

The command map in `test_access.py` is the project's first transport map:
bit 0 test session, bit 1 release, bit 2 independent CPU hold, bit 3 scan
session, bit 4 MBIST plus one start pulse, bit 5 analog, bit 6 loader, bit 7
sticky clear, bit 13 ATE-controlled scan capture level, bit 16 cancel, bits 11:8
analog select, and bits 15, 14 and 12 reserved for scan target/bank.  With bit 3 set and bit 13
set, SCE and the chain shift enable are low while the capture request is an
ATE-controlled level; the tester supplies one complete scan clock pulse and
then drops bit 13.  This is not an IEEE-mandated register layout.

`TestModeController.cpu_hold_request` is separate from `test_mode`; bit 2 can
hold the CPU without claiming a scan or MBIST owner.  In the SoC, the pad request and the JTAG request are not combined field by field.  A registered `test_transport_owner` selects one complete `TestRequest`
(none, direct pad, or JTAG), holds it until the controller drains, and gives
JTAG priority if both transports assert a session in the same cycle.

The TAP router itself qualifies each endpoint's capture/shift/update with the
endpoint's select.  `JTAGPHY` also checks `sel`, but relying on that alone would
let a future MBIST/scan/analog endpoint execute when it is not selected.
Endpoint `reset` remains the TAP state reset only; it is not an MBIST abort
signal and must not cancel a March run already executing in another clock
domain.  MBIST abort/stop remains a `TEST_CONTROL`/policy action.

### 24.5 Still open

* `examples/gen_vexriscv_soc.py` accepts `LITEX_TAPEOUT_WITH_ASIC_JTAG=1`, adds
  `jtag` pads and calls `add_asic_jtagbone()`; the DFT SoC test builds and
  synthesises this variant.  TCK has a period constraint; `jtag_neg` has no
  generated clock (the inverter output net is removed by CTS, see §24.3 and
  §25.4).  TDI/TMS setup/hold, posedge-TCK to negedge-TDO, TDO-to-pad,
  instruction-latch-to-DR-select and the full TCK/sys/BIST four-mode STA are
  still not implemented.
* The LiteX `JTAGPHY` keyword change is carried as
  `patches/litex-jtag-phy-create-domain.patch`; a checkout with an unpatched
  submodule must apply it before `add_asic_jtagbone()` can reuse the TAP domain.
* The controller now holds an owner across a running March/loader/scan session,
  but the full quiesce/drain/restore state machine is still open.  In
  particular, loader in-flight frames are aborted by `flush`, not drained, and
  analog/scan restore ordering is not formalised.
* TDO/TDO_OE are gated by `trst_n`, but not every ordinary `sync.jtag_neg`
  register has an asynchronous reset.  A TRST-with-TCK-stopped test and a
  standard-cell netlist check for those registers are still required.
* `TEST_CONTROL`, `TEST_CONTROL_STATUS` and `MBIST_STATUS` now have working CDC paths.  The other
  project opcodes (`MBIST_CONTROL`, `ANALOG_TEST`, `SCAN_CONFIG`,
  `INTERNAL_SCAN`, `DTMCS`, `DMI`) are not instantiated; they resolve to BYPASS
  until a real protocol/policy exists.  The command map and the transport-status bit layout are first internal
  layouts, not IEEE or RISC-V register definitions.
* No multi-chain JTAG-to-parallel scan gearbox; the 4-chain plan remains a design
  target, not RTL.
* No TCK-stop test, TAP-state random test, Pause/Resume test or boundary-scan test in
  the repository.  The manual IDCODE bench is not a substitute for those.

## 25. Pad ring、chip wrapper 与 DFT 参数：一份 contract 生成三份产物

上一轮 `chip_top.v` / `pad_ring` / `chip_top.sdc` 是三份手写文件，描述同一批
pad cell，于是漂移：placement 里有 wrapper 没例化的 supply pad，SDC 把所有端口
都参考 SYS clock。现在三者都由 `flow/ihp130/vexriscv_chip/pad_contract.yaml`
生成（`litex_tapeout/flow/chip_contract.py` + `scripts/gen_chip_wrapper.py`），
`tests/test_chip_wrapper.py` 证明 checked-in 文件可复现。

### 25.1 `/tmp` 预检发现的三个硬 blocker

`scripts/check_pad_ring.py` 用真实 IO LEF（`sg13cmos5l_ioSite` = 1.0 × 180 µm、
所有 `IOPad*` = 80 × 180 µm、`PAD_EDGE_SPACING` = 140）复现 LibreLane
`pad_cfg.tcl` 的放置算术，并检查每个 IO cell 的四个 supply 引脚：

1. **几何**：`PAD_SOUTH` 原来 6 个 pad，corner spacing 97.5 µm 不是 1.0 µm site
   的整数倍，`pad_cfg.tcl` 会 `exit 1`。把 `mbist_start_pad` 从 south 移到
   north 后，south/north 各 5 个 pad，corner = 128.000 µm，四条边全部通过。
2. **supply 引脚**：`sg13cmos5l_IOPad{In,Out4mA,TriOut4mA}` 与
   `IOPad{Vdd,Vss,IOVdd,IOVss}` 都带 `vdd/vss/iovdd/iovss` 四个 inout 引脚，
   原来一个都没绑。`pad_cfg.tcl` 末尾用 `connect_by_abutment` 连 ring 信号，
   supply 引脚在网表里没有 net 就无从连接。现在 wrapper 显式绑定
   `VDD/VSS/IOVDD/IOVSS`。
3. **TDO 三态极性**：对 LEF + Verilog 核实
   `assign pad = (c2p_en) ? c2p : 1'bz`，`c2p_en` 高有效，现有
   `.c2p_en(sig_jtag_tdo_oe)` 正确。

`IOVDD/IOVSS` 故意不进 `VDD_NETS`/`GND_NETS`：core ring 不能短到 3.3 V IO 轨。
IO 轨怎么供电、怎么隔离、ESD clamp 怎么接，仍然没有经过真实 PnR + LVS。

### 25.2 `attr_translate` 让所有 `keep` / `async_reg` 静默消失

LiteX 的 Verilog writer 用 `attr_translate.get(name)` 解析字符串属性，**取不到
就静默丢弃**；`GenericToolchain` 声明了表却从不传给 `get_verilog`。结果是仓库里
每一处 `signal.attr.add("keep")` 和 `attr.add("async_reg")` 都没有进生成的
RTL。修法是在 `ASICPlatform.get_verilog()` 里 `kwargs.setdefault(
"attr_translate", ASIC_ATTR_TRANSLATE)`。修复前 `vexriscv.v` 里只有 2 处
`keep`（来自手写的 `litex_tapeout_reset_sync` 字符串），修复后 77 处。

这不是装饰性问题：它直接导致下面 25.3 和 25.4 两个约束失效。

### 25.3 `DFT_SCAN_ENABLE_PATTERN` 现在绑定 owner-qualified SCE

pad 上的 `scan_enable` 经 2-FF 同步后由 `TestModeController` 的 ownership FSM
门控，owner-qualified 网名是 `test_mode_scan_enable`。把它绑到 pad 信号等于允许
chain 在没有 scan owner 时移位。

实测：修复 25.2 之前，`test_mode_scan_enable` 在 yosys 综合 + `opt_clean -purge`
之后**完全消失**（`assign` 别名被删），`DFT_SCAN_ENABLE_PATTERN` 解析不到任何
东西；修复之后它在 mapped netlist 里存在。`dft_run.netlist_bindings()` 会对着
真正交给 Difetto 的网表复查这一点，`dft_run.contract()` 默认
`scan_enable_wire=OWNER_QUALIFIED_SCAN_ENABLE`，规则 DFT-015 记录绑的是哪一个。

`DFT_TOP_MODULE` 也进了 contract（规则 DFT-016），但**默认不发射**：chip flow
保持 `meta.flow: Chip`，scan insertion 只在 core 级（DifettoPNR）做，chip 消费
scan-inserted 的 core 网表，pad cell 上不做 scan——它们没有逻辑可扫。
`harden.py` 在拿不到 scan-inserted core 时直接拒绝运行 chip flow。

### 25.4 inverted-TCK generated clock 之前绑到了空网

`vexriscv.sdc` 里的
`create_generated_clock -name jtag_neg ... [get_nets {jtag_neg_clk}]`：综合把
反相器输出网改名后，这条约束解析不到对象，STA 只报 warning，TDO 输出路径等于
没有约束。给 `cd_jtag_neg.clk`（和 `cd_jtag.clk`）加 `keep` 之后网名活下来了。

新增 `litex_tapeout/flow/sdc_bindings.py`：把 SDC 里每个 `get_ports/nets/pins/
clocks/cells` 引用对着网表解析，绑不到东西就报出来。
`tests/test_sdc_bindings.py` 里有一个用旧网表（`synth2`）和修好的网表
（`synth3`）对照的用例，前者报出问题、后者不报。

**最终修正（core_fp1）**：即使网名活下来，这条 generated clock 也不能留。
CTS 的 `repair_clock_inverters` 会把 `jtag_neg_clk` 上的反相器按 sink 克隆并
删除原网，于是 generated clock 成为悬空对象；OpenSTA 2.7 在
`sta::Sta::checkFanoutPreamble()`（由 `TritonCTS::setupCharacterization`
调用）直接 SIGSEGV。根因用 stage-34 ODB 分开验证过：只约束单时钟能过，带
`jtag_neg` generated clock 必崩；手工执行 `repair_clock_inverters` 后该网从
DB 消失。因此 `asic_jtag.py` 改为用真实 `ClockInverter` 单元驱动
`cd_jtag_neg.clk`，`build/asic.py` 不再发射 `jtag_neg` generated clock，只保留
`create_clock -name tck`。`tests/test_vexriscv_dft_soc.py` 守住这两点。

### 25.5 本轮 `/tmp` 实验实际跑到了哪一步

**更正**：上一版写的是"本机没有 `nix` / `nix-shell` / `openroad` / `librelane`"，
这是错的。`nix` 在 `/nix/var/nix/profiles/default/bin`（不在默认 PATH 里，需要
`export PATH=/nix/var/nix/profiles/default/bin:$HOME/.nix-profile/bin:$PATH`），
`nix-shell /opt/librelane --run '<cmd>'` 给出 `openroad`、`yosys` 0.62、
OpenSTA **2.7.0**、`klayout`、`magic`、`netgen` 和 `librelane` **v3.0.17**
（与 `deps/librelane` 的 tag 一致）。**真实 LibreLane PnR 已经跑起来了。**

第一阶段（无 nix 的那部分）做的仍然成立：

* yosys 0.52 把 DFT SoC 综合到 IHP stdcell（typ_1p20V_25C）：15 975 cells、
  3 465 个 `dfrbpq_1`、2 个 SRAM macro，chip area 297 703 µm²。
* `chip_top.v` + 真实 IO 库 + 真实 stdcell liberty + mapped core 一起
  `hierarchy -top chip_top -check`：零错误零警告；四个 supply pad cell
  （`IOPadVdd/Vss/IOVdd/IOVss`）在 elaborated netlist 里确实带着四个 supply 连接。
* 生成的 `chip_top.sdc` 对着这份 chip 网表：`get_pins {clk_pad/p2c}` 等四个时钟
  引脚、16 个端口、4 个 clock 全部解析成功。

真实 PnR 第一次运行（`/tmp/pnr_real`，run-tag `core_exp`）暴露了两个此前没被
任何测试覆盖的硬 blocker：

1. **`Checker.YosysSynthChecks` 报 50 个 `used but has no driver` 并退出。**
   `DifettoPNR` 继承 `Classic`，所以 DFT flow 会在同一个 step 上死掉。这是真实
   RTL 缺口，不是环境问题。50 条的归类与修法见 §25.7。
2. **`read_sdc` 在 `vexriscv.sdc` 第 7 行中止。** OpenSTA 2.7.0 没有
   `set_max_delay -datapath_only`（它有 `-ignore_clock_latency`），也完全没有
   `set_bus_skew`。未知 keyword 不是 warning：step 以 "unexpected error" 失败，
   LibreLane 直接 `will now quit`。修法见 §25.8。

### 25.6 仍然 open

* 真实 LibreLane PnR 还没有跑完（floorplan/place/CTS/route 的结果见 §25.9），
  mapped-netlist 多模式 STA、LEC/formal、ATPG/PPA、at-speed capture 全都没跑。
* bundled-data skew **没有约束**。OpenSTA 没有 `set_bus_skew`，本 flow 把预算写成
  SDC 注释并明确标注 "NOT CHECKED"；需要支持 `set_bus_skew` 的 signoff 工具才能
  真正闭合。
* pad ring 供电架构（core ring 连哪些 pad、IO 轨隔离、ESD clamp、bond map、
  package、pad LVS）没有经过验证。
* 独立 scan clock 路径已删除（ATE 直接驱动 `sys_clk`），因此 `sg13cmos5l_slgcp_1`
  的 `dont_touch` 保留和 clock mux 切换不再是首版阻塞项。
* ICG 电源修订（§23.4）已插入并在 DFT/sim 上验证，**时序已闭合**（round 3：
  三角 setup +1.547 / +1.020 / +0.047、hold +0.125 / +0.190 / +0.298，TNS 全 0，
  DRC 0，全链 shift 3 552 cell / 0 mismatch）。闭合靠两条流程修复而不是改 RTL：
  design-wide `set_max_transition 0.500` 写进生成的 SDC（Liberty 把
  `max_transition` 写成自己 delay 表的最后一个 index，等于不设限），以及打开
  post-GRT design repair。TCK 唤醒同步器的 hold 例外写成 clock-pair
  `set_false_path -hold`（mapped 之后仍成立的最窄形式）。数字与三轮过程见
  `docs/ppa_progress.md` §4.4/§4.5。此外 event/SCE 的时钟门控检查仍未显式约束：
  本 flow 依靠 Liberty 的 `clock_gating_integrated_cell` 语义，未额外写
  `set_clock_gating_check`。
* 真实 TDI/TMS 端到端 TAP fixture 仍缺；status epoch 的 "TRST 后强制重发" 仍缺
  时钟停止 / 任意相位 / 任意事务阶段独立 reset 的测试。
* session owner 与 operation owner 的分离仍未建模（现在靠 `request.mode` 变化
  触发 DRAIN）。
* `MBIST_CONTROL` / `ANALOG_TEST` / `SCAN_CONFIG` / `INTERNAL_SCAN` / `DTMCS` /
  `DMI` 仍未实例化，resolve 到 BYPASS。

### 25.7 50 个 undriven wire：真实 PnR 暴露的 RTL 缺口

LibreLane 的 `Checker.YosysSynthChecks` 读 `pre_synth_chk.rpt`，把每一条
`used but has no driver` 算成 error 并 `will now quit`。第一次真实 PnR 在
`Classic - Stage 8/80` 就被 50 条打断。`DifettoPNR` 继承 `Classic`，所以 DFT
flow 会在同一个 step 上死掉——这不是环境问题。

| 数量 | 网 | 根因 | 修法 |
|---|---|---|---|
| 32 | `test_control_jtagdataregister[31:0]` | `JtagDataRegister` 的 `capture_value` 默认是 `Signal(width)`，`TEST_CONTROL` 从来没驱动它 | `ASICJTAGTAP` 显式 `capture_value.eq(0)`：这是只写命令寄存器，Capture-DR 返回 0 |
| 1 | `tapinstructionregister_update` | `TapInstructionRegister` 自己的 instruction latch 是死逻辑——TAP 在 Update-IR 的**下降沿**自己 commit `active_ir` | 新增 `latch_update=False`，`ASICJTAGTAP` 用它；死寄存器和未驱动端口一起消失 |
| 5 | `bone_wishbone_cti[2:0]`、`bone_wishbone_bte[1:0]` | `Stream2Wishbone` 只发 single classic transfer，不驱动可选的 `cti`/`bte` | `add_asic_jtagbone` 里 tie 到 `CTI_CLASSIC` / no-burst |
| 5 | `test_mode_loader_bus_cti/bte` | 同上，loader master | `WishboneStreamLoader` 里 tie |
| 3 | `test_mode_loader_reply_fifo_sink_first/last`、`_replace` | reply 是字节流不是包流；FIFO 的 `replace` 没有默认值 | `WishboneStreamLoader` 里 tie（`replace=0` = 满时 back-pressure，不丢 reply） |
| 2 | `phy_rx_cdc_sink_sink_first/last` | `stream.Endpoint.connect()` 不带可选 framing 信号，JTAGPHY 的 shift FSM 只驱动 valid/data | `add_asic_jtagbone` 里 tie |
| 1 | `phy_sink_first` | JTAGPHY 驱动 `sink.last` 但不驱动 `sink.first` | `add_asic_jtagbone` 里 tie |
| 1 | `dft_scan_out_0` | scan-insertion point： stitched chain 的最后一个 Q 才真正驱动它 | 见下 |

`dft_scan_out_0` 是唯一需要判断的一条。**常量 tie-off 是错的**：`opt_clean`
会在 insertion 之前把常量穿过 `scan_out = dft_scan_out_0` 这个 alias 折叠到 pad
上，pad 被硬连到 0，Difetto 的 `module.connect(sink, last)` 最后驱动的是一根没人
读的网（已用 yosys `connect -set` + `opt_clean -purge` 实测确认）。所以
`ASICDftEndpoint` 用一个 **sys-domain 的 parking 寄存器**读 0：`module.connect`
会覆盖 sink 上已有的连接，stitched chain 接管这个 driver，parking flop 变成一个
普通可扫描单元。

修完之后：`check` 在旧 RTL 上报 50 problems，在新 RTL 上报 0。
`tests/test_vexriscv_dft_soc.py::test_synthesis_has_no_undriven_wires` 是这条的
回归守卫——它跑的就是 LibreLane 那个 checker 的同一条 `check`。

### 25.8 SDC 必须是 OpenSTA 能读的东西

`read_sdc` 遇到未知 keyword 或未知命令不是 warning：OpenSTA 直接报
`Error 563 ... is not a known keyword or flag` / `invalid command name`，step 以
"unexpected error" 失败，LibreLane `will now quit`。第一次真实 PnR 在
`OpenROAD.CheckMacroInstances`（Stage 11）就这样死了。

OpenSTA 2.7.0 的实际能力（`help set_max_delay` 实测）：

* 有 `-ignore_clock_latency`，**没有** `-datapath_only`。
* **完全没有** `set_bus_skew`。

修法：

* `set_max_delay -datapath_only D` → `set_max_delay -ignore_clock_latency D`。
  这是 OpenSTA 的 data-path-only 形式。core（`litex_tapeout/build/asic.py`）和
  chip（`litex_tapeout/flow/chip_contract.py`）两个生成器都改了。
* `set_bus_skew` 不再作为约束发射。它被写成一条 SDC 注释，注明预算值并明说
  **NOT CHECKED**——不静默丢掉，也不编造一个 OpenSTA 不认识的替代约束。
  `add_bus_skew_constraint()` 的 API 保留，signoff 工具可以消费这个预算。

`tests/test_sdc_bindings.py` 里两个用例守住这条：一个断言 checked-in SDC 的
**可执行部分**不含这两个构造，一个用 `help` 核 OpenSTA 自己的命令表（不需要
design），如果将来 OpenSTA 长出 `set_bus_skew`，预算就能重新变成真约束。

### 25.9 真实 PnR 结果

对象：IHP SG13CMOS5L、LibreLane 3.0.14、OpenROAD 26Q3，带 DFT
（TestModeController / JTAG TAP / BIST 端口 / scan clock）的 VexRiscv，
两个 `RM_IHPSG13_1P_1024x32_c2_bm_bist` macro（`MX` 并排）。

最终 signoff（`core_eco`，post-route ECO 后；细节见 `/tmp/pnr_real/REPORT.md`）：

| 项 | 结果 |
|---|---|
| setup WNS slow / typ / fast | **+0.066 / +0.744 / +1.134 ns** |
| setup TNS（全角） | **0**（0 violating endpoints） |
| hold WNS fast / typ / slow | **+0.100 / +0.194 / +0.302 ns** |
| KLayout DRC | **0** |
| 详细布线 violation | **0** |
| 天线 net / pin | **0 / 0**（215 个天线二极管） |
| IR drop worst | **0.602 mV（0.05%）** |
| power total | **14.605 mW** |
| stdcell / fill | **23,098 / 50,598** |
| utilization（含 macro） | **56.63%**（stdcell 42.65%） |

关键发现与修复：

1. **resizer 只优化 fast corner**。LibreLane 把
   `RSZ_CORNERS or STA_CORNERS` 按 `fast, slow, typ` 顺序
   `define_corners`，OpenSTA 当前 scene 是第一个（fast）；`repair_timing`
   没有 `-corner`，resizer 脚本也没有 `set_sta_cmd_corner`。原 run 的
   slow setup 因此是 **-4.505 ns / TNS -207.58**。修法是在 post-route
   ODB 上用 fresh RCX SPEF 做单角修复：slow 角
   `repair_design` + `repair_timing -setup`，fast 角
   `repair_timing -hold`，再重新 DPL/GRT/DRT。
2. **长 fanout 链**：liberty `default_max_fanout=8` 让 `repair_design`
   插入大量 `buf_1/buf_2`。最终最坏路径 `_30974_ → u_rom/A_BIST_MEN`
   的 fanout 缓冲是主要延迟；把 `fanout1949/fanout6144` 升到 `buf_16`
   后 arrival 从 1.93 降到 1.52 ns。
3. **宏 pin 的 slew 决定 setup**：`u_rom/A_BIST_WEN/MEN` 的 library setup
   在数据 slew 0.526 ns 时是 0.569 ns；在四个 BIST 控制 pin 端加
   `buf_4`（不用 `buf_16`，避免输入电容拖慢共享驱动）后降到 0.448 ns。
   最终 slow WNS 从 -0.079 转到 +0.066 ns。
4. **天线修复与 dont_touch**：CTS 把 clock net 标成 dont_touch，
   `repair_antennas` 在插二极管时会因 `ODB-0373` 中止。修复循环里临时
   清除 net 级 dont_touch、修完再恢复；clock net 也会获得天线二极管。
5. **残留 warning**：max slew 9/2/1、max cap 2/2/2、max fanout 16。
   LibreLane 3.0.14 的 max slew/cap checker 因 corner wildcard 不匹配
   只报 warning，不把它们计成 error；tapeout review 时应逐项 waiver。
   setup/hold checker 是硬门禁，均为 0。

范围缺口：本轮 PnR 的输入是 DFT-instrumented RTL，**没有**执行
Difetto.Chain 的 scan stitching；时序/DRC 不代表 scan-inserted 网表。
下一批需要先跑 scan insertion，再复用同一套 slow/fast ECO（ECO 脚本与
corner 无关）。

LVS/Magic DRC 未跑：与 `core_fp1` 相同，flow gating 跳过了
`Magic.DRC` / `Netgen.LVS` / `KLayout.XOR`，本轮物理验证只有 KLayout DRC。
tapeout 前必须用 `results/core_eco/gds/vexriscv.gds` +
`results/core_eco/nl/vexriscv.nl.v` 补跑 LVS，并把
`design__lvs_error__count=0` 写回签核记录。

### 25.10 Difetto.Chain 已跑通（2026-12-06）

在 `build/ihp130/dft_pnr_vsmshc5v` 的 fresh run（`vsmshc5v_chain3`）里，
`Difetto.Chain` 在 detailed placement 之后真正完成，输出网表与 chain 契约一致：

| 项 | 结果 |
|---|---|
| chain 数 | **1**（`no_mix`） |
| scan cell | **3405**，全部 `CLK=sys_clk` |
| chain 端点 | 首级 `SCD=scan_in`，末级 `Q=storage_dat1[2]` → `assign scan_out` |
| SCE | 3405/3405 为 `test_mode_scan_enable` |
| chain YAML | 3405 项，顺序与网表逐项 `Q → 下一级 SCD` 完全一致 |
| BSR / TCK / BIST cell | 0 个进入内部链 |

过程中修掉的两个结构性错误：

1. **per-wire `no_scan` 不够**。`splitnets` 和多比特/嵌套 test logic 会在综合
   后重命名，`(* no_scan *)` 只对直接的一比特寄存器可靠。新增
   `DFT_SCAN_EXCLUDE_CLOCKS`，由 `scan_replace` 按 cell 的 `CLK` 连接标记
   `no_scan`；当前排除 `bist_clk`、`jtag_tck`、`jtag_neg_clk`。
   这样功能链固定只含 `sys_clk` 域，测试通路仍由 JTAG/BIST 自己控制。
2. **boundary-scan 排除表用了不存在的端口名**。`DFT_BSCAN_EXCLUDE_IO` 只写了
   `serial_loader_rx/tx`，漏了 `serial_rx/tx` 和 `jtag_tdo_oe`，BoundaryScan
   因此生成 3 个独立 scan clock 域的 BSR，Chain 把它们规划成第二条链。端口名与
   `vexriscv.v` 对齐后 BSR 数为 0，链数收敛为 1。

本轮**保留 2.0 ns**（`CLOCK_PERIOD: 20`，`sys` 20 ns / `bist` 40 ns /
`tck` 100 ns），没有批准 2.5 ns。`Difetto.Chain` 之后的 CTS、route、全角 STA
尚未跑；完整 chip PnR 后仍需重新检查 scan chain 是否被 resynthesis 改变、
`keep`/`no_scan`/时钟控制 net 是否保留、CTS 与物理 reorder 是否改变测试结构，
以及 ATPG pattern 是否仍对应最终 netlist，不能继承 core-level 的 signoff 结论。

### 25.11 Scan clock 架构：ATE 直接驱动 SYS clock（2026-12-06）

3405 个 scan cell 的 `CLK` 全部是 `sys_clk`，因此首版选择**路线 1**：
ATE 在 shift/capture 期间直接接管 `sys_clk`，不引入独立 scan clock 的
glitch-free MUX。DFT 契约相应改为 `DFT_TEST_CLOCK_WIRE: sys_clk`；
`Difetto.Chain` 的 `Architecture.from_v1()` 不再硬编码 `shift_clock="scan_clk"`，
而是从该配置读取，避免 manifest 声称一个实际驱动不了内部链的时钟。

`scan_clk` pad 已删除（`ASICDftEndpoint` 端口、pad contract、wrapper、SDC 和排除列表
同步更新）；pad ring 现在只有 19 个信号 pad。scan 链的 shift clock、capture clock
和 DFT contract 都指向 `sys_clk`，手册里不再存在一个“可用但接不上内部链”的 scan
clock 接口。

验证：用备份 checkpoint 的 3405 项 chain YAML 顺序生成协议级测试平台，
`SCE=1` 时以 `sys_clk` 完成 3405 级 shift（全 0/全 1），`SCE=0` 时完成一次
capture，再 shift out 全部 3405 位，**PASS**。测试使用与
`sg13cmos5l_sdfrbpq_1` 功能一致的 behavioral model（库 timing model 依赖
`delayed_*`，Icarus 不支持 `$setuphold` 驱动这些 net）。harness 与 log 在
`build/ihp130/dft_pnr_vsmshc5v/checkpoints/chain_vsmshc5v_chain3_20261206/scan_shift/`。

当前 Chain checkpoint 已备份到
`build/ihp130/dft_pnr_vsmshc5v/checkpoints/chain_vsmshc5v_chain3_20261206/`
（含 step 39、最终 views、chain YAML、scan architecture、配置和 `SHA256SUMS`）。
该备份记录的是路由选择修正前的 `shift_clock: scan_clk` metadata；新的
`DFT_TEST_CLOCK_WIRE: sys_clk` 会在下一次 fresh Chain run 中生效。

P0 状态：scan_clk pad 已删除，fresh `dft_pnr_pfo3pksx` 的 06↔09 和
09↔topological-chain 两组 pre-CTS normal-mode LEC 已通过结构化检查（§25.13）；
SRAM macro boundary 的 bypass/collar 已改为 test-mode 选择版本并在 fresh
ScanReplace/Cut/Chain 上验证（§25.14、§25.15）。collar v2 的 ATPG 已重跑：
A_DOUT 不再影响任何 golden 输出，宏输入可由 observe 寄存器读出；569 个
test-access 非扫描 flop 由 `litex_tapeout.flow.test_access_idle` 在 ATPG 模型中
固定为 scan-test 空闲态，覆盖率为 83.90%，仍需在真实 PnR 链上重跑
`ValidateChain`/`DifettoTest` 后才能作为签核数字（§25.15）。CTS/route、
Functional/Shift/Capture/MBIST/JTAG 多模式 STA、最终版图 LVS，以及 PnR 后的
完整 SAT LEC 仍未完成。
grant→SRAM control gating 只在准静态 acquire/release 路径放宽到 2.5 ns；
timeout/emergency 异步关断单独做安全性验证，并把 SRAM 标记为 poisoned，
直到完成安全时钟恢复或重新初始化。

### 25.12 ATPG cutaway 假设审计（2026-12-06）

用旧的 2602-cell ATPG 探针（`build/ihp130/vexriscv/dft/`，当前 3405-cell
flow 尚未重跑 ATPG）逐项对照 cutaway 假设，结论是**内部链可执行，但宏边界
图样还不能认为可物理执行**：

| 检查项 | 证据 | 结论 |
|---|---|---|
| ATPG 是否假设 SRAM DOUT 可任意设置 | `5-cutaway.v` 把 `u_ram/A_DOUT`、`u_rom/A_DOUT` 各 32 位列为 primary input；1949 条图样中两者分别出现 1363 / 1349 个不同值，平均每条 20/64 位为 1 | **是**。片上 DOUT 由阵列内容决定，tester 不能 force；依赖这些位取值的图样不可执行 |
| SRAM 输入能否在 capture 时被观察 | cutaway 把 314 个 `u_ram/u_rom` 输入位列为 primary output；片上它们是内部宏引脚，不是 pad，也没有 capture flop 采样这些 net | **不能直接观察**。只有驱动它们的 flop 可被 scan out；宏引脚与 flop 之间的组合逻辑故障无法从 pad 观察 |
| 是否存在独立 BSR chain | 当前 chain manifest：1 条链、3405 cell、0 BSR / 0 TCK / 0 BIST scan cell；chained netlist 中 `difetto*bsr` 计数为 0 | **不存在**。ATPG 没有 pad 级 boundary-scan 观察/控制通路 |
| 宏边界图样能否通过实际 pad/JTAG 执行 | shift/capture 端点 `scan_in/scan_out`、`test_mode_scan_enable`、`sys_clk` 都是真实 pad；JTAG 的 `INTERNAL_SCAN` 目前解析为 BYPASS | **shift/capture 可执行，宏 DOUT 相关图样不可执行** |

因此旧 ATPG coverage（1949 条图样，99.25% / testable 99.99%）是在“宏输出可自由
驱动、宏输入可观察”的仿真假设下得到的，**不能**作为硅上制造测试闭环的证据。
MBIST 只覆盖宏内部；它不替代宏边界 ATPG。该结论针对 collar 之前的 2602-cell
探针；collar v2 在 fresh 3520-cell 链上的重跑结果见 §25.15。

两种可接受的收口方式（都需要在 scan_clk 删除后的 fresh netlist 上重跑
ScanReplace/Chain/ATPG）：

1. **加 macro bypass/collar**（已采用，见 §25.14）：在 `A_DOUT` 上加 scan 可见的
   bypass 寄存器，并把宏输入边界纳入可观察的 capture 点；ATPG 图样才能在 tester
   上复现。
2. **约束 ATPG**：把 DOUT 当作不可控/固定值，宏输入不声明为观察点；接受并
   记录覆盖率损失，宏邻近逻辑改用功能测试/MBIST 辅助覆盖。

旧 `vsmshc5v_chain3` 3405-cell checkpoint（以及本节引用的 2602-cell 探针）都带
`scan_clk` 端口，是 scan_clk 删除和 collar 之前的网表；这些结论不能沿用到
`dft_pnr_pfo3pksx`。

### 25.13 Pre-CTS normal-mode LEC（2026-12-06）

对 fresh `dft_pnr_pfo3pksx` 的两组网表做正常模式等价检查（collar v2）：

| 组 | Gold | Gate |
|---|---|---|
| 1 | `06-difetto-synthesis/vexriscv.nl.v`（DFT-free mapped） | `09-difetto-scanreplace/vexriscv.nl.v`（scan-replaced） |
| 2 | `09-difetto-scanreplace/vexriscv.nl.v` | `chain-nl-1796532000/01-difetto-topologicalchain/vexriscv.nl.v`（pre-CTS chain） |

约束：

* 所有 `sg13cmos5l_sdfrbpq_1` 的 `SCE` 强制为 0（09 中未连接的 `SCE/SCD` 补 0，
  chain 中 `test_mode_scan_enable` 换为 0）；因此 SCD/链序不参与正常模式等价。
* 功能 `RESET_B`/复位网络保留；`scan_out` 是测试专用输出，09 中为常数 0、chain 中
  接链尾 Q，作为测试输出排除，不作功能比较。
* SRAM 宏在两侧使用同一 blackbox 语义：`u_ram/u_rom` 的 `A_DOUT` 固定为相同值，
  宏的其余引脚逐位比较；等价性不依赖阵列内容。
* 单元功能取自 IHP Liberty；比较时把 `buf_1/buf_2/buf_4` 按 `X=A` 归一化，
  `tiehi/tielo` 按常数归一化，再逐单元比较。

结果：

| 项 | 06 vs 09 | 09 vs chain |
|---|---|---|
| 单元数 | 22 742 vs 22 742 | 22 742 vs 22 742 |
| 非 buffer/tie 单元差异 | **0** | **0** |
| 3 520 个 scan flop 的 `CLK/D/Q/RESET_B` 差异 | **0** | **0** |
| 宏边界引脚差异 | **0** | **0** |
| 功能输出驱动差异 | **0** | **0** |
| `scan_out` | 09 为 0 | 09=0，chain=链尾 `_32756_.Q`（测试输出，排除） |
| 结论 | **PASS** | **PASS**（唯一差异是链尾 Q 改名为 `scan_out`） |

TopologicalChain 只重新连接 SCD/SCE 并把链尾 Q 接到 `scan_out`；它没有像旧的
OpenROAD Chain 那样插入 fanout buffer，因此两组单元数相同。链尾 `_32756_` 的
`D/CLK/RESET_B/SCD` 一致，只有 Q 的 net 名从
`phy_rx_cdc_cdc_asyncfifo_dout[0]` 变为 `scan_out`；这是测试输出的合法别名。

说明：Yosys `equiv_make` 在这两个 20k+ 单元网表上产生 **82 633 个 `$equiv`
点**（82 318 组）；完整 `equiv_simple`/`equiv_induct` 扫描在本机 20 分钟内未完成，
因此本轮以“单元功能模型 + buffer/tie 归一化 + 宏边界逐位比较”的结构化 LEC
作为 pre-CTS 结论。它证明的是：在 SCE=0 下，ScanReplace 和 Chain 只改变了
scan flop 的 SCE/SCD 连接与 fanout/tie 结构，没有改变任何功能单元或宏边界连接。
最终 routed/ECO 网表仍必须用 `eqy` 或商业 LEC 做完整 SAT 证明；本轮结构化
检查不能替代那一步。

### 25.14 SRAM DFT collar v2（test-mode bypass + input observation）

`WishboneSRAM(dft=True)` 在宏和功能逻辑之间加一圈只用于测试的寄存器
（[ihp_sram.py](file:///grid/litex-tapeout/litex_tapeout/ip/ihp_sram.py)）：

* **DOUT bypass**：每个宏有 `dft_bypass_data[31:0]` 一个 scan 可见寄存器；读数据为
  `Mux(dft_test_mode, bypass_data, dout)`。测试模式下读通路只走 bypass 寄存器，
  不走宏的 `A_DOUT`。
* **选择信号必须是 test_mode pad**：`dft_test_mode` 直接接原始 `test_mode` pad，
  不是 scan flop。ATPG 会自由赋值 scan flop 的 Q；如果选择位是 flop，它可以被置 0
  并继续依赖不可控的 `A_DOUT`。Cut 阶段在 `DFT_BSCAN_EXCLUDE_IO` 中把 test-mode
  写成 `!test_mode`，`sdff_cut` 的 `!` 前缀把它 coerce 成 **1**（无前缀 coerce 成
  0），因此 cutaway 中旁路选择恒为 1；片上 ATE 在整个 scan 测试期间也保持
  `test_mode=1`。
* **Macro input observation**：`dft_observe` 在 `dft_test_mode=1` 时采样所有功能宏
  输入（`A_MEN/WEN/REN/ADDR/DIN/BM`）。它是 scan 链的一部分，ATPG 把这些引脚当
  primary output 比较时，tester 可以从链尾移位读出同样的值。`A_BIST_*` 属于 bist
  时钟域，用 sys_clk 采样会新增 CDC 路径，因此不放入观测寄存器；这部分由
  March/MBIST 覆盖。
* **观测位的实际数量是 51，不是 77+76=153**：`A_BM` 的 8 个 replicate 位在综合时被
  `opt_merge` 合并成每个 byte lane 1 个 flop，其余位是 buffer 副本；ROM 的
  `A_ADDR/A_DIN` 与 RAM 共用同一 net，观测 flop 也共享；ROM 的 `A_WEN/A_BM` 是常数
  0，不需要 flop。51 = RAM 49（MEN/WEN/REN + ADDR 10 + DIN 32 + BM 4 个 lane）+
  ROM 2（MEN/REN）。所有非恒定宏输入 net 都有对应的观测 flop，逐位支持集相等。
* **保持语义**：`dft_observe` 在 capture 时采样（`test_mode=1`，SCE=0）；shift 时
  SCE 覆盖功能 D，不影响链。`dft_bypass_data` 的加载条件是
  `dft_shift & ~dft_test_mode`：在 cutaway 中 `test_mode=1`，D=Q，capture 保持
  shift 装入的值；在综合中 `test_mode` 是普通 primary input，因此 yosys 不能把
  这个 hold 寄存器折叠成常数。
* **避免 ROM/RAM 合并**：两个 bypass_data 的 D 使用各自 Wishbone 的
  `dat_w/cyc`（`dat_w ^ {32{cyc}}`），`opt_merge` 不会把一个 32-bit 寄存器共享给
  两个宏；fresh 网表中 RAM/ROM 各有 32 个 SDFF。
* **正常模式不变**：`test_mode=0` 时读通路仍是 `A_DOUT`，观测寄存器保持；
  LEC 约束 SCE=0 时该寄存器按测试专用状态处理。

代价：64 个 bypass_data + 51 个 observation = **115 个新增 scan flop**，
全部进入 `sys_clk` 链；链长 3405 + 115 = **3520**。

### 25.15 Collar v2 的 fresh ScanReplace/Cut/Chain/ATPG 验证（2026-12-06）

Fresh run：`build/ihp130/dft_pnr_pfo3pksx/`（`--to Difetto.ScanReplace`，
steps 01–09），随后从 09 的 state 继续跑 `Difetto.Cut` 和
`Difetto.TopologicalChain`（`RUN_NL_CHAIN=true`，Yosys-only，无 OpenROAD）。

网表结果：

| 项 | 值 |
|---|---|
| 顶层端口 | 20，无 `scan_clk` |
| SDFF | 3 520 = 3 405 功能 + 64 bypass_data + 51 observe |
| 非扫描 DFRBPQ | 569 = 308 `jtag_tck` + 9 `jtag_neg_clk` + 184 `bist_clk` + 68 sys_clk test-access |
| Cut 宏边界 | RAM/ROM 各 9 组顶层 I/O（MEN/WEN/REN/ADDR/DIN/BM/DOUT/DLY/CLK）；BIST 引脚按 test class 排除 |
| Cut 中 `test_mode` | 常数为 **1**（`assign test_mode = 1'h1`） |
| TopologicalChain | 3 520 SDFF，SCE 全为 `test_mode_scan_enable`，SCD 全部串联；`chain.yml` 3 520 cell |
| 06↔09 LEC | **PASS**：22 742 vs 22 742 cell，0 差异 |
| 09↔chain LEC | **PASS**：唯一差异是链尾 `_32756_.Q` 改名为 `scan_out`（测试输出） |

ATPG（`nl2bench` + `quaigh atpg`，IHP `typ_1p20V_25C` liberty）：

* Cutaway BENCH：3 584 inputs / 3 678 outputs。
* Quaigh：**2 090 条图样**，检测 **58 376 / 69 582** stuck-at fault，
  **83.90% coverage**。
* **A_DOUT 已不再影响任何响应**：把 64 个 `u_ram/u_rom/A_DOUT` 从 BENCH 的 INPUT
  列表移除并固定为 0 后，用同一组 2 090 条图样重新 `quaigh sim`，
  golden 输出与原始 BENCH **逐位完全一致**。静态常量传播也确认没有任何 BENCH
  output 依赖 `A_DOUT`；读通路只依赖 bypass_data 的扫描 Q。
* **宏输入可观察**：154 个功能宏输入 pin 中，121 个都能找到一个 observe flop，
  其 golden 列与 pin 的 golden 列逐位相同。剩余 33 个是 ROM `A_WEN` 和
  `A_BM[31:0]`，它们在 cutaway 中是常数 0；宏被 bypass 时这些 pin 不参与功能，
  因此不需要观测 flop。
* 旧 `build/ihp130/vexriscv/dft/` 的 1949 条 / 99.25% 结果针对 collar 前、
  2602-cell 探针，已被本节结果取代。

**Test-access idle wrapper**：`nl2bench` 只支持组合单元，569 个 test-access
DFRBPQ 留在 Difetto cutaway 里会让它直接报错。flow 现在提供
`litex_tapeout.flow.test_access_idle`，在 Cut 之后把这些非扫描 flop 的 Q 固定为
scan-test 空闲值 0，同时保留模块接口和所有扫描 cut point：

```
python -m litex_tapeout.flow.test_access_idle \
  <run>/01-difetto-cut/vexriscv.cut_nl.v /tmp/atpg/cut_idle.v
nl2bench --output /tmp/atpg/cut_idle.bench --msb-first /tmp/atpg/cut_idle.v \
  --lib-file <sg13cmos5l_stdcell_typ_1p20V_25C.lib>
quaigh atpg --output /tmp/atpg/raw_tvs.txt /tmp/atpg/cut_idle.bench
```

该 wrapper 只改 ATPG 模型，不改片上网表；它对 569 个 flop 的假设是
JTAG TAP reset、MBIST off、loader/test FSM idle、CPU 不被 MBIST/loader hold。
因此 83.90% 是“test-access idle 模型”的数字，不是可直接签核的制造 ATPG
覆盖率。若后续 test-access 状态在 scan 期间不是全 0（例如 TAP 需要保持在
非 reset 指令），wrapper 需要按域提供 idle map；当前 IHP 设计的所有被排除
DFRBPQ 都是 reset-to-0，0 与 scan-test 启动时的 reset 状态一致。

要得到可签核覆盖率，仍需在真实 OpenROAD Chain 上跑 `ValidateChain` /
`DifettoTest`，并对 test-access 域的 idle 假设做功能仿真确认。把 ATPG 目标
限制到功能子模块（`DFT_TOP_MODULE` 或独立 wrapper）是备选方案，尚未采用。

### 25.16 Routed signoff：mbist_busy CDC 修复与 scoped CDC hold exception（2026-12-07）

RTL：`MbistCSR` 的 `busy` 是 bist 域电平，`test_mode.mbist_busy` 直接使用会把
bist→sys 的组合锥带进 CPU 越权判断。`litex_tapeout/ip/mbist.py` 现在导出
`run_active`（sys 侧握手：start 前置位，done/abort/timeout 清除），
`gen_vexriscv_soc.py` 的 `mbist_busy` 只用 `run_active`。旧 run 的 slow setup
-4.90 ns / 103 条路径，根因即此。

最终 routed run：`build/ihp130/dft_pnr_g1za48bc/runs/dft_pnr_g1za48bc-sta-1796654018`
（die 1300x1100，core 1.378 mm²，std-cell util 43.1%，26 878 个非 fill 实例，
总功耗 17.08 mW @ typ）。前一轮 DRT 0 违例、天线 0；本轮只重跑 STA，
ODB/GDS/网表/SPEF 均未改变。

| corner | hold WNS | hold vio | setup WNS | setup vio |
|---|---|---|---|---|
| nom_fast_1p32V_m40C | +0.0700 | 0 | +1.3095 | 0 |
| nom_typ_1p20V_25C | +0.1553 | 0 | +0.8713 | 0 |
| nom_slow_1p08V_125C | +0.2980 | 0 | +0.1235 | 0 |

KLayout DRC：0。

CDC hold exception：b2s 结果快照 `mbist_ram_mbist_first_fail_phase[0]` →
`mbist_ram_mbist_fail_csr[10]` 在 fast 角 -0.0804、typ -0.0231。该总线在
`run_done` 通过 2-FF 同步器后才被 sys CSR 采样，是整个 capture 窗口内的静态
bundled-data 快照；15 ns `set_max_delay -ignore_clock_latency` 保持有效，
只取消其跨时钟 hold 检查：

```tcl
set_false_path -hold -from [get_clocks {bist}] -to [get_clocks {sys}] \
  -through [get_pins -of_objects [get_nets {
    mbist_ram_mbist_errors[*] ... mbist_ram_mbist_failed
    mbist_rom_mbist_failed}]]
```

范围限定在 **10 个 bist 域源 net pattern**（ram/rom 的 errors、
fail_bits_latched、first_fail_addr、first_fail_phase 八条总线，以及 `failed`
源位）。`timeout_count` / `timeout_release_count` 属于 sys 域，已从 exception
移除；`failed` 源位纳入 CDC contract。同步器输入、sys↔sys 同步路径和 SRAM
正常时序均未屏蔽。

`set_bus_skew` 在 OpenSTA 中不形成检查（最终 SDC 也没有该命令）；按 b2s max
路径 slack 展布实测：135 条路径，13.60–14.61 ns，**spread 1.01 ns < 2 ns**。
SYS→BIST 2.5 ns 是 clock-to-clock 全域预算：除 6 条 grant→`A_BIST_{MEN,WEN,REN}`
路径外，还覆盖 sys→bist 的 start/abort/req 握手 flop；所有路径均为准静态控制，
最差 slack +1.31 ns。该范围比最初“grant 专用”描述宽，已在 signoff 报告中
明确记录，本轮不改物理布局。

SDC generator 新增 `add_hold_through_false_path_constraint()`
（`litex_tapeout/build/asic.py`），generator 在 `examples/gen_vexriscv_soc.py`
里声明该 exception；`tests/test_vexriscv_dft_soc.py` 断言它是 scoped 的，
不是整对时钟的 false path。

证据：`final/metrics.json`（timing/DRC/power）、`final/sdc/vexriscv.sdc`、
`final/nl/vexriscv.nl.v`（3 520 个扫描 flop）、`final/chain_yml/`、
`final/gds/vexriscv.gds`。

`test_access_idle.py` 目前仍按 cell type 把 `sg13cmos5l_dfrbpq_1` 的 Q 固定为 0；
reset state 不等于 scan-test operational state，68 个未扫描 sys-domain
test-access FF 在 shift/capture 的状态需要 instance × phase 的
`test_access_state_map.json`（entry/shift/capture/exit）来证明，而不是仅凭
reset-to-zero。83.90% 是该 idle 模型下的 coverage，不是制造签核覆盖率。

本轮已完成 PnR/ECO/final STA，物理 Core 冻结。剩余 LVS、final routed LEC、
idle-map/ATPG replay、multi-mode STA 以及 pad ring/chip PnR 见
[signoff_report.md](signoff_report.md) §10；不再为这些项做无必要 ECO。
