# EvidenceRecord 设计（基于 C/D 完成后的仿真闭环）

本文是设计，不是已经实现的迁移。它先说明现有 `EvidenceRecord` 的缺口，
这些缺口是在把 C1/C2/C3 与 LiteX 仿真模块接通之后才暴露出来的；然后给出目标
schema、派生规则、生产者映射和测试计划。

## 1. 现状

```python
# litex_tapeout/ip/macro.py
@dataclass(frozen=True)
class EvidenceRecord:
    id: str
    status: str          # measured | passed | failed | blocked | unverified
    scope: str
    summary: str
    artifact_view: str | None = None
    expected: dict = {}
    observed: dict = {}
```

使用面很窄：`MacroDefinition.evidence` 持有记录元组，`EvidenceRecord(**record)`
从 JSON 反序列化。也就是说，任何新增字段都必须有默认值，否则已有的 macro
YAML 立刻失效。

## 2. D 之后暴露的四个事实

这四条直接决定 schema，不能当作风格问题处理。

1. **一次运行产生的是一个文件集合，不是一条结论。**
   `contract.json`、`analog_top.spice`、`bridge.jsonl`、`response.txt` 互为输入。
   把 `passed` 记在某个文件上而不记录这组输入的摘要时，文件被重新生成、被别的
   contract 覆盖、被旧响应文件替换，记录都看不出来。
2. **"跑完了"是可检查的状态。**
   `litex_bridge.read_trace()` 已经拒绝没有 `summary` 记录的 trace：中途崩溃的
   运行会留下看起来完整的事件流。所以"运行闭环"必须由产物本身证明，而不是由
   调用者声明。
3. **环境噪声与真实错误必须分开，且噪声要留存。**
   `NgSpice.environment_errors` 记录 spinit 里找不到 PDK `.osdi` 的噪声，
   deck 之后的错误才让 `run()` 失败。如果 record 只写"通过"，那么"在一个
   加载不了器件模型的 ngspice 里通过"这件事就永久不可见。
4. **结论是迭代收敛的属性，不是单次运行的属性。**
   C2 的语义是：RTL 运行 → bridge trace → island 求解 → response → 下一次 RTL
   运行，收敛判据要看两次迭代之间边界波形的差。单次运行"通过"不构成 C2 证据。

## 3. 现有字段的缺口

| 缺口 | 后果 | 本轮哪个产物暴露了它 |
|---|---|---|
| `status` 由调用者断言 | 和 SRAM regression 里 `tests == 0 也 PASS` 是同一类错误 | `tests/test_sram_functional.py` 的 P0 修复 |
| 没有输入内容摘要 | 证据会"过期"而不自知 | `verify/boundary.py` + `spef_spice.lower()` 已产出 SPEF 的 sha256，却没地方落 |
| 没有 fidelity / coupling 坐标 | `F0+C0` 的结果会被当成 `F3+C2` 引用 | `ip/simulation.py` 的 F0–F4 × C0–C4 |
| 没有环境（求解器版本、corner、seed） | 不可复现，也无法解释"为什么这次过了" | `sim/ngspice.py` 只暴露了 `library` 路径 |
| `expected`/`observed` 无单位、无容差 | 1.19 V 对 1.2 V 是过还是不过取决于读者 | `sim/replay.py` 的 measurements |
| 数字侧与模拟侧没有共同键 | 无法证明"这次 RTL 运行"和"这次 SPICE 运行"属于同一次验证 | `analog_bridge` 的 contract/trace/response |
| 没有 supersede 链 | 失败记录可以被后一条"通过"悄悄替代 | 无 |

## 4. 目标 schema

保留类型名 `EvidenceRecord`（避免两套 registry），新增字段全部有默认值。

```python
@dataclass(frozen=True)
class Artifact:
    role: str                 # netlist | pex | spef | contract | trace | response
                              # | vcd | log | firmware | spice | lef | gds | liberty
    path: str
    sha256: str
    bytes: int | None = None
    view: str | None = None    # 复用 CANONICAL_VIEWS；SIM 产物用 None

@dataclass(frozen=True)
class Claim:
    name: str                  # "vref.regulation"
    quantity: str              # "v(vref)@27C"
    observed: float
    expected: float
    tolerance: float
    limit: str = "abs"         # abs | rel
    unit: str = "V"
    requires_fidelity: str = "F3"
    requires_coupling: str = "C0"

@dataclass(frozen=True)
class Simulator:
    name: str                  # ngspice | verilator | iverilog
    version: str
    library: str | None = None
    backend: str | None = None # ams_tick 等

@dataclass(frozen=True)
class EvidenceRecord:
    id: str
    scope: str
    summary: str
    status: str = "unverified"          # 只作为派生结果的缓存字段
    artifact_view: str | None = None
    inputs: tuple[Artifact, ...] = ()
    outputs: tuple[Artifact, ...] = ()
    claims: tuple[Claim, ...] = ()
    fidelity: str | None = None
    coupling: str | None = None
    simulator: Simulator | None = None
    conditions: dict = {}               # corner / temperature_c / seed / pdk version
    expected: dict = {}
    observed: dict = {}
    iterations: int | None = None        # C2：收敛所需迭代数
    supersedes: str | None = None
    created: str = ""                    # ISO 8601 UTC
```

`status` 仍然存在，但它变成派生结果的缓存：`derive_status(record, verifier)`
重新算一遍，不一致时以派生值为准并把记录降级为 `unverified`。

## 5. 派生规则（这是设计的主体）

`derive_status()` 按顺序检查，第一个命中的规则决定状态：

| # | 不变量 | 命中后状态 | 说明 |
|---|---|---|---|
| I1 | 每个 `inputs` 的 sha256 与磁盘实际内容一致 | `blocked:stale-input` | 用内容寻址，而不是信任记录 |
| I2 | 所有 `outputs` 存在且可读；bridge trace 有 `summary` | `blocked:run-not-closed` | 复用 `litex_bridge.read_trace()` 的判据 |
| I3 | `simulator` 与实际驱动它的库一致（版本字符串来自 `ngSpice` 会话） | `blocked:environment-mismatch` | 防止"在另一台机器上过的"被当成本次证据 |
| I4 | 记录里显式保存了 `environment_errors`；deck/solver 错误为空 | `failed:solver-error` | 噪声保留但不致命，真实错误直接失败 |
| I5 | 每个 `Claim.requires_fidelity/coupling` ≤ 记录自身等级 | `blocked:insufficient-fidelity` | 低等级证据不能支撑高等级主张 |
| I6 | 所有 claim 满足容差 | `passed` | 缺任一 claim 的观测 → 不是 passed |
| I7 | 任一 claim 越界 | `failed` | 一旦 failed 不会被后续 measured 覆盖，只能新增 superseding 记录 |
| — | 以上都无法判定（缺 claim、缺对照） | `unverified` | 默认值，永远不等于通过 |

补充约束：

- `claims` 为空时，`passed` 不可达（只能 `measured`）。这与 C1 的性质一致：
  `replay` 只测量、不判定反馈。
- `coupling="C2"` 时必须给出 `iterations` 且 `converged=True`，否则 I2 失败。
  `cosim` 的 `CosimConvergenceError` 直接映射为 `failed:zero-delay`。
- `fidelity="F4"` 必须带 `pex` 角色的人工输入摘要，否则 `blocked`。

## 6. 生产者映射（谁写哪些字段）

| 生产者 | 写入 |
|---|---|
| `verify/spef_spice.lower()` | `inputs`(spef, sha256 已有) + `outputs`(spice) + `conditions["units"]` |
| `sim/ngspice.NgSpice.run()` | `simulator`(name/version/library) + `environment_errors` + `outputs`(log) |
| `sim/replay.replay()` | `inputs`(deck, trace) + `outputs`(展开后的 deck, measurements) + `claims`(带容差) + `fidelity=F3, coupling=C1` |
| `sim/cosim.run()` | `coupling=C2/C3` + `iterations`(refinements 汇总) + `converged` + 段数 + 是否触发 zero-delay 拒绝 |
| `litex_bridge.read_trace()` | `inputs`(trace) + I2 的"运行闭环"证据；`response.txt` 进 `outputs` |
| `flow/analog_erc.py` | `expected`/`observed` 用规则表 key（ANA-PWR-001 等），`fidelity=None` |
| `ip/steps.py` | `artifact_view` 填 `CANONICAL_VIEWS` 之一；`outputs` 填该 view 的文件 |

`analog_bridge` 的 `contract.json` 必须进 `inputs`：两次不同 contract 的运行
在记录层面必须可区分，否则 D 的 join 键就失效了。

## 7. 序列化与存储

- 一条记录一个 JSON 对象；一次验证场景写成 JSONL 加一个 `bundle.json`
  （共享的 inputs、环境、命令行、git commit）。
- `EvidenceBundle` 保存 `digest = sha256(sorted(inputs.sha256))`，用来判断两次
  运行是否共享同一组输入：共享则可以直接比较结论，不共享则必须说明差异。
- 记录只允许追加。`supersedes` 指向被替代的 `id`，被替代记录保留。

## 8. 兼容与迁移

1. 新字段全部有默认值，`EvidenceRecord(**record)` 继续可用（macro YAML 不用改）。
2. 现有 `status="passed"` 的旧记录在读取时标 `unverified:legacy-asserted`，
   除非对应 runner 提供 claim。默认不提升旧记录为通过。
3. 新增字段 `unsafe_status` 只用于迁移期显式豁免，累计出现次数作为 TODO 指标。

## 9. 测试计划

| 测试 | 必须能 fail 的缺陷 |
|---|---|
| `claims` 少一项 → 不是 `passed` | "缺观测也算过" |
| 改写 input 文件一个字节 → `blocked:stale-input` | 过期证据复用 |
| 删除 trace 的 summary 行 → `blocked:run-not-closed` | 崩溃运行被当成完整 |
| `requires_fidelity="F4"` 但记录为 `F3` → `blocked` | 等级混用 |
| claim 越界 → `failed`，再追加一条通过的记录不覆盖前者 | 结论被静默替换 |
| 首次 `CosimConvergenceError` → `failed:zero-delay` 并保留段信息 | 零延迟反馈被忽略 |
| legacy 记录（只有 status）→ `unverified` | 旧 YAML 直接变通过 |

## 10. 明确不做

- 不是签名或不可否认的审计系统；`created` 只是本地时间戳。
- 不替代 LVS/DRC/STA 工具自身的结论，只记录并交叉引用。
- 不做远端存储或索引；由 CI 决定记录放在哪里。
- 不试图用 `EvidenceRecord` 表达器件模型的物理正确性（那份责任在 PDK/PEX）。
