# PPA 证据包

`docs/ppa_progress.md` 的数字来自这里。原始产物（ODB、SPEF、VCD、逐实例功耗表，约
15 GB）留在 `/var/tmp/litex_postfix_ppa_GNU7IVNg`，本目录只保留可复核的紧凑记录，
避免临时目录被清理后数字失去出处。round 2/3 的发现与对照见
`docs/ppa_progress.md` §4.4 与 §4.5。

| 文件 | 内容 |
|---|---|
| `ppa_baseline_report.md` | post-fix 基线的完整报告（面积/时序/功耗/IPC + 逐项限制） |
| `provenance.json` | 基线测量时的仓库/LiteX HEAD、工作树补丁与输入文件哈希 |
| `synthesis.json` | 基线 flat 诊断综合（pre-scan，不含 macro） |
| `physical.json` | 基线 fresh routed 数据库的分组面积/实例/FF |
| `timing.json` | 基线 post-route fresh RCX 三角 STA 指标与最差路径 |
| `performance.json` / `.csv` | 四个 CRC workload 的 raw RTL IPC/CPI 与门级回放交叉校验 |
| `reset_fixture.json` | 门级回放要求的复位期 JTAG/BIST 时钟记录 |
| `scan_check.json` | 基线全链 shift：3 520 cell / 0 mismatch |
| `activity_audit_selftest.json` | VCD 活动性归一化自检（标量/向量、X/Z、半开区间） |
| `synthesis_icg.json` | ICG flat 诊断综合与面积差 |
| `physical_icg.json` | ICG fresh routed 数据库的分组面积 |
| `timing_icg.json` | ICG post-route fresh RCX 三角 STA 与最差路径 |
| `scan_check_icg.json` | ICG 全链 shift（round 3 网表）：3 552 cell / 0 mismatch |
| `ppa_comparison.json` | 逐项 base → ICG 对比（面积/时序/功耗/gate replay） |
| `ppa_comparison_report.md` | 同一对比的表格版 |
| `ppa_comparison_mt05.json` | **同 QoR（0.5 ns transition + post-GRT repair）的 base → ICG 对比**：三角 setup/hold、分组最差路径、面积/实例/wirelength/DRC |
| `timing_icg_mt05d.json` / `physical_icg_mt05d.json` | round 3 ICG（`icg-route-mt05d`）的 post-route STA 与分组面积 |
| `timing_base_mt05.json` / `physical_base_mt05.json` | 同 QoR 基线（`base-route-mt05`）的同一口径记录 |
| `round2_summary.json` | round 2（只有 transition 限值、没有 post-GRT repair）的三角指标；该轮 ODB 已在授权后删除 |
| `power_mt05.json` | **同 QoR 网表的四 workload 功能功耗对比**（两个 Liberty 视图、逐组增量）；VCD 迹线用完即删，每 case 只留 activity JSON 与功耗报告 |
| `timing_resizer_experiment_mt05f.json` | 负结果记录：打开 post-GRT timing resizer 后的三角指标（hold 修好、慢角 setup −0.594 ns），以及否决理由 |

除本目录之外，`/var/tmp/litex_postfix_ppa_GNU7IVNg` 里还有 `ppa_baseline.json`
（聚合全量逐实例数据）、`functional_power_*.json`（每视图 2.7 MB）与
`routed_vcd*/*/activity.json`（逐 pin 活动性）。重生成命令见
`docs/ppa_progress.md` §6，脚本为 `run_physical_icg.py`、`collect_physical_icg.py`、
`scan_check_icg.py`、`replay_workloads.py`、`normalize_activity_icg.py`、
`run_power_icg.py`、`summarize_functional_power_icg.py`、`perf_icg.py`、
`compare_ppa.py`。
