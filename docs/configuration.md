# 统一项目配置指南

只想跑第一次评测？先看 [README 的快速上手](../README.md)。需要修改自己的业务题库、候选或验收规则时，再读本篇。

CapEval 对新项目只推荐一种 `eval.yaml` 语法。**候选（candidates）、题目（tasks）、验收（verifier）** 是业务层的三个概念；其余字段都是可选扩展。模型、凭证、机器和容器可以集中配置在 [软件 Profile](software-profiles.md)，无需在每个项目重复填写。

如需让 Agent 根据已有业务文件代写或迁移配置，可使用 [cap-eval-config Skill](../skills/cap-eval-config/SKILL.md)。它会核对候选、题目和验收，并在预检后停止，不自动运行评测。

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

`reference` 只是指定比较的参照方向，不会选择综合胜出者。省略裸 Agent 条目就只评测自己的候选。离线 Workflow 评测可用 `profile: none`，不需要模型或账号。

在项目目录执行 `cap-eval check` 和 `cap-eval run`，报告路径由终端输出。使用模板时只需要修改以上三个业务部分，默认值由框架补齐。

### 在同一套语法上增加高级设置

例如给某一道 70B 训练题设置独立验收与 8 张卡的预算：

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

把这段合并到原配置即可，其余任务继续使用项目默认验收器和预算。卡数大于 0 时，需要选用有 Docker 镜像的 Linux 执行环境（见 [多机与动态分卡](runtime-and-scheduling.md)）。单题内的验收方式可以与项目默认方式不同，不需要更换配置格式。

### 默认值与继承

内置默认值 → 选中的软件 Profile → 项目级字段 → 单候选/单题覆盖。题目的优先级为内置值、Profile、`defaults`、该题 `task.yaml`、`tasks.entries.<id>`。字段按明确覆盖处理，指标和报告列则合并并检查重复声明。

- 每题每个候选默认执行 1 轮；候选超时 600 秒，验收超时 60 秒，基础设施故障额外重试 1 次。内置可信本机 Profile 为 Agent 验收预留 600 秒。
- 新版项目 YAML 和 `auto` 省略 Profile 时都等价于 `profile: default`，自动继承软件默认环境；全局文件尚未创建时使用内置可信本机 Profile，无需先初始化文件。
- 内置 `local-auto` 在所有兼容且可用的 CLI 中优先选择具有 API 凭证的 CLI，否则才复用本机登录订阅。可信本机模式不提供严格隔离；正式评测请选择 Docker 环境。
- `profile: none` 不继承。命令行 `--profile NAME` 覆盖项目所选 Profile。

预检把上述字段统一解析、校验并补齐，执行时冻结为 `manifest.json`：包含实际执行命令、任务输入、候选摘要、镜像 ID、模型请求参数、预算与价格快照。它是运行归档，而不是另外一种要手写的 YAML。

## 二、配置各部分

### 候选 candidates

所有候选使用同一个列表，按 `kind` 区分如何执行：

| kind | 最少需要的字段 | 常用可选字段 |
| --- | --- | --- |
| `skill` | `path`（目录或 SKILL.md） | `id`、`model`、`harness`、`trigger_mode` |
| `workflow` | `id` 和 `command`（原始 argv）或 `path`（Python 脚本） | `stdin`、`prompt_file`、`env`、`usage` |
| `agent` | 无其他必填字段，自动使用选定原生 CLI | `id`、`model`、`harness` |
| `benchflow` | `id`、`agent`；非 `oracle`/`nop` 还需明确 `model`（也可继承项目级模型） | `artifact_ref`、`usage`（见 BenchFlow 示例） |

Skill 不写 ID 时使用 SKILL.md 的 name；新版裸 Agent 不写 ID 时固定生成 `raw-agent`，不受 CLI 类型影响。比较多个裸 Agent 或同一个 Skill 的多个版本时，分别明确填写不同 ID。Skill 仍按原始名称安装和触发。

`harness` 支持 `auto`、`codex`、`claude-code`；`model: auto` 沿用 CLI 默认模型。需要控制试验变量时，可以在单个候选中覆盖模型或 CLI。例如：

```yaml
candidates:
  - id: skill-v1
    kind: skill
    path: ../skills/review-v1
    model: model-a
  - id: skill-v2
    kind: skill
    path: ../skills/review-v2
    model: model-a
```

普通用户不需要指定底层启动参数。高级用户可以为 Skill/Agent 显式提供 `command`（必须是 Codex/Claude CLI 的命令并接受 stdin；若请求指定模型，命令要包含对应的 `--model`）。`harness: auto` 时根据显式命令推断 CLI；若明确指定了不匹配的 CLI 或计量方式，预检会报错。如果模型配置为 `auto`，但命令明确包含 `--model MODEL` 或 `--model=MODEL`，清单会记录命令请求的实际模型；重复或无效的模型参数在预检时报错。Skill 默认显式触发；`trigger_mode: implicit` 时不会附加触发提示，并检查公共题目未包含触发标记。可选 `trigger` 和显式模式的 `prompt_suffix`。候选可声明 `artifact_ref`（展示版本）、`environment`（条件记录）与 `usage`（计量）；Workflow/裸 Agent 可用 `artifact` 冻结附加文件或目录。实际输入摘要始终由框架计算。

对原生 Agent 和验收 Agent，`usage.format`、`usage.metering` 会约束 `harness: auto` / `agent: auto` 的选择。明确指定 API 中继后必须提供相应 API 凭证，不会在缺少 Key 时静默切换到本机登录订阅。所有候选（包括 Workflow）的最终计量设置都拒绝含义不明的 `billing: subscription` 与 API 中继组合；已有的显式第三方订阅网关（同时声明非原生供应商 `provider` 与中继）仍支持，通过 API 凭证连接，订阅仅用于计费说明，详见[用量与计价](usage-and-pricing.md)。续跑时，原生候选和逐题验收 Agent 的隐式 CLI/凭证选择沿用已有清单；若显式条件改变，仍按完整指纹校验拒绝不兼容的续跑。

### 题库 tasks

最常见的写法是 `tasks.directory: ./tasks`，自动扫描直接子目录：

```text
tasks/
  task-a/
    prompt.md
    workspace/          # 可选初始代码与数据
    task.yaml           # 可选单题覆盖
    acceptance.md       # 可选 Agent 追加验收标准
  task-b/
    prompt.md
```

目录名就是题目 ID。缺少提示文件不会悄悄跳过，会在预检中报错。ID 使用 ASCII 字母/数字开头，可含 `-_.`，不要使用系统保留名。

有特殊题目时使用 `tasks.entries`。它既可覆盖自动发现的题目，也能补充目录外的显式题目：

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
        kind: manual
```

显式新增题目必须提供 `prompt`，`workspace` 省略时创建空工作区。`directory` 也可以省略，仅使用 `entries`。需要拆分大型题库配置时，可用 `tasks: {file: ./taskset.yaml}`，该文件只包含同样的 `directory` 和/或 `entries` 字段；不要同时写 file 与这两个字段。

`task.yaml` 可填写与 `tasks.entries.<id>` 相同的逐题配置字段。所有这些路径统一以主 `eval.yaml` 所在目录为基准。共享 `resources` 名称的任务/试次互斥，在静态调度下默认为空列表（无命名资源锁）；需要 GPU/NPU 自动分配时使用 `cards`。可逐题声明 `environment`、`pinned_files`、`verifier_inputs`、`metrics` 和 `report_columns`。

### 验收 verifier

项目默认和单题覆盖使用相同对象结构。验收配置依次合并项目 `verifier`、题目的 `task.yaml`、`tasks.entries.<id>`；沿用同一类型时只写需要覆盖的字段（例如 `verifier: {rubric: ./case-rubric.md}`），重复写相同 `kind` 也不会丢失此前的字段。改变验收类型时丢弃原类型的字段，需要显式写新的 `kind` 及其必需字段：

| kind | 配置 | 适用场景 |
| --- | --- | --- |
| `script` | `path: ./verify.py` 或 `command: [program, ...]` | 确定性脚本检查 |
| `agent` | `rubric: ./acceptance.md`；可加 `tools` 和 `skills` | Agent 验收；先运行 tools 即混合验收 |
| `manual` | 只写 kind | 等待人工 judge |
| `benchflow` | 只写 kind | BenchFlow 自带验收 |

验收 Agent 的 CLI、模型和计费从 Profile 继承，也可在同一个对象里显式写 `agent`、`model`、`runtime` 和 `usage`。验收器保持独立；不要用候选自己的退出码代替验收结果。详细契约和私有材料隔离见 [验收机制](verification.md)。

### 可选运行环境

日常使用优先在全局 Profile 配置 `harness`、`model`、`image`、`machines`、`usage`、`mounts`、`defaults`。没有镜像时使用可信本机进程，不是严格隔离；有镜像时解析标签或完整 ID 并冻结。多机或动态分卡使用 `machines` 与 `cards`。

确需固定机器、镜像或设备时，同样的 `image`、`host`、`devices`、`device_groups`、`remote_root`、`relay_port` 和容器参数可以放在项目顶层或单题覆盖中（静态 Docker 配置；各任务需要一个可用镜像，不能与动态 `machines/cards` 混用）。`tasks.entries`、`task.yaml` 和 `tasks.file` 使用相同的合并及环境选择规则：项目或任何合并后的题目指定镜像时，本机 Profile 的默认运行环境切换为 Docker/API。静态 SSH 使用明确的地址、端口和密钥认证；需要 SSH 配置别名、交互登录或自动分卡时，使用 `machines`。网络由候选计量需求决定，不需要手填。模型订阅仅用于明确可信的本机模式，不会在 Docker 中复用。详见 [运行环境、多机与动态分卡](runtime-and-scheduling.md)。

`adapter`、`adapter_overhead_seconds` 和 `pass_env` 用于现有受信任宿主适配器，需满足其固定控制文件与接口契约。BenchFlow 示例使用 `kind: benchflow` 的候选、`backend: benchflow` 的题目（含 `benchflow_target`）与 `verifier.kind: benchflow`，执行环境、验收超时和用量采集由原生题包管理。CapEval 支持设置候选超时，但不允许为 BenchFlow 单题配置 `verifier_timeout_seconds`，也不接受 CapEval 的 `usage.metering` 中继选项；预检中验收超时显示为 `native`。参考 [BenchFlow 示例](../examples/benchflow/eval.yaml)。

完整参数与默认值见 [统一参数参考](parameters.md)。

### 旧项目兼容

旧版的目录简写和显式执行计划 YAML 仍可读取，保留旧默认值与已有归档的续跑规则，不需要修改历史记录。旧目录简写在没有全局文件且省略 Profile 时保留历史凭证行为，旧版裸 Agent 默认 ID 也保持原样。续跑历史无 Profile 或使用 `raw-codex` / `raw-claude-code` 的归档时，可沿用历史有效条件；旧 `auto` 混合评测可能曾为离线 Workflow 继承 Profile 的计费标记，也仅在完整恢复该历史清单指纹时兼容。这些兼容规则不会改变旧报告，也不会放宽指纹核对。新模板、`auto --write-config` 和示例只使用上述统一接口。迁移时把旧 `skills`、`workflows` 和 `baseline` 转成 candidates 条目；任务目录转成 tasks.directory、显式任务列表转成 tasks.entries；验收路径/命令转成 verifier 对象。通常不再需要手写 `schema_version`、内部 `entry` 或 `sandbox.image`。

---

### 任务指标与总表

使用 `metrics` 和 `report_columns` 自定义指标展示：
- **共享指标**写在 `eval.yaml` 顶层；**单题独有指标**可以在对应题目的 `task.yaml` 或 `tasks.entries.<id>`里补充。
- 如果同一道题在两个地方重复定义了同名指标，或者自定义列头和内置列头重名，`cap-eval check` 会直接报错提醒。
- 多道题想在总表里共用同一列，前提是它们的指标键、数字格式和单位完全一致。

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

验收脚本只需要在 `verdict.json` 的 `metrics` 字段里写入原始数值即可：
- 声明了优化方向（`higher` 或 `lower`）的指标会参与质量升降对比；只写名称不写方向则只做展示。
- 可以通过 `label`（显示名称）、`unit`（单位）和 `format`（格式）控制表格呈现。
- 使用独立验收 Agent 时，可以用 `source: {tool: tests, metric: accuracy}` 把某一列绑定到指定离线检查工具的输出指标。
- 验收失败时用 `reason` 字段说明原因；如果是因为候选交付物本身打不开或无法解析导致失败，可以附带 `phase: read_delivery`，总表会自动标出卡在读取交付物这一步。

### 让 Agent 自动生成报表

如果你想让 AI 帮你把 `report.json` 整理成定制化的 Markdown 报表，可以在 `eval.yaml` 顶层配置 `report_agent`：

```yaml
report_agent:
  agent: codex
  image: "sha256:<完整 Docker 镜像 ID>"
  model: "<模型 ID>"
  # host: ssh://docker-worker
```

工作流程如下：
1. `cap-eval check` 会提前检查报表用的镜像、执行机和 API 中继凭证是否就绪。
2. 评测跑完后，框架会先保存标准的 `report.json`，再把报表模板发给 `report_agent`，让它编写一个生成 Markdown 的 Python 脚本。
3. 框架会在**断网的容器**里运行这个脚本并填入真实数据，同时自动校验生成结果的章节、表头、行列和数值是否准确；如果校验不通过，会打回给同一个 Agent 修改（最多重试 2 次）。

## 三、命令契约：占位符与环境变量

候选可直接使用原始命令；验收器或专用集成也可使用以下约定：

### 命令参数占位符

| 占位符 | 含义 |
| --- | --- |
| `{python}` | 执行环境中的 Python 解释器路径 |
| `{root}` / `{config_dir}` | 配置文件所在目录（在容器内映射为只读目录） |
| `{workspace}` | 本次试验的工作区路径 |

### 运行时环境变量

| 环境变量 | 适用阶段 | 说明 |
| --- | --- | --- |
| `CAP_EVAL_PROMPT_FILE` | 候选 | 本次试验任务提示文件的路径 |
| `CAP_EVAL_WORKSPACE` | 候选 / 验收 | 本次试验的工作区路径（候选可写，验收阶段只读） |
| `CAP_EVAL_TASK_ID` | 候选 / 验收 | 当前题目 ID（多题共用一个验收脚本时用于区分题目） |
| `CAP_EVAL_USAGE_FILE` | 候选 | 候选自行写出标准用量 JSON 的目标文件路径 |
| `CAP_EVAL_DIAGNOSTICS_FILE` | 候选 | 可选诊断 JSON，支持 `review_rejections` 和 `first_pass` |
| `CAP_EVAL_VERDICT_FILE` | 验收 | 验收脚本写出判决 JSON 的目标文件路径（如 `{"verdict": "pass"}`） |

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

其他仓库里现成的 Skill 目录、`SKILL.md` 文件或 Python 脚本都可以直接填路径引用，不需要把它们复制到当前评测目录：
- **Skill** 会连同它所在目录下的配套资源一起被快照归档。
- **Workflow** 会记录入口脚本的内容摘要（如果脚本还依赖同仓库的其他模块文件，需要确保运行环境或镜像里也能访问到这些依赖）。
- 支持相对路径（以 `eval.yaml` 所在目录为准）、绝对路径和 `~`（用户主目录）；Windows 下路径建议统一使用正斜杠 `/`。

### Workflow 黑盒接入（推荐）

如果你的 Workflow 脚本原本就有自己的命令行参数或输入习惯，**完全不需要改动它的代码**，也不必在脚本里读取 `CAP_EVAL_*` 环境变量。直接在 `eval.yaml` 里按它平时的启动方式配置即可：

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
| `command` | 原始启动命令的参数数组（不经过额外的 shell 解析）。确保镜像或本机环境里装有对应程序（`python` / `python3` 会自动使用当前环境的 Python） |
| `{prompt}` | 当前题目 `prompt.md` 的路径（自动适配本机或容器内路径） |
| `{prompt_text}` | 整段题目文本内容（作为单个命令行参数传入；题目很长时建议改用 `{prompt}` 文件或 `stdin`） |
| `{workspace}` | 本次试验的可写工作区路径（候选启动时的默认工作目录也是这里） |
| `stdin: prompt` | 把题目内容通过标准输入（stdin）喂给命令 |
| `prompt_file: task.md` | 运行前在工作区里生成原脚本期待的输入文件（注意不能和题目原本的初始文件重名） |
| `env` | 自定义环境变量（比如把 `{prompt}` 或固定值映射成脚本认的变量名；仅在候选执行阶段可见，不能用来传凭证） |
| `path` | 单文件 Python 脚本简写；其他程序使用 command |

使用黑盒接入时有几个小细节需要注意：
- **参数写法**：路径参数请拆成两项写（如 `"--config", "./cfg.yaml"`），不要连写成 `"--config=./cfg.yaml"`，这样框架才能准确识别出入口文件、计算摘要并在 Docker/SSH 模式下自动映射进去。
- **多文件依赖**：如果脚本依赖整个仓库或第三方包，请提前打包进 Docker 镜像或通过 `mounts` 挂载。
- **验收与计量**：Workflow 脚本自己不用输出任何评测结果，交给独立验收器判定即可；模型用量会通过宿主 API 中继或原生日志自动采集（如果没有接入可靠计量，报告不会把未知 Token 算成 0）。
- **本机模式提醒**：不配 `image` 时仍属于可信本机开发模式，不具备安全隔离能力。
