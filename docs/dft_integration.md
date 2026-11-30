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

## 2. SRAM macro 与 `-macro`（2.3）——已 patch

`sdff_cut` 本来就有 `-macro <instance>`（可重复）和
`-exclude_io <instance>/<port>`（`!` 前缀表示拉高），缺的是 LibreLane wrapper
没有把 instance 列表传下去。patch 落在 `deps/difetto` 的两个文件，并作为
`patches/difetto-macro-cut-list.patch` 一起入库（`git submodule update` 之后需要
重新 `git -C deps/difetto apply ../../patches/difetto-macro-cut-list.patch`）：

| 文件 | 改动 |
|---|---|
| `scripts/pyosys/cut.py` | 从 config 的 `DFT_MACRO_CUT_LIST` 生成 `-macro <instance>`，与 `-exclude_io` 一起传给 `sdff_cut`；空 entry 直接报错，不静默 |
| `steps.py` | 声明 `Variable("DFT_MACRO_CUT_LIST", Optional[List[str]])` 与 `Variable("DFT_MACRO_TEST_PORTS", ...)` |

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
驱动同一个 `bist_harness`；在此之前 `DFT_MBIST` 只描述本仓库实际跑过的序列。

## 7. 两套 flow（DFT 关闭 / 开启），同一份生成源

不做两份 Classic flow 副本。`litex_tapeout/flow/variants.py` 从一份 DFT-free
base config 派生出两个变体：

| 文件 | 内容 |
| --- | --- |
| `config.yaml` | 现有 flow，不含任何 `DFT_*` key |
| `config.dft.yaml` | base + `difetto_config(contract)` + `DFT_MBIST` |

强制约束（都有测试）：base 里若已经有 `DFT_*` key 直接报错（避免两个真相源）；
开启变体必须给 `DftContract`，其 `DFT_BSCAN_EXCLUDE_IO` 就是 contract 的排除
列表，所以模拟/电源/参考 pin 无法通过手写列表进入 boundary scan reg；
两个变体除 DFT key 外完全一致；`DFT_MBIST` 的操作数直接来自 `march.py`，
配置和实际测试不会互相漂移。

顺带修掉一个分类错误：`EXCLUDED_ELECTRICAL` 原来写的是 `power`，而本仓库
`ip/macro.py::ELECTRICAL_TYPES` 用的是 `supply`。现在同时接受二者，并且
`analog*` 任意子类（`analog_output` 等）一律排除。

## 8. Coverage 报告方式

不输出单一百分比。分别报告：eligible scan flop coverage、目标 fault 检测率、
testable fault coverage、excluded/aborted/undetected/untestable 数量、SRAM
fault-model coverage、analog specification coverage、pad/interconnect coverage。
`DftContract.report()` 目前只承载 `unproven` 规则与排除理由，等 ATPG/MBIST 结果
落地后再由 EvidenceRecord 汇总成该结构。
