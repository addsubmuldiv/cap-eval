# CapEval 第一版设计

CapEval 用同一批任务比较原生 Agent、当前版本和候选版本。报告回答两个问题：每个候选完成了多少任务，总共用了多少 token。旧版可以是 Workflow，新版可以是 Skill，接入方式随候选变化。换成模型调优、代码审查或文档生成时，维护者只需提供新的任务和验收条件。

建议优先用 **BenchFlow** 承担标准任务的运行、验收和逐题配对。CapEval 负责固定候选版本、接入原有 Workflow、核对 token 覆盖范围，以及输出版本对照报告。第一步用真实 Workflow 验证接入。如果它必须留在已有环境，CapEval 读取该环境产出的标准试验记录，沿用同一份任务清单和报告逻辑。

## 已有实现

| 项目 | 已有能力和可借用的设计 |
| --- | --- |
| **BenchFlow** | `bench eval compare` 已按任务比较两个 job，检查任务摘要、模型、环境和运行参数。标准路径可复用任务调度、验收和成对比较。自定义有模型 Agent 走 ACP 接入，现有 Workflow 需要验证能否用薄适配器接上。用量优先沿模型代理采集，走订阅或直连时要看具体版本和采集路径。 [对比实现和命令](https://www.benchflow.ai/docs/benchflow/reference/commands#bench-eval-compare) · [自定义 Agent](https://www.benchflow.ai/docs/benchflow/evaluate/your-own-agent) · [用量采集变更](https://www.benchflow.ai/docs/benchflow/versions/changelog) |
| **NVIDIA SkillEvaluator + Harbor** | Tier 3 已有有无 Skill 对照和 Skill 新旧版本逐题比较，并检查两次运行是否兼容。主分支的插件包入口也有有无对照，当前文档列出的该入口不提供 `--compare-to`。Harbor 的试验结果将 Agent 记录、验收结果和异常分开，适合复用任务包或导入已有结果。 [Skill 版本比较](https://docs.nvidia.com/skills/skillevaluator/tier3-run-reference#compare-skill-versions) · [插件包入口](https://docs.nvidia.com/skills/skillevaluator/cli-reference#tier3-evaluate-plugin) · [Harbor 结果结构](https://github.com/harbor-framework/harbor/blob/main/src/harbor/models/trial/result.py#L85-L176) |
| **Vercel Agent Eval** | 已支持自定义 Agent、Docker 后端、可选独立验收以及逐次用量。它的文档列出了各 CLI 的观测边界，例如 OpenCode 的事件流不含子 Agent 会话。适合参考候选注册、交付物保护和用量覆盖展示。 [自定义 Agent](https://github.com/vercel-labs/agent-eval#custom-agents) · [独立验收](https://github.com/vercel-labs/agent-eval#separate-verifier) · [用量来源](https://github.com/vercel-labs/agent-eval#token-usage-and-cost) |
| **Harness-Bench** | 用不同原生 harness 执行同一批任务，经 provider wrapper 记录每次请求和 token 覆盖率。请求到达模型后，超时或断流导致 usage 缺失时保留缺口。适合借用请求级记账与覆盖率规则。 [运行说明](https://github.com/Qihoo360/harness-bench#trace-and-scoring-contracts) · [Provider trace](https://github.com/Qihoo360/harness-bench/blob/main/docs/PROVIDER_TRACE.md) |
| **SkillsBench / SWE-Skills-Bench** | 提供可执行的任务和验收样例。前者的任务把环境和验收分开，后者把 Skill 对应到固定仓库版本，并让有无 Skill 两边跑相同需求。其结果脚本单独处理缺少有效运行的情况。 [SkillsBench 任务样例](https://github.com/benchflow-ai/skillsbench/blob/main/tasks/offer-letter-generator/verifier/test.sh) · [SWE-Skills-Bench 论文](https://arxiv.org/abs/2603.15401v2) · [结果脚本](https://github.com/ControllableModel/SWE-Skills-Bench/blob/main/scripts/build_final_results.py#L111-L139) |

OpenAI 的 `plugin-eval` 也可以借来跑 Codex 插件。源码中的 `benchmark` 会启动 Codex 并执行配置的验收命令，`compare` 则读取静态检查、评分和预算字段。直接比较两批端到端任务时，BenchFlow 的逐题配对更贴近这里的需要。 [benchmark 源码](https://github.com/openai/plugins/blob/981b02c0c44058b595f3b4180002c3ae3c806d40/plugins/plugin-eval/src/core/benchmark.js#L526-L611) · [compare 源码](https://github.com/openai/plugins/blob/981b02c0c44058b595f3b4180002c3ae3c806d40/plugins/plugin-eval/src/core/compare.js#L3-L32)

## 一次评测怎么跑

```mermaid
flowchart LR
    A["任务清单和候选版本"] --> B["展开任务 × 候选 × 重复轮次"]
    B --> C["从相同起点运行各候选"]
    C --> D["独立验收交付物"]
    C --> E["采集候选的模型用量"]
    D --> F["保存逐次结果"]
    E --> F
    F --> G["逐题配对并出报告"]
```

| 接口 | 内容 |
| --- | --- |
| **任务** | 稳定的任务 ID、原始用户提示、初始工作区或其他输入、环境以及验收入口。多个任务可共用同一个验收命令。 |
| **候选** | 候选 ID、可复现的版本引用、启动适配器与配置。适配器启动原有命令、传入任务、收集交付物和模型用量。Skill 的适配器负责安装固定版本并启动宿主，Workflow 的适配器调用它自己的入口。 |
| **试验记录** | `task_id`、`candidate_id`、`repeat`、验收状态、token 和用量覆盖状态，以及日志和交付物引用。运行清单另存任务摘要、候选版本、模型、预算、初始环境和验收版本。 |

配置示意如下。候选和模型引用由实际运行配置解析。

```yaml
suite: ./tasks/migration-smoke
model: evaluation-model
timeout_seconds: 1800
repeats: 1
candidates:
  - id: plain
    adapter: claude-code
  - id: current
    adapter: command
    entry: [./adapters/run-current-workflow]
    artifact_ref: workflow-v1
  - id: next
    adapter: claude-code
    artifact_ref: plugin-v2
```

比较新旧版时至少跑 `current` 和 `next`。判断插件是否还值得维护时，加跑 `plain`。`plain` 使用相同模型、宿主和基础工具，只去掉被评估的能力包。如果两个版本天然跨宿主或跨模型，就记录实际组合，将结果解释为产品整体表现。跨模型时仍按同一验收规则比较完成数，token 分模型展示。

每个候选从独立的初始工作区取得相同任务提示、输入和权限，并使用相同的任务时限。保留候选自带的编排、上下文和重试策略。评估 Skill 自动触发时，所有候选都收到同一条自然请求。按任务交错运行候选，减少模型服务在不同时段波动造成的影响。真机任务可在预置的 Linux/NPU 环境串行执行，每次恢复任务起点。第一版以统一时限为默认预算。如果模型调用全部经过可控网关，可以再加 token 软上限。

## 怎么判完成和记 token

**完成状态由任务验收入口给出。** 验收代码存放在候选无法修改的位置，读取候选交付物。第一版支持命令验收，并把命令的 stdout、stderr 和 verdict 存档。命令返回明确的 `pass` 或 `fail`，启动失败、崩溃或缺少 verdict 记为 `infra_error`。需要人工验收的题可录入相同的 verdict 和证据，待评期间显示 `pending`。候选自行报成功或进程成功退出都只是运行记录。候选超时或异常退出后，如果已有交付物，按同一验收条件检查该产物，未达到条件计为失败。

**总 token 统计候选完成这批题所用的推理。** 范围包括主 Agent、子 Agent、Workflow 的额外模型调用、返工、候选自己的重试，以及最终失败的题。独立验收模型的用量和基础设施故障后重跑产生的额外用量单列，同时保留本次评测的已观测总开销。

- 优先采用模型网关或 SDK 的实际 usage。请求级数据按请求 ID 和试验归属去重。若采用会话累计值，按会话取对应的末值或增量，避免再叠加该会话的逐请求用量。
- 统一为输入加输出。缓存读写计入输入一次，推理 token 计入输出一次。适配器保留原始数值和来源，根据供应方字段语义归一化。以 Claude Agent SDK 为例，包含子 Agent 的是按模型统计的 `modelUsage`，主循环的 `usage` 覆盖较窄。Codex 的 `exec --json` 完成事件可以接入，但需要另外核对失败和子会话的覆盖。 [Claude Agent SDK 用量口径](https://code.claude.com/docs/en/agent-sdk/cost-tracking#get-the-total-cost-of-a-query) · [Codex CLI 事件定义](https://github.com/openai/codex/blob/main/codex-rs/exec/src/exec_events.rs#L46-L68)
- 用量记为 `complete`、`partial` 或 `unknown`。进程中断、子调用未接入或缺少 usage 时，保留已观测数与缺口。确认覆盖整个试验后，才把这项用量用于整批 token 节省比例。

运行后端和外部 Workflow 共用同一种结果格式。下面是一条示例记录。

```json
{
  "task_id": "task-04",
  "candidate_id": "next",
  "repeat": 1,
  "verdict": "pass",
  "usage": {
    "coverage": "complete",
    "source": "provider",
    "by_model": {
      "evaluation-model": { "input_tokens": 58000, "output_tokens": 7000 }
    }
  },
  "evidence": ["trials/task-04/next/1/verifier.log"]
}
```

## 报告怎么用

下面是 10 道题各跑一次的示例。

| 候选 | 完成任务 | 总 token，含失败任务 | 每完成一项的 token |
| --- | ---: | ---: | ---: |
| 原生 Agent | 8/10 | 1,000,000 | 125,000 |
| 当前 Workflow | 9/10 | 1,080,000 | 120,000 |
| 候选 Skill | 9/10 | 720,000 | 80,000 |

新旧版都完成了 9 道，新版少用 33.3% token。逐题表还要列出旧失败新通过、旧通过新失败两组。如果新版补上了 `task-04`，却在 `task-07` 退化，维护者就能结合这两道题的实际用途决定是否替换。旧版与原生组也按同样的方式比较。

- 版本摘要列出计划数、有效验收数、通过数和无效数。版本差异按同一任务和轮次配对，只用两边都已有效验收的记录，并标出缺失配对。任一侧存在缺失时，报告明确标为部分结果。
- 候选摘要的总 token 包含它的全部有效试验，成功和失败都计入。版本间的差值使用相同的任务和轮次。配对或用量有缺口时，展示已观测值和覆盖数，整批节省比例留空。单位完成成本用总 token 除以成功数，成功数为零或用量有缺口时留空。
- 重复运行时，同一任务使用相同轮数。报告同时显示有多少道不同任务和多少次试验通过，例如 10 道题各跑 3 次，共通过 26/30 次。小样本先用于定位回归，发版判断可复跑关键题和结果摇摆的题。

## 第一版实施与验收

1. **先验证运行底座。** 用 BenchFlow 跑通一份小任务集，锁定实际可用的版本。再用 MindSpeed-Agent 的真实 Skill 和 Workflow 各跑一条任务，确认现有命令、模型和工具可以保留。如果 Workflow 要固定在已有环境，就由那边执行并导入同格式记录。官方贡献指南确认了 MindSpeed-Agent 的 Claude Code 插件安装路径，Workflow 的具体版本、启动参数和 NPU 可用性仍需在实际部署中验证。 [MindSpeed-Agent 贡献指南](https://gitcode.com/Ascend/MindSpeed-Agent/blob/master/CONTRIBUTING.md)
2. **实现薄 CLI 和报告。** `cap-eval run eval.yaml` 写出固定配置、逐次结果和证据，`cap-eval report <run-dir>` 离线重算 JSON 和 Markdown。已完成的试验可以复用同一运行目录，基础设施重跑有独立尝试记录。按照任务摘要和配置检查复用条件。
3. **用两类任务验收通用性。** 一组用 MindSpeed-Agent，另一组可用由共享脚本验收的文件交付任务。两组复用同一 CLI、试验记录和报告。验收至少覆盖通过、真实失败、用量缺失、子 Agent 和候选超时。让一条共享验收脚本先检查空工作区应失败、已知合格产物应通过，然后再跑真实候选。

以上是基于公开源码和文档的设计。尚未执行真实 Workflow、真机任务或多 Agent 用量对账。它们是首轮接入的验收项。

已安装相关工具时，可用以下命令核对现有比较入口。

```shell
bench eval compare --help
skillevaluator tier3 compare-versions --help
```
