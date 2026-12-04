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
| `cap-eval compare` | 跨多次归档按题配对比较候选，核对可比条件 | `cap-eval compare --arm raw=runs/base:raw-codex --arm wf=runs/new:workflow` |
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

### 单次评测入口（无需跨运行对比）

`cap-eval init my-eval --template skill` 默认比较 Skill 和同一裸 Agent，可以在 YAML 中增加 Workflow。`cap-eval check` 和 `cap-eval run` 默认读取当前目录的 eval.yaml。`check` 和 `run` 会列出计划规模；单次报告逐候选描述完成数、用量、耗时及独立指标名次，不做综合排序或选择推荐，不需要额外 `compare`。

使用 `auto` 时，可在真实执行前使用 `--dry-run` 检查凭证及运行环境，不执行试次或创建运行目录；`--write-config PATH` 可选导出等价 YAML（不覆盖已有文件）。本机已登录 CLI 且任务可信时，可显式使用 `--profile default`（未创建软件配置时选择内置可信本机 Profile），或 `--trusted-local-subscription`。没有软件配置且省略 Profile 时保留旧的凭证行为。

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

配置 `report_agent` 后，Markdown 报告的逐试验指标一览按任务、轮次和候选列出最终结果、耗时、用量、费用及已配置的任务指标。失败原因列来自最终交付、读取交付物或独立验收。最终通过时该列显示 `—`。

已有归档也可以用 `cap-eval report runs/v1 --agent codex --image <sha256:ID> --model <模型ID>` 让 Agent 出报表。程序生成模板，Agent 写 Python 脚本，框架在关闭网络的容器里执行脚本并校验表格数值。校验出错会打回修改脚本。通过后保存 Markdown 和对应的 Python 脚本，报表 Agent 的运行信息另存 `report-author.json`。

始终从 `report-latest.md` 查看最新概览和确定性的单次观测总结。Markdown 历史快照默认保存为 `report.md`，同名时保留旧文件，新报告按 `report-2.md`、`report-3.md` 编号。Agent 生成的脚本使用相同编号，例如 `report-renderer-2.py`。输入和配置完全一致时，Agent 报表复用上一次校验通过的文件。只重新取数时，用 `cap-eval report runs/v1 --offline` 生成 `report.json`（不刷新 Markdown）。

可以单独运行 `analyze-failures`，让通用 Agent 分析归档中的相关日志。使用包含 Python 和对应 CLI 的 Docker 镜像，`--image` 填完整的 `sha256:` 镜像 ID。命令默认使用 Codex，也可指定 `--harness claude-code`。本机模型中继需要 Linux Docker，其他系统可用 `--host ssh://...` 指定执行机。分析只使用框架选出的日志片段，通过配置的模型中继发送。分析用量单独归档，结果写回同一列，判定和评测费用仍取原记录。

1. **通过率与状态分类**：
   - 逐题通过率的分母为**有效验收次数**（`pass + fail`）。
   - 环境故障（`infra_error`）、验收错误（`verification_error`）、待人工复核（`pending`）和未执行轮次单独列出，不拉低也不虚增有效通过率。
   - 多轮重复（`repeats = k`）时，同时给出通过率的 95% 置信区间，以及 `pass@k`（至少一次通过）和 `pass^k`（全部 k 次均通过）比例。
2. **耗时统计**：
   - 分别统计**候选执行耗时**与**独立验收耗时**。受控 Docker 和提供阶段回执的适配器还会细分环境准备、Agent 执行与收尾时间。
   - **耗时中位数**：基于正常交付且通过的轮次计算。
3. **每次通过成本（Cost per Pass）**：
   - 基于**全部候选尝试**（包括失败、超时与重试）的总 token、总费用与总耗时，除以最终通过次数，真实反映完成一道题的实际代价。
4. **业务指标（`metrics`）**：
   - 当任务声明了指标方向（如 `speedup: higher`、`max_abs_error: lower`），且对比双方在该题的有效轮次都观测到该指标时，报告会评估质量回退及通过率/费用/耗时之间的权衡。
5. **模型身份未知时**：
   - 若日志未能确认实际运行的模型，报告保留实测 token 数，注明模型名来自请求配置，并留空依赖真实模型身份的费用估值。

---

### 单次评测的参照方向与失败明细

默认报告包含同题同轮的实测对照：均通过、仅 A 通过、仅 B 通过、均失败、无双有效判决。缺失、等待验收、验收或基础设施异常均不等于候选失败。本机模式会展示实测对照，但仍不自动放宽严格配对条件。

极简配置的 `baseline: true` 生成的裸 Agent 固定作为参照 A；其他配置如候选 ID 为 `baseline`，则该候选用作参照 A。不存在明确参照时按声明顺序使用 A、B，差值方向始终为 B−A（节省率为 (A−B)/A）。原始日志和失败原因可直接从报告的逐题表及失败明细进入。

## 四、复用已有基线与跨运行对比（`compare`）

默认严格比较证据不足时，即使已生成对比报告，也返回退出码 2；终端会提示可以显式添加 `--exploratory` 查看允许的探索性差值。硬条件冲突不因该选项而解除。

当基线已经跑完、你只想迭代新版 Workflow 或 Skill 时，无需重跑基线：

```sh
# 1. 只跑新版候选
cap-eval run eval.yaml --only workflow -o runs/new

# 2. 与已有基线归档按题配对对比，并统一价目表
cap-eval compare \
  --arm raw=runs/baseline:raw-codex \
  --arm workflow=runs/new:workflow \
  --baseline raw \
  --prices litellm \
  -o runs/comparison
```

### 严格的可比性核对

`cap-eval compare` 会自动核对参与对比的各组归档是否满足公平比较前提：
- 任务输入与提示摘要是否一致
- 验收脚本/验收 Agent（含 rubric、审查 Skill、工具、验收模型）是否一致
- 实际隔离环境（Docker 镜像、机器与加速卡条件）、请求档位和重试预算是否一致

**退出码与探索模式**：
- 若换用了轻量模型（例如只改了 reviewer 模型），仍可比较通过率、耗时及同币种、同价目表下的费用；直接比较 token 差值则要求实际模型组合一致。
- 当存在条件冲突或隔离证据不足（如本机进程模式、外部手填结果、旧版归档）时，正式 `compare` 仍会输出报告但**返回退出码 `2`** 提醒注意。
- 如需查看描述性差值（非正式结论），可对 `report` 或 `compare` 加上 `--exploratory`。

### 评测退出码与验收异常

- `0`：流程正常完成，候选 pass 或 fail 都是有效结果；人工 pending 也属正常。
- `1`：配置或命令执行错误。
- `2`：run/auto 的选定范围内全为 verification_error、infra_error 或缺失；没有有效判决。报告仍保留。
- `verification_error` 是验收器崩溃、超时或判决文件无效等，不计为候选 fail，也不触发自动重跑；显式 infra_error 保持原有基础设施重试语义。CLI 提供验收错误日志尾部和完整路径。
- 正常 Markdown 输出统一指向 report-latest.md；编号报告保留作归档。
