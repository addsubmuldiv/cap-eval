# CLI 命令参考、报告解读与跨运行对比

## 一、CLI 子命令一览

CapEval 提供评测、报告和日志分析命令。

| 命令 | 用途 | 常用示例 |
| --- | --- | --- |
| `cap-eval config` | 一次性管理模型、凭证、机器和镜像 Profile | `cap-eval config init` / `cap-eval config show` / `cap-eval config use local-codex` / `cap-eval config check` |
| `cap-eval auto` | 免写 YAML 直接评测 Skill / Workflow | `cap-eval auto --workflow review=./wf.py --tasks ./tasks --verifier ./verify.py` |
| `cap-eval check` | 预检配置、题库、凭证、机器、镜像与空闲卡 | `cap-eval check eval.yaml` / `cap-eval check eval.yaml --json` |
| `cap-eval run` | 创建或续跑评测，输出 Markdown 和 `report.json` | `cap-eval run eval.yaml -o runs/v1` |
| `cap-eval report` | 重出已有归档的报告，沿用已配置的报表 Agent | `cap-eval report runs/v1 --prices litellm -o runs/v1-repriced` |
| `cap-eval analyze-failures` | 用 Agent 分析最终失败的归档日志并刷新报告 | `cap-eval analyze-failures runs/v1 --image <image-id> --model <model-id>` |
| `cap-eval compare` | 跨多次归档按题配对比较候选，核对可比条件 | `cap-eval compare --arm raw=runs/base:raw-agent --arm wf=runs/new:workflow` |
| `cap-eval usage` | 解析单次试验的原生日志并可选估算费用 | `cap-eval usage claude-code out.jsonl --prices official` |
| `cap-eval freeze-prices` | 从本地 LiteLLM 价目文件提取指定模型并冻结快照 | `cap-eval freeze-prices catalog.json --model foo --as-of 2026-12-01 -o prices.json` |
| `cap-eval import` | 向 `--prepare-only` 创建的归档导入外部试验结果 | `cap-eval import runs/ext results.json` |
| `cap-eval judge` | 为 `pending` 试验录入人工验收结论与证据 | `cap-eval judge runs/v1 --task t1 --candidate wf --repeat 1 --verdict pass --evidence note.md` |

### `run` 与 `auto` 常用参数

- `-o, --output, --run-dir <dir>`：指定输出目录；重用同一目录时自动核对清单与文件摘要并续跑未完成试验。
- `--profile NAME`：覆盖软件默认或项目 Profile，`none` 禁止继承；`check` 同样支持。见 [软件配置](software-profiles.md)。
- `--only <candidate>`（可重复）：仅执行指定候选，常用于“基线已跑完，只补跑新版”。
- `--jobs <N>`：并发槽位数；单机默认 `1`，多机动态分卡默认等于可执行机器数。
- `--prepare-only`：只生成冻结清单 `manifest.json` 和输入快照，不执行试验。
- `--retry-infra`：修复环境问题后，仅重跑基础设施故障（`infra_error`）的试验，已有效验收的 `pass`/`fail` 结果保持不变。
- `auto` 专属参数：`--skill <dir>`、`--workflow NAME=PATH`、`--with-baseline`、`--tasks <dir>`、`--verifier <py>`、`--harness {auto,codex,claude-code}`、`--machine <addr>`、`--image <tag>`、`--trusted-local-subscription`。

### 单次评测怎么用（不用配 `compare`）

如果你只是想评测几个候选（例如用 `cap-eval init my-eval --template skill` 对比 Skill 和裸 Agent，或者顺便加个 Workflow），直接进入项目目录运行 `cap-eval check` 和 `cap-eval run` 即可（默认会读取当前目录的 `eval.yaml`）。

单次运行结束后，系统会自动在报告里把每个候选的**通过题数、有效验收次数、总 Token、总耗时**以及各项自定义指标并列展示出来，帮你一眼看清优劣和各自代价；报告本身不做“强行加权打总分”，也不需要你再额外跑一次 `compare`。

如果想在写 YAML 之前先用 `cap-eval auto` 试跑：
- 建议先加上 `--dry-run` 做一次免费预检，确认候选、题目和环境没问题再去掉它开跑；
- 加上 `--write-config eval.yaml` 可以把命令行参数导出成一份可编辑 YAML（不会覆盖已有文件）。在原项目目录导出时保留题目自动发现及 `task.yaml` 的继承；本机项目导出到其他目录时，会把当时的逐题配置展开到 `tasks.entries`，文件仍引用原始绝对路径，无需复制。Docker 或宿主适配器项目的挂载与控制文件依赖原项目根目录，请在原目录导出。跨目录导出用于新的评测，不保证与旧归档指纹相同；
- `auto` 与新版手写 YAML 默认继承同一个软件 Profile，没有全局文件时使用内置可信本机环境。显式 `--profile none` 可关闭继承。

### 预检（`check`）与实时进度

`cap-eval check eval.yaml` 不发起真实模型请求，也不自动拉取镜像，而是一次性汇总所有可发现的问题（缺失文件、验收入口放进工作区、缺少 API Key、镜像缺失或不一致、机器卡数不足等），发现错误时返回非零退出码。加 `--json` 可输出机器可读的诊断结构，便于接入 CI。

在交互终端运行 `cap-eval run` 时，stderr 会实时刷新当前完成数、通过/失败/故障/重试统计以及各机器和卡号上的执行阶段；当 stdout 被重定向时，stdout 依然只输出实际生成的报告路径。

---

## 二、运行归档目录结构

每次 `cap-eval run` 会在 `-o <run-dir>` 下生成完整、可复现的归档：

```text
runs/my-eval/
  manifest.json          # 冻结的计划、任务与候选摘要、镜像 ID、价格快照与 fingerprint
  report-latest.md       # 最新确定性评测概览
  report.md              # 首次 Markdown 评测报告历史快照
  report.json            # 完整的结构化评测报告
  execution-scope.json   # 记录本次归档实际选择了哪些候选（配合 --only）
  resource-wait.json     # （多机分卡）因等卡超时而暂缓的试验清单
  resource-leases.json   # （多机分卡）租约状态，用于断线恢复与残留容器清理
  inputs/                # 冻结的任务输入与控制文件快照
  trials/                # 逐题、逐候选、逐轮次的尝试日志、交付物、用量与验收证据
```

---

## 三、报告指标怎么看

**始终优先看 `report-latest.md`**，它永远指向最新一版报告。每次重新生成报告时，旧的 Markdown 报告会保留（按 `report.md`、`report-2.md`、`report-3.md`……顺延编号）。如果只想更新机器可读的 `report.json` 而不重绘 Markdown，加上 `--offline` 即可。

### 可选：让 Agent 写报告与分析失败日志

- **配置 `report_agent` 自动排版**：如果项目里配置了 `report_agent`，Markdown 报告会自动展开每一题每一轮的详细指标、耗时、用量、费用以及失败原因（若最终通过，失败原因显示 `—`）。
- **事后补生成 Agent 报告**：已有归档也可以用 `cap-eval report runs/v1 --agent codex --image <sha256:ID> --model <模型ID>` 让 Agent 帮你写一份定制报表。框架会把模板交给 Agent 写 Python 渲染脚本，然后在断网容器里运行并校验所有数值和表格，如果算错最多会打回让它修改 2 次。校验通过的脚本会按相同编号保存（如 `report-renderer-2.py`），运行信息记在 `report-author.json`；如果后续输入和配置完全没变，再次运行会直接复用这份脚本。
- **批量分析失败原因（`analyze-failures`）**：如果失败的题目较多，可以用 `cap-eval analyze-failures` 让 Agent 自动阅读归档里的相关日志片段并总结原因，分析结论会写回报告对应列（不会篡改原来的判定和评测费用）。注意本机启动中继需要 Linux Docker，Windows/macOS 请加 `--host ssh://...` 指定远程 Linux 执行机。

### 核心指标说明

1. **通过率与状态分类**：
   - 逐题通过率的分母为**有效验收次数**（`pass + fail`）。
   - 环境故障（`infra_error`）、验收错误（`verification_error`）、待人工复核（`pending`）和未执行轮次单独列出，不拉低也不虚增有效通过率。
   - 多轮重复（`repeats = k`）时，单次报告展示通过试次数、每轮均通过题数及至少通过一次题数。`compare` 的重复试验表仅列有至少两次有效验收的候选/题目，给出 Wilson 95% 置信区间以及 `pass@k` 和 `pass^k`。
2. **耗时统计**：
   - 分别统计**候选执行耗时**与**独立验收耗时**。受控 Docker 和提供阶段回执的适配器还会细分环境准备、Agent 执行与收尾时间。
   - **耗时中位数**：基于正常交付且通过的轮次计算。
3. **每次通过成本（Cost per Pass）**：
   - 基于**全部候选尝试**（包括失败、超时与重试）的总 token、总费用与总耗时，除以最终通过次数，真实反映完成一道题的实际代价。
   - 原始资源消耗保留所有候选的实测值；没有通过记录或缺少完整数据时，不计算每次通过成本。默认报告不提供名次或候选推荐。
4. **业务指标（`metrics`）**：
   - 当任务声明了指标方向（如 `speedup: higher`、`max_abs_error: lower`），且对比双方在该题的有效轮次都观测到该指标时，报告会描述各指标的变化。指标较多时逐题表展示每次的前几个指标，并汇总指标记录条数及部分示例；完整指标始终可在 `report.json` 的 `matrix` 中查阅。
5. **模型身份未知时**：
   - 若日志未能确认实际运行的模型，报告保留实测 token 数，注明模型名来自请求配置，并留空依赖真实模型身份的费用估值。

---

### 单次评测里的“同题对比”怎么看

默认报告还会把两个候选在同一道题、同一轮次的实测结果两两对照：列出**均通过、仅 A 通过、仅 B 通过、均失败**，以及**有一方没得出有效结果**（例如缺失、待人工确认、验收或环境报错——这些情况都不会被当成候选失败）。
重复失败原因按候选、判决类别及原因分组，逐题表和 `report.json` 仍保留每个试次的记录与证据链接。
> 说明：本机直接运行时虽然会展示这些实测对照，但因为没有容器隔离，报告不会把它当成严格受控的正式对比结论。

关于谁是“参照基准 A”：
- 显式设置 `reference: <候选 ID>` 时，该候选就是参照 A；
- `auto --with-baseline` 或使用默认 ID 的裸 Agent 在同一原生 CLI 对照中自动作为参照；
- 否则如果有一个候选 ID 叫 `baseline`，它就是参照 A；
- 都没有的话，按配置里声明的先后顺序取前两个为 A 和 B。差值统一按 `B - A` 计算（节省率为 `(A - B) / A`）。原始日志和报错信息可以直接从报告里的逐题表或失败明细点进去查看。

## 四、复用已有基线与跨运行对比（`compare`）

当基线已经跑完、你只想迭代新版 Workflow 或 Skill 时，无需重跑基线：

```sh
# 1. 只跑新版候选
cap-eval run eval.yaml --only workflow -o runs/new

# 2. 与已有基线归档按题配对对比，并统一价目表
cap-eval compare \
  --arm raw=runs/baseline:raw-agent \
  --arm workflow=runs/new:workflow \
  --baseline raw \
  --prices litellm \
  -o runs/comparison
```

### 严格的可比性核对

`cap-eval compare` 会自动检查参与对比的几次运行是不是在“公平条件下”进行的：
- 题目内容与提示词摘要是否完全一致；
- 验收脚本或验收 Agent（包括评分标准 `rubric`、审查 Skill、检查工具和验收模型）是否一致；
- 实际隔离环境（Docker 镜像、机器和加速卡条件）、请求档位和重试预算是否一致。

**退出码与探索模式（`--exploratory`）**：
- 如果只换了轻量参数（比如只换了验收模型），通过率、耗时以及同币种/同价目表下的费用仍可比较；但要直接对比 Token 差值，要求双方使用的模型组合一致。
- 如果条件有冲突，或者隔离证据不足（例如本机直接运行、外部手填导入、旧版归档），`compare` 仍会生成报告，但会返回**退出码 `2`** 提醒你“严格证据不足”。如果想在报告里直接看到非正式的参考差值，可以加上 `--exploratory`（注：硬条件冲突时加了也不会强行放行）。

### 退出码一览与验收异常（`verification_error`）

- **`0`**：流程正常结束。候选是 `pass` 还是 `fail`，或者处于人工待确认 `pending`，都属于正常评测结果。
- **`1`**：配置文件写错、命令参数有误或系统执行出错。
- **`2`**：`run` / `auto` 选定范围内的所有试验全是 `verification_error`、`infra_error` 或缺失，没有任何有效判决（已生成的报告仍会保留）；或者 `compare` 严格可比证据不足。
- **什么是 `verification_error`**：指的是**验收器本身**崩溃、超时或没写出合法的判决文件。框架不会把它算成候选失败，也不会自动重跑候选，而是直接在终端打印错误日志尾部和完整路径，方便你先修验收脚本。只有在明确发生基础设施故障（`infra_error`）时，才会按策略自动重试。
- 正常生成的 Markdown 报告永远同步更新到 `report-latest.md`，历史版本则按编号保留作归档。
