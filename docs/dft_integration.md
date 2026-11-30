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

## 2. SRAM macro 与 `-macro`（2.3）

`sdff_cut` 有 `-macro`，但 `librelane_plugin_difetto` 没有把 instance 列表传下去。
契约里仍然生成 `DFT_MACRO_CUT_LIST`，并在 `blockers` 里写明"插件未传递"，所以
目前不会假装支持。要在插件侧补的改动（尚未做，属 submodule patch）：
把 `DFT_MACRO_CUT_LIST` 转成 `sdff_cut -macro <inst/port,...>`，并把 macro 的
functional pin 保留在 ATPG 网表外层。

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

## 6. MBIST（比 Scan 更容易先落地）

`RM_IHPSG13_1P_1024x32_c2_bm_bist` 已有 BIST 访问端口，`ihp_sram.py` 目前把
`A_BIST_*` 全接 0。BIST 端口 ≠ MBIST controller：还需要序列生成、结果比较、
错误记录。计划：

1. `ihp_sram.py`：把 `A_BIST_*` 提升为可选端口组（默认常量 0 保持现有行为）；
2. March C-（10N）先做，两个 1024×32 = **20,480** 次 word 级操作；
3. `autoMBIST` 生成 controller 与 March 序列，但 BIST 端口时序仍以 IHP 官方
   behavioral model 为准做 cocotb 校验（现有 `sim/sram` harness 可直接复用）。

## 7. Coverage 报告方式

不输出单一百分比。分别报告：eligible scan flop coverage、目标 fault 检测率、
testable fault coverage、excluded/aborted/undetected/untestable 数量、SRAM
fault-model coverage、analog specification coverage、pad/interconnect coverage。
`DftContract.report()` 目前只承载 `unproven` 规则与排除理由，等 ATPG/MBIST 结果
落地后再由 EvidenceRecord 汇总成该结构。
