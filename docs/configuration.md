[← 返回首页](../README.md) · [参数参考](parameters.md) · [全局 Profile](software-profiles.md) · [验收机制](verification.md)

# 统一项目配置指南

如果你只想先跑通第一次评测，建议先看 [README 的 30 秒快速上手](../README.md#30-秒跑通第一个评测零配置体验)。当你准备接入自己的业务题库、自定义候选或定制验收规则时，再对照本篇编写 `eval.yaml`。

CapEval 对所有新项目统一使用同一套 `eval.yaml` 语法，最核心的只有三块：**候选（`candidates`）、题库（`tasks`）、验收（`verifier`）**。模型、账号、远程机器与容器镜像等环境参数，建议交由 [全局环境配置（Profile）](software-profiles.md) 统一管理，让项目配置保持干净轻量。

> **不想从零手写 YAML？** 可以把 [cap-eval-config Skill](../skills/cap-eval-config/SKILL.md) 交给你的 AI 助手，让它读取你的已有业务文件自动生成或迁移 `eval.yaml`。它会在完成预检后停下来等你确认，不会擅自开跑。

## 目录

- [一、最小配置与可选扩展](#一最小配置与可选扩展)
  - [最小配置：比较 Skill、Workflow 和裸 Agent](#最小配置比较-skillworkflow-和裸-agent)
  - [在同一份配置上增加高级设置](#在同一份配置上增加高级设置)
  - [默认值与覆盖顺序](#默认值与覆盖顺序)
- [二、配置各部分详解](#二配置各部分详解)
  - [候选 candidates](#候选-candidates)
  - [题库 tasks](#题库-tasks)
  - [验收 verifier](#验收-verifier)
  - [可选运行环境](#可选运行环境)
  - [任务指标与总表](#任务指标与总表)
  - [让 Agent 自动生成报表](#让-agent-自动生成报表)
- [三、命令契约：占位符与环境变量](#三命令契约占位符与环境变量)
  - [命令参数占位符](#命令参数占位符)
  - [运行时环境变量](#运行时环境变量)
  - [直接引用已有 Skill 或 Workflow（无需复制文件）](#直接引用已有-skill-或-workflow无需复制文件)
  - [Workflow 黑盒接入（推荐）](#workflow-黑盒接入推荐)
- [附录：旧项目兼容说明](#附录旧项目兼容说明)

---

## 一、最小配置与可选扩展

### 最小配置：比较 Skill、Workflow 和裸 Agent

```yaml
profile: default
candidates:
  - id: my-skill
    kind: skill
    path: ../existing-repo/skills/my-skill
  - id: workflow
    kind: workflow
    command: ["python", "../workflow-repo/run.py", "--task", "{prompt}", "--output", "{workspace}"]
  - id: raw-agent
    kind: agent
reference: raw-agent
tasks:
  directory: ./tasks
verifier:
  kind: script
  path: ./verify.py
```

`reference` 只用来指定报告里“以谁为参照做差值对比”，不会影响实际执行，也不会自动选出胜出者。不想对比裸 Agent 时，删掉 `raw-agent` 那一项即可。离线运行本地脚本时可用 `profile: none`，无需模型或账号。

在项目目录执行 `cap-eval check` 和 `cap-eval run`，终端最后会打印报告路径。

### 在同一份配置上增加高级设置

例如给某一道 70B 训练题设置独立验收和 8 张卡的预算，只需在同一份 `eval.yaml` 里补充：

```yaml
tasks:
  directory: ./tasks
  entries:
    fsdp-70b:
      cards: 8
      timeout_seconds: 3600
      verifier:
        kind: agent
        rubric: ./fsdp-acceptance.md

defaults:
  cards: 2
  timeout_seconds: 1800
  verifier_timeout_seconds: 600
repeats: 3
```

把这段合并到原配置即可，其余题目继续使用项目默认验收器和预算。需要使用卡（`cards > 0`）时，请选用带 Docker 镜像的 Linux 环境（见 [运行环境、多机与动态分卡](runtime-and-scheduling.md)）。

### 默认值与覆盖顺序

参数按“**内置默认值 → 全局 Profile → 项目顶层（含 `defaults`）→ 单题设置**”逐级覆盖，越靠后优先级越高：

```mermaid
flowchart LR
    A["1. 内置默认值"] --> B["2. 全局 Profile"]
    B --> C["3. 项目 defaults 与顶层字段"]
    C --> D["4. 题目目录 task.yaml"]
    D --> E["5. 项目 tasks.entries.<id>"]
```

大多数参数都是后覆盖前；只有自定义 `metrics` 和 `report_columns` 会合并展示，并在重名时报错提醒。

默认预算如下：
- 每题每个候选默认跑 `1` 轮；候选超时 `600` 秒，脚本验收超时 `60` 秒，环境/网络故障自动重试 `1` 次（内置本机环境为 Agent 验收默认预留 `600` 秒）。
- 新建项目和 `cap-eval auto` 省略 `profile` 时等价于 `profile: default`。如果还没创建全局配置文件，会自动使用内置的可信本机环境（优先选有 API Key 的 CLI，否则复用本机已登录订阅；注意本机模式没有严格容器隔离，正式评测请用 Docker）。
- 写 `profile: none` 或传 `--profile none` 可完全关闭继承。

预检通过并开始运行后，框架会把最终生效的配置、输入文件摘要、镜像 ID 和价格表一起锁定写入 `manifest.json`（运行归档文件，无需手写）。

---

## 二、配置各部分详解

### 候选 candidates

所有被测方案写在同一个 `candidates` 列表里，通过 `kind` 区分类型：

| `kind` | 最少需要的字段 | 常用可选字段 |
| --- | --- | --- |
| `skill` | `path`（目录或 `SKILL.md`） | `id`、`harness`、`trigger_mode`、`prompt_suffix`、`command`、`artifact_ref`、`usage`、`environment` |
| `workflow` | `id`，以及 `command` 或 `path`（单文件 Python） | `stdin`、`prompt_file`、`env`、`artifact`、`artifact_ref`、`usage`、`environment` |
| `agent` | 无其他必填字段，自动使用选定的原生 CLI | `id`、`harness`、`command`、`artifact`、`artifact_ref`、`usage`、`environment` |
| `benchflow` | `id`、`agent`。使用模型的 Agent 需要在 Profile 中指定模型 | `artifact_ref`、`usage` |

#### ID 与 CLI / 模型设置

- **默认 ID**：`skill` 省略 `id` 时取 `SKILL.md` 中的 `name`；`agent` 省略 `id` 时默认叫 `raw-agent`。如果要同时对比多个裸 Agent 或同一个 Skill 的不同版本，请分别写明不同的 `id`。
- 候选的 `harness` 支持 `auto`、`codex`、`claude-code`。所有候选由同一个 Profile 提供模型。`model: auto` 在 Profile 中表示沿用 CLI 默认模型。自定义 Workflow 可以读取框架传入的 `CAP_EVAL_MODEL`。

#### 进阶选项说明

- 为 `skill` 或 `agent` 手写启动命令时，命令需接受 stdin。CapEval 会把 Profile 的模型传给 CLI。命令里的模型覆盖参数会在预检时报错。
- **Skill 触发方式**：默认 `trigger_mode: explicit`（显式提示触发）；设为 `implicit` 时不附加触发提示，用来测试 Agent 能否自然触发该 Skill（预检会确保题目里没有泄露触发词）。
- **版本快照与元数据**：可用 `artifact` 冻结 Workflow/裸 Agent 依赖的额外文件或目录，用 `artifact_ref` 标注展示版本号，用 `environment` 记录附加说明。
- **用量与凭证约束**：当设置了 `usage.format` 或 `usage.metering` 时，`harness: auto` 会优先匹配兼容的 CLI。明确指定 API 代理后必须提供对应的 API Key，不会在缺 Key 时悄悄退回本机订阅；除明确声明第三方 `provider` 的订阅网关（见 [用量与计价](usage-and-pricing.md)）外，不允许同时写 `billing: subscription` 和 API 代理。

### 题库 tasks

最常见的写法是 `tasks.directory: ./tasks`，框架会自动扫描直接子目录：

```text
tasks/
  task-a/
    prompt.md           # 题目描述（必填）
    workspace/          # 可选：初始代码与数据
    task.yaml           # 可选：单题覆盖配置
    acceptance.md       # 可选：单题追加验收标准（对候选不可见）
  task-b/
    prompt.md
```

目录名就是题目 ID。题目和候选 ID 都必须以 ASCII 字母或数字开头，最多 80 个字符，可以使用 ASCII 字母、数字和 `-_.`。末尾不能是点，也不能使用 Windows 保留文件名。题目目录缺少 `prompt.md` 时，预检会指出对应目录。

#### 单题覆盖与目录外题目

有特殊题目时使用 `tasks.entries`，既可以覆盖已发现题目的参数，也可以补充目录外的题目：

```yaml
tasks:
  directory: ./tasks
  entries:
    task-a:
      timeout_seconds: 3600
      verifier:
        kind: script
        path: ./verify-a.py
    special-case:
      prompt: ../dataset/special/prompt.md
      workspace: ../dataset/special/input
      verifier:
        kind: script
        path: ./verify-special.py
```

- 新增目录外题目时 `prompt` 必填；省略 `workspace` 会创建空工作区。
- 也可以省略 `directory`，只用 `entries`。
- 题库较大时，可以用 `tasks: {file: ./taskset.yaml}` 把题库拆到独立文件（与 `directory`/`entries` 互斥，内部相对路径仍以主 `eval.yaml` 为基准）。
- 单题可配置 `resources`（共享同一个资源名的任务会互斥排队）、`cards`（GPU/NPU 卡数）、`environment`、`pinned_files`、`verifier_inputs`、`metrics` 和 `report_columns`。

### 验收 verifier

项目默认验收和单题覆盖使用完全相同的格式。按“项目 `verifier` → `task.yaml` → `tasks.entries.<id>`”顺序合并：
- 沿用同一种 `kind` 时，只需写要改动的字段（例如 `verifier: {rubric: ./case-rubric.md}`）；
- 切换到另一种 `kind` 时，会清空原类型的专属字段，需写全新类型的必填字段。

| `kind` | 必填 / 常用字段 | 适用场景 |
| --- | --- | --- |
| `script` | `path: ./verify.py` 或 `command: [program, ...]` | 用脚本自动检查输出或跑单测 |
| `agent` | `rubric: ./acceptance.md`；可选 `tools` 和 `skills` | 用独立 Agent 审查代码；配了 `tools` 即“先脚本后 Agent”混合验收 |
| `benchflow` | 只写 `kind` | 使用 BenchFlow 题包自带验收 |

Agent 验收使用 Profile 的模型。需要独立的验收模型时，在 Profile 中设置 `reviewer.model`。`verifier` 仍可声明 `agent`、`runtime` 和 `usage`。详细规则见 [验收机制指南](verification.md)。

### 可选运行环境

日常使用建议把 `harness`、`model`、`image`、`machines`、`usage`、`mounts`、`defaults` 等集中放在 [全局 Profile](software-profiles.md) 里。不配置 `image` 时走本机进程（仅适合可信调试）；配置 `image` 后自动启用 Docker 隔离并锁定镜像 ID。

如果某个项目或单题需要固定到特定机器、镜像或硬件设备，可以把以下字段直接写在项目顶层或单题 `task.yaml` / `tasks.entries.<id>` 中：
- **静态 Docker 参数**：`image`、`host`、`devices`、`device_groups`、`remote_root`、`relay_port`、`mounts`、`env`、`init_shell`、`shm_size`、`pids_limit`、`tmpfs_exec`。注意：静态固定模式不能与自动调度的 `machines` 或 `cards > 0` 混用。
- **网络与模型计量**：候选可以联网。CapEval 根据用量设置自动接入模型代理，普通网页访问无需通过模型代理。
- **外部适配器与 BenchFlow**：使用受信任宿主适配器时可配 `adapter`、`adapter_overhead_seconds`、`pass_env`。使用 BenchFlow 时（见 [BenchFlow 示例](../examples/benchflow/eval.yaml)），在候选写 `kind: benchflow`、题目写 `backend: benchflow` 与 `benchflow_target`、验收写 `verifier.kind: benchflow`；BenchFlow 自己管理验收超时和用量，因此不支持单题覆盖 `verifier_timeout_seconds` 或 CapEval API 代理。

完整字段表见 [参数参考](parameters.md)。

### 任务指标与总表

使用 `metrics` 和 `report_columns` 可以在报告总表里展示业务指标（如 Loss、准确率、加速比）：
- **共享指标**写在 `eval.yaml` 顶层；**单题独有指标**写在对应题目的 `task.yaml` 或 `tasks.entries.<id>` 里。
- 同名指标或自定义列与内置列重名时，`cap-eval check` 会直接报错提醒。
- 多道题想在总表里共用同一列，要求它们的指标键、数字格式和单位完全一致。
- 指标名限 1 到 64 个字符，可用 ASCII 字母、数字、点、下划线和连字符。`format` 可写 `g`，或用 `.0f` 到 `.8f` 这类格式指定精度，也支持 `g` 和 `%` 后缀。

```yaml
metrics:
  start:
    label: 首步 Loss
    format: ".4f"
  end:
    label: 末步 Loss
    format: ".4f"
  accuracy: higher
report_columns:
  - label: 训练 Loss
    pair: [start, end]
```

验收脚本只需在输出 JSON 的 `metrics` 字段里写入原始数值即可：
- 声明了优化方向（`higher` 越大越好，或 `lower` 越小越好）的指标会参与质量升降对比；只写名称不写方向则只做展示。
- 可用 `label`（列名）、`unit`（单位）和 `format`（格式）控制展示效果。
- 使用独立验收 Agent 时，可用 `source: {tool: tests, metric: accuracy}` 绑定指定检查工具输出的指标。
- 失败时用 `reason` 说明原因；如果是候选交付物本身打不开或无法解析，可附带 `phase: read_delivery`，总表会单独标出。

### 让 Agent 自动生成报表

使用 Windows 上已登录的 Codex 生成报告，可在「管理 Profile」中单独设置报告 Agent、模型和凭证。[远端评测与本机报告示例](software-profiles.md#示例团队共享配置)

要在容器里生成定制化的 Markdown，请选用未单独设置报告 Agent 的 Profile，并在项目 `eval.yaml` 顶层配置 `report_agent`。容器报告 Agent 使用所选 Profile 的默认模型。

```yaml
report_agent:
  agent: codex
  image: "sha256:<完整 Docker 镜像 ID>"
  # host: ssh://docker-worker
```

工作流程：
1. `cap-eval check` 会提前检查报表用的镜像、执行机和 API 凭证是否就绪。
2. 评测跑完后，框架先保存标准 `report.json`，再让 `report_agent` 编写生成 Markdown 的 Python 脚本。
3. 框架在**断网的容器**里运行该脚本并填入真实数据，同时自动校验章节、表头、行列和数值是否准确；算错会打回修改（最多重试 2 次）。

如果报表脚本执行失败或最终校验未通过，CapEval 会用同一份实测结果生成普通 Markdown 报告。

---

## 三、命令契约：占位符与环境变量

Workflow 可以直接使用原有命令；验收脚本或自定义集成可使用以下占位符和环境变量。

### 命令参数占位符

| 占位符 | 含义 |
| --- | --- |
| `{python}` | 执行环境中的 Python 解释器路径 |
| `{root}` / `{config_dir}` | 配置文件所在目录（在容器内映射为只读目录） |
| `{workspace}` | 本次试验的工作区路径 |
| `{prompt}` / `{prompt_text}` | 任务提示文件路径 / 任务正文。Workflow 命令使用正文时，把 `{prompt_text}` 单独作为一个参数 |
| `{attempt_dir}` | 当前尝试的目录 |
| `{usage}` / `{verdict}` | 当前阶段写用量和判决 JSON 的路径 |
| `{artifact}` | 当前候选带有 Skill 等输入材料时，展开为其路径 |

### 运行时环境变量

| 环境变量 | 适用阶段 | 说明 |
| --- | --- | --- |
| `CAP_EVAL_PROMPT_FILE` | 候选 | 本次试验任务提示文件的路径 |
| `CAP_EVAL_WORKSPACE` | 候选 / 验收 | 本次试验的工作区路径（候选可写，验收阶段只读） |
| `CAP_EVAL_TASK_ID` | 候选 / 验收 | 当前题目 ID（多题共用一个验收脚本时用于区分题目） |
| `CAP_EVAL_USAGE_FILE` | 候选 | 候选自行写出标准用量 JSON 的目标文件路径 |
| `CAP_EVAL_DIAGNOSTICS_FILE` | 候选 | 可选诊断 JSON，支持 `review_rejections` 和 `first_pass` |
| `CAP_EVAL_VERDICT_FILE` | 验收 | 验收脚本写出判决 JSON 的目标文件路径（如 `{"verdict": "pass"}`） |
| `CAP_EVAL_ROOT` / `CAP_EVAL_ATTEMPT_DIR` | 候选 / 验收 | 项目配置目录 / 当前尝试目录 |
| `CAP_EVAL_MODEL` / `CAP_EVAL_CANDIDATE_ID` | 候选 | 配置的模型和当前候选 ID |
| `CAP_EVAL_REPEAT` / `CAP_EVAL_PHASE` / `CAP_EVAL_TIMEOUT_SECONDS` | 候选 / 验收 | 当前轮次、执行阶段和阶段超时秒数 |
| `CAP_EVAL_ARTIFACT` | 候选 | 当前候选携带的输入材料路径，例如锁定的 Skill 目录。Docker 中挂载在 `/artifact` |

### 直接引用已有 Skill 或 Workflow（无需复制文件）

```yaml
profile: default
candidates:
  - id: fsdp
    kind: skill
    path: D:/code/my-skills/fsdp/SKILL.md
  - id: training
    kind: skill
    path: ../another-repo/skills/training
  - id: fsdp-workflow
    kind: workflow
    command: ["python", "D:/code/my-workflows/train.py"]
  - id: raw-agent
    kind: agent
reference: raw-agent
tasks:
  directory: ./tasks
verifier:
  kind: script
  path: ./verify.py
```

- **Skill** 会连同它所在目录下的配套资源一起被快照归档。
- **Workflow** 会记录入口脚本的内容摘要（如果还依赖同仓库其他模块，需确保运行环境或镜像里也能访问到这些依赖）。
- 支持相对路径（以 `eval.yaml` 所在目录为准）、绝对路径和 `~`（用户主目录）；Windows 下路径建议统一使用正斜杠 `/`。
- Workflow 的程序和脚本入口按项目路径解析，其他相对参数原样传入并由 Workflow 在试次工作区解析。例如 `--out README.md` 保留原值。若参数要引用项目文件，使用 `{root}/README.md`。

### Workflow 黑盒接入（推荐）

如果你的 Workflow 脚本原本就有自己的命令行参数或输入习惯，**完全不需要改动它的代码**，也不必读取 `CAP_EVAL_*` 环境变量，直接在 `eval.yaml` 里按平时的启动方式配置即可：

```yaml
candidates:
  - id: original
    kind: workflow
    command: ["python", "../workflow-repo/run.py", "--task", "{prompt}", "--output", "{workspace}"]
  - id: shell-agent
    kind: workflow
    command: ["bash", "../workflow-repo/run.sh"]
    stdin: prompt
  - id: file-driven
    kind: workflow
    command: ["node", "../workflow-repo/index.js"]
    prompt_file: inputs/task.md
  - id: env-driven
    kind: workflow
    command: ["python", "../workflow-repo/entry.py"]
    env:
      TASK_FILE: "{prompt}"
      OUTPUT_DIR: "{workspace}"
```

| 适配项 | 含义 |
| --- | --- |
| `command` | 原始启动命令的参数数组（不经过额外的 shell 解析）。`python` / `python3` 会自动使用当前环境的 Python |
| `{prompt}` | 当前题目 `prompt.md` 的路径（自动适配本机或容器内路径） |
| `{prompt_text}` | 整段题目文本内容（作为单个命令行参数传入；题目很长时建议改用 `{prompt}` 或 `stdin`） |
| `{workspace}` | 本次试验的可写工作区路径（候选启动时的默认工作目录也是这里） |
| `stdin: prompt` | 把题目内容通过标准输入（stdin）传给命令 |
| `prompt_file: task.md` | 运行前在工作区里生成原脚本期待的输入文件（不能和题目初始文件重名） |
| `env` | 自定义环境变量（如把 `{prompt}` 映射成脚本认的变量名；仅在候选阶段可见，不能用来传密钥） |
| `path` | 单文件 Python 脚本简写；其他程序使用 `command` |

使用黑盒接入时注意：
- **参数拆分**：路径参数请拆成两项写（如 `"--config", "./cfg.yaml"`），不要连写成 `"--config=./cfg.yaml"`，这样框架才能准确识别文件并在 Docker/SSH 模式下自动映射。
- **多文件依赖**：如果脚本依赖整个仓库或第三方包，请提前打包进 Docker 镜像或通过 `mounts` 挂载。
- **验收与计量**：Workflow 自己不用输出评测结果，交给独立验收器判定即可；模型用量会通过本地 API 代理或原生日志自动采集。

---

## 附录：旧项目兼容说明

如果你手头有早期版本的旧目录简写或旧格式 YAML，框架仍可直接读取并按原有规则续跑，无需修改历史归档。

如需将旧配置迁移到当前统一格式：
- 把旧的 `skills`、`workflows` 和 `baseline` 合并为 `candidates` 列表条目；
- 把任务目录转为 `tasks.directory`，显式任务列表转为 `tasks.entries`；
- 把验收路径或命令转为 `verifier` 对象；
- 不再需要手写 `schema_version`、内部 `entry` 或 `sandbox.image`。
