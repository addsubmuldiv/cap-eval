# 配置指南

模型、凭证、容器和机器可以一次性设置为 [软件 Profile](software-profiles.md)，项目仅保留业务配置。旧的显式配置仍可直接使用。

CapEval 支持两种 YAML 配置形态：

| 配置形态 | 适用场景 | 核心特点 |
| --- | --- | --- |
| **极简配置（推荐）** | 绝大多数 Skill、Python Workflow、多机/分卡评测 | 只填候选、题库目录、验收入口和可选运行环境；CapEval 自动扫描题目、推导默认值、冻结镜像和输入摘要 |
| **完整配置** | 自定义任意命令候选、复杂沙箱参数、BenchFlow 任务包、精细控制单题参数 | 显式声明 `schema_version: 1`、`candidates`、`tasks`/`suite`、`sandbox` 等全部字段 |

> 两种配置共用同一套计划冻结、隔离执行、计量、报告和对比内核。极简配置在执行前会被自动编译为标准 V2 计划。

---

## 一、极简配置（Compact Config）

### 1. 最小示例（本机评测一个 Python Workflow）

```yaml
workflows:
  - name: review
    path: ./workflows/review.py
tasks: ./tasks
verifier: ./verify.py
```

### 2. 完整场景示例（Skill + Workflow + 裸基线 + 多机动态分卡 + 独立验收 Agent）

```yaml
skills:
  - ./skills/model-integration
  - ./skills/training-debug

workflows:
  - name: model-onboarding
    path: ./workflows/onboard.py

baseline: true
harness: codex
model: auto

tasks: ./tasks
verifier:
  agent: codex
  rubric: ./acceptance.md
  skills: [./review-skills/code-review]
  tools:
    tests: ./verify.py

machines: [local, "ssh://train-02"]
image: eval-training:v1
mounts:
  - source: /srv/models
    target: /models

defaults:
  cards: 2
  timeout_seconds: 3600
  verifier_timeout_seconds: 3000
resource_wait_seconds: 300
```

### 3. 极简配置字段速查

| 字段 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `skills` | 否 | `[]` | Skill 目录或 SKILL.md 文件路径列表，或 `候选 ID -> 路径` 的映射。默认读取 SKILL.md 中的 name 作为候选 ID 与触发名 |
| `workflows` | 否 | `[]` | 候选列表，每项含 name 和 command（原始启动 argv）或 path（Python 简写），可选 stdin / prompt_file / env 适配输入 |
| `baseline` | 否 | `false` | 设为 `true` 时自动添加同宿主、同模型、同隔离条件的裸基线候选（ID 为 `raw-codex` 或 `raw-claude-code`） |
| `harness` | 否 | `auto` | 原生宿主类型：`auto`、`codex` 或 `claude-code`。`auto` 在执行环境中自动探测，两者都可用时优先选 `codex` |
| `model` | 否 | `auto` | 传递给原生宿主的模型 ID；`auto` 沿用 CLI 默认模型，报告以实测模型为准 |
| `tasks` | **是** | — | 题库根目录路径，扫描直接子目录，缺 `prompt.md` 则报错；任务 ID 使用安全 ASCII 名称 |
| `verifier` | **是** | — | Python 验收脚本路径（`.py`），或独立验收 Agent 对象（见 [验收指南](verification.md)） |
| `defaults` | 否 | 见右 | 题目默认预算：`cards: 0`、`timeout_seconds: 600`、`verifier_timeout_seconds: 60` |
| `machines` | 否 | `["local"]` | 执行机器列表，支持 `local` 和 `ssh://[user@]host[:port]`（可用本机 SSH 别名） |
| `image` | 否 | 无（本机进程） | Docker 镜像标签或完整 ID；准备阶段冻结为不可变 `sha256:...` ID |
| `mounts` | 否 | `[]` | 容器只读挂载列表，每项含 `source`（执行机路径）和 `target`（容器内路径） |
| `resource_wait_seconds` | 否 | `300` | 动态分卡模式下单次试验等待空闲卡组的上限（秒） |
| `repeats` | 否 | `1` | 每道题每个候选的重复运行次数 |
| `infra_retries` | 否 | `1` | 基础设施故障（`infra_error`）时的自动重试次数 |
| `schedule` | 否 | `balanced` | 调度顺序：`balanced`（按题和轮次交错轮换候选顺序）或 `listed`（按声明顺序） |
| `pricing` | 否 | `official` | 价格快照：`official`、`litellm` 或自定义价格 JSON 路径 |
| `usage` | 否 | `{}` | 公共用量与中继设置（`provider`、`metering`、`billing`、`model_aliases` 等） |
| `trusted_local_subscription` | 否 | `false` | 仅本机进程模式可用：允许可信的本地原生候选复用已登录 CLI 订阅 |
| `verifier_inputs` | 否 | `[]` | 仅验收阶段可见的私有输入文件/目录（需要 Docker 镜像） |
| `pinned_files` | 否 | `[]` | 额外需要纳入清单摘要冻结的依赖文件 |
| `cache_policy` | 否 | 无 | 设为 `trial_prefix` 时在每次试验提示开头附加唯一前缀，降低跨试次前缀缓存干扰 |
| 容器运行参数 | 否 | 无 | 顶层支持 `shm_size`、`pids_limit`、`tmpfs_exec`、`init_shell`、`env`（需要配置 `image`） |

> 至少需要指定一个 Skill 或 Workflow。YAML 中的相对路径以配置文件所在目录为基准；`cap-eval auto` 的相对路径以当前命令目录为基准。

#### 对比同一 Skill 的两个版本

如果两个 Skill 的 `SKILL.md` 中 `name` 相同，可用映射语法显式指定不同的候选 ID。安装与触发时仍使用原始 Skill 名称：

```yaml
skills:
  code-review-v1: ./skills/review-v1
  code-review-v2: ./skills/review-v2
```

#### 题库目录结构约定

极简配置扫描 `tasks` 下的直接子目录，**目录名即题目 ID**，包含 `prompt.md` 的子目录会自动加入题库：

```text
tasks/
  task-a/
    prompt.md          # 必填：交给候选的任务描述
    workspace/         # 可选：初始工作区文件（省略时提供空目录）
    task.yaml          # 可选：覆盖单题预算（cards / timeout_seconds / verifier_timeout_seconds）
    acceptance.md      # 可选：独立验收 Agent 的单题补充标准
  task-b/
    prompt.md
    task.yaml          # 例如：cards: 8
```

`task.yaml` 示例：

```yaml
cards: 8
timeout_seconds: 3600
verifier_timeout_seconds: 1800
```

#### 凭证模式说明（API 中继 vs 本机订阅）

- **默认（推荐）**：原生候选通过宿主 API 中继调用模型（Codex 使用 `openai-relay`，Claude Code 使用 `anthropic-relay`），真实 API Key 仅留在发起端宿主，不进入容器或清单。
- **本机订阅复用**：仅当任务与候选完全可信、且运行在**本机进程模式**（未配置 `image`）时，可显式设置 `trusted_local_subscription: true`（或命令行加 `--trusted-local-subscription`）。运行时 CapEval 仅将认证文件复制到本次临时会话目录；可用环境变量 `CAP_EVAL_CODEX_AUTH_FILE` 或 `CAP_EVAL_CLAUDE_AUTH_FILE` 指定认证文件路径。
- **Windows 本机 Codex**：极简配置在 Windows 本机进程模式下会自动启用 `features.prefer_mxc=true`，优先使用可用的 MXC 沙箱并允许候选编辑当前试验工作区。

#### 版本号自动记录

Skill 和 Workflow 的展示版本（`artifact_ref`）优先取 Git 提交号；若对应路径存在未提交修改，则同时附加内容短摘要（`git:<commit>+sha256:<12位>`）；无 Git 仓库时直接使用内容短摘要。清单底层始终以完整 SHA-256 核对一致性。

---

## 二、完整配置（Standard V2 Config）

当需要自定义任意命令行候选、逐题指定不同验收命令、使用 BenchFlow 任务包或精细配置静态 `resources` 时，使用完整配置：

```yaml
schema_version: 1
model: claude-sonnet-4-6
pricing: official
repeats: 3
infra_retries: 1
schedule: balanced
timeout_seconds: 600
verifier_timeout_seconds: 60

sandbox:
  image: "sha256:<64位完整镜像ID>"
  network: relay

candidates:
  - id: raw
    kind: native
    harness: claude-code
    artifact_ref: claude-code
    entry: ["claude", "-p", "--output-format", "stream-json", "--verbose"]
    prompt_stdin: true
    usage:
      format: claude-code
      metering: anthropic-relay

  - id: with-skill
    kind: skill
    harness: claude-code
    artifact_ref: review-skill@v2
    artifact: ./skills/review
    trigger_mode: explicit
    trigger: /review
    prompt_suffix: "Use /review to complete this task."
    entry: ["claude", "-p", "--output-format", "stream-json", "--verbose"]
    prompt_stdin: true
    usage:
      format: claude-code
      metering: anthropic-relay

tasks:
  - id: fix-parser
    prompt: ./tasks/fix-parser/prompt.md
    workspace: ./tasks/fix-parser/workspace
    verifier: ["{python}", "{root}/verify.py"]
    verifier_inputs: [./private/expected.json]
    resources: [gpu0]
    metrics:
      speedup: higher
      max_abs_error: lower
```

### 完整配置关键特性

- **`suite` 拆分**：可将 `tasks` 独立保存到 `suite.yaml`，在主配置中用 `suite: ./suite.yaml` 引用（`tasks` 与 `suite` 二选一）。
- **候选类型与 Skill 触发检查**：
  - `kind` 支持 `native`、`skill`、`workflow`（或省略表示普通命令）。
  - 对 `codex` / `claude-code` 宿主，`kind: skill` 会把 `artifact` 指向的 Skill 目录安装到该轮独立技能目录。
  - `trigger_mode` 支持 `explicit`（配合 `prompt_suffix` 显式调用）或 `implicit`（检查公共提示是否泄露触发标记）。
  - `model` 字段可在单个候选上覆盖全局模型。
- **静态资源互斥**：并发执行（`--jobs N`）时，可在任务上声明 `resources: [gpu0]`。共享同一资源名的任务自动互斥；`resources: []` 的任务可并行；未声明 `resources` 的任务独占当前运行。
- **业务指标方向（`metrics`）**：验收器返回数值指标时，预先声明 `higher`（越大越好）或 `lower`（越小越好），报告会据此判断是否发生质量回退。
- **透传环境变量（`pass_env`）**：允许向候选传递额外环境变量，但归档仅记录变量名不记录值；跨运行对比时会提示这些变量值未经核实。建议将固定参数写入镜像或命令参数。
- **BenchFlow 任务包**：在装有 Docker 和 BenchFlow（如 0.9.3）的 Linux 环境中，可为任务设置 `backend: benchflow` 与 `benchflow_target`，候选使用 `benchflow_agent`（例如 `oracle`、`nop`），详见 [examples/benchflow/eval.yaml](../examples/benchflow/eval.yaml)。可用环境变量 `CAP_EVAL_BENCHFLOW_BIN` 指定 `bench` 可执行路径。

---

### 任务指标与总表

极简配置和完整版都支持 `metrics` 与 `report_columns`。共享指标写在 `eval.yaml` 顶层。单题可以在极简配置的 `task.yaml` 或完整版的 `tasks` 条目追加不同名的指标。一个任务内重复声明同名指标时，预检会指出两处声明位置。自定义列头与内置列头或同一任务的其他列头重名时，预检也会报错。多道任务可以共用一列，前提是该列的指标键、格式和单位一致。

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

验收器在 `verdict.json` 的 `metrics` 中写原始数值。带 `direction` 的指标参与质量对比，省略方向的指标只展示。可用 `label`、`unit` 和 `format` 控制显示。Agent Reviewer 的离线工具指标用 `source: {tool: tests, metric: accuracy}` 绑定到指定工具。

验收器用已有的 `reason` 字段描述最终验收失败。交付物无法打开或解析时可附 `phase: read_delivery`，总表会标明失败环节。

### 让 Agent 生成最终报表

在评测配置顶层指定一次报表 Agent。CapEval 按固定字段和本次自定义指标生成模板。Agent 根据模板和示例写 Python 脚本，CapEval 在关闭网络的容器中把真实报告数据交给脚本填表。

```yaml
report_agent:
  agent: codex
  image: "sha256:<完整 Docker 镜像 ID>"
  model: "<模型 ID>"
  # host: ssh://docker-worker
```

`check` 会验证报表镜像、执行机和中继凭证。程序校验脚本输出的章节、表头、行列、判定和数值。错误会退给同一 Agent 修改脚本，最多打回两次。机器可读的 `report.json` 会先保存。

## 三、命令契约：占位符与环境变量

无论极简配置还是完整配置，命令候选与验收脚本均通过以下约定与 CapEval 交互：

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

### 直接引用已有候选（无需复制）

```yaml
profile: default
skills:
  - D:/code/my-skills/fsdp/SKILL.md
  - ../another-repo/skills/training
workflows:
  - name: fsdp-workflow
    path: D:/code/my-workflows/train.py
baseline: true
tasks: ./tasks
verifier: ./verify.py
```

任意已有仓库中的 Skill 目录或 SKILL.md 文件均可直接引用；Skill 会连同目录中的配套资源一起冻结归档。Workflow 可直接引用已有 Python 入口脚本，框架校验其内容摘要；多文件 Workflow 的额外依赖仍需要按运行环境配置。相对路径以 eval.yaml 所在目录为准，绝对路径和用户主目录缩写 `~` 也支持。Windows 建议使用正斜杠。

### Workflow 黑盒执行协议（推荐）

Workflow 不需要引入 CapEval SDK，也不必读取 CAP_EVAL_* 环境变量。按其原始启动方式填写命令：

```yaml
workflows:
  - name: original
    command: ["python", "../workflow-repo/run.py", "--task", "{prompt}", "--output", "{workspace}"]
  - name: shell-agent
    command: ["bash", "../workflow-repo/run.sh"]
    stdin: prompt
  - name: file-driven
    command: ["node", "../workflow-repo/index.js"]
    prompt_file: inputs/task.md
  - name: env-driven
    command: ["python", "../workflow-repo/entry.py"]
    env:
      TASK_FILE: "{prompt}"
      OUTPUT_DIR: "{workspace}"
```

| 适配项 | 含义 |
| --- | --- |
| command | 原始命令的参数数组，不经过额外 shell 解释。可执行程序应安装在所选环境中；python/python3 使用当前 Python（Docker 内 python3）。 |
| {prompt} | 当前题目 Markdown 文件路径（本机或容器内路径） |
| {prompt_text} | 整个题目文本，作为单独一个命令参数（长题目优先用文件或 stdin） |
| {workspace} | 当前试次可写工作区；候选启动时默认工作目录即为此目录 |
| stdin: prompt | 将题目原文通过标准输入送入命令 |
| prompt_file: task.md | 在工作区生成原脚本期望的输入文件；禁止覆盖题目已有 fixture |
| env | 将自定义、非凭证且非运行时保留的环境变量映射到路径或常量；仅候选可见 |
| path | 旧的 Python 脚本简写，保持兼容 |

命令参数中存在的入口文件会按项目路径解析并记录内容摘要；Docker/SSH 执行时映射这些已识别的文件。将路径作为单独参数传入（例如 --config 后接路径），不要使用 --config=路径；多文件依赖需要预装到所选镜像或使用已配置的挂载。本机运行仍然是可信开发模式而非安全隔离。Workflow 无须自行输出 verdict，独立验收器判断交付是否达标。模型用量由支持的宿主 API 中继或可用的原生日志计量；没有可靠计量时不将 Token 当作零。
