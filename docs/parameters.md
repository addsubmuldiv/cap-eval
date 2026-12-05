# V2 参数参考

开始前先想清楚三件事：**跑哪套题、比较哪些候选、用什么模型和环境**。如果你还没跑过评测，建议先看 [README 的 30 秒示例](../README.md#30-秒跑通第一个评测)，配置范例见 [配置指南](configuration.md)。

## 常见场景：我需要准备什么？

| 你想做的事 | 你只需要提供 | CapEval 或题库帮你做 |
| --- | --- | --- |
| **原样重跑一次** | 已有的 `eval.yaml` 路径、一个新的 `-o` 输出目录 | 沿用原有的题目、候选、模型、预算和验收规则 |
| **用已有题库换题或换模型** | 要跑的题目 ID、候选 ID，以及本次想换的模型或超时预算 | 自动展开提示词、工作区、验收脚本和固定依赖 |
| **新建自己的评测项目** | `tasks`（题库目录）、`verifier`（验收脚本/Agent），以及至少一个 `workflows` 或 `skills` | 扫描题目目录、识别候选版本、按需补齐裸 Agent 基线并锁定输入 |
| **切换到其他机器或 Docker** | 在目标机器准备好镜像、数据和模型 API Key；多机时在配置里加上 `machines` | `cap-eval check` 提前检查机器连通性、镜像和空闲卡数 |

复用已有配置时，用新的输出目录重跑一遍：

```sh
cap-eval check eval.yaml &&
  cap-eval run eval.yaml --jobs 1 -o runs/replay
```

> **提示**：
> - 如果配置使用了现成的领域题库（例如训练适配类题库），镜像 ID、硬件卡数、固定依赖文件（`pinned_files`）通常已经由题库模板预设好了，运行前不用自己手动改；`cap-eval check` 会在启动前核对一遍并把摘要记入 `manifest.json`。
> - 跑的时候如果加了 `--only` 只跑某几个候选，没跑的候选在报告里会标为“缺失”（覆盖范围不变）；想做一份干净的“双候选对比”，直接在生成配置时只选这两个候选即可。

## 可以直接运行的配置示例

下面两份配置共用一道词数统计题。候选读取工作区中的 `sample.txt`，把计数写入 `result.txt`，然后由独立脚本验收。只需安装 CapEval 和 Python。

### 极简示例

只填候选、任务目录和验收器。CapEval 扫描任务目录，默认每题对每个候选执行一次。[eval.compact.yaml](../examples/workflow/parameters/eval.compact.yaml)

```yaml
workflows:
  - name: workflow
    path: ./workflow.py
tasks: ./tasks
verifier: ./verify.py
```

```sh
cap-eval check examples/workflow/parameters/eval.compact.yaml
cap-eval run examples/workflow/parameters/eval.compact.yaml -o runs/parameters-compact
```

### 完整示例

明确列出两组候选，让它们对同一输入执行词数统计和行数统计，并用同一验收器评分。这里也配置了两个阶段的时间预算和一个只展示的数字指标。[eval.full.yaml](../examples/workflow/parameters/eval.full.yaml)

```yaml
schema_version: 1
model: local
timeout_seconds: 10
verifier_timeout_seconds: 10
repeats: 1
infra_retries: 0

candidates:
  - id: workflow
    kind: workflow
    artifact_ref: word-count-v1
    entry: ["{python}", "{root}/workflow.py", words]
  - id: baseline
    artifact_ref: line-count-v1
    entry: ["{python}", "{root}/workflow.py", lines]

verifier: ["{python}", "{root}/verify.py"]
tasks:
  - id: count-words
    prompt: ./tasks/count-words/prompt.md
    workspace: ./tasks/count-words/workspace

metrics:
  reported_count:
    label: 交付计数
```

```sh
cap-eval check examples/workflow/parameters/eval.full.yaml
cap-eval run examples/workflow/parameters/eval.full.yaml -o runs/parameters-full
```

完整版有两行结果：词数候选通过（交付计数为 `3`），行数基线未通过（交付计数为 `1`），这两个数值由验收器写入并呈现在 `report.json` 中。真实 Workflow 与裸 Codex 在远程 Docker / SSH 机器上的配置示例见 [远程执行机与自定义报告示例](remote-workflow-example.md)。

软件运行环境建议统一设置在 [软件 Profile](software-profiles.md)。极简项目可写 `profile: default`、指定名称或 `profile: none`；完整 V2 项目保持显式配置。

Workflow 现在可通过 command 参数数组、stdin、prompt_file 或自定义 env 映射直接运行原脚本；详见 [Workflow 黑盒接入](configuration.md#workflow-黑盒接入推荐)。旧的 path 写法仍兼容。

## YAML 参数

### 极简配置

当 `tasks` 写成目录路径，或配置包含 `workflows`、`skills` 时，CapEval 按极简格式展开。下表列出的相对路径以 `eval.yaml` 所在目录为基准。

| 参数 | 类型或默认值 | 用法 |
| --- | --- | --- |
| **`tasks`** | 必填，目录 | 每个直接子目录必须有 `prompt.md`，缺失会报错；任务 ID 用 ASCII 字母/数字开头，可含 `-_.`，不可是 Windows 保留名。可提供初始 `workspace/` |
| **`workflows`** | 列表，默认 `[]` | 每项写 `{name: workflow, path: ./workflow.py}` |
| **`skills`** | 目录列表或候选 ID 到目录的映射，默认 `[]` | 目录含 `SKILL.md`。与 `workflows` 至少填一个，可一起使用 |
| **`verifier`** | 必填，Python 脚本路径或对象 | 脚本示例 `./verify.py`。使用独立验收 Agent 时填写 `agent` 和 `rubric`，可选 `model`（默认 `auto`）、`skills`、`tools`、`usage`、`runtime`（默认 `docker`；`local` 为可信本机开发，不需要镜像） |
| **`baseline`** | 布尔值，默认 `false` | 设为 `true` 加入同宿主的裸基线，例如 `raw-codex` |
| **`harness` / `model`** | 均默认 `auto` | 宿主可选 `codex`、`claude-code`。复现实验宜明确模型 ID；这里的模型是候选 Agent 调用的模型 |
| **`image` / `machines`** | 镜像默认省略；机器默认 `[local]` | 镜像可写标签或完整 ID；只有镜像时在发起命令的主机使用 Docker。远端执行可写 `machines: ["ssh://worker"]` 并配置镜像 |
| `defaults.cards` | 非负整数，默认 `0` | 单题需要的加速卡数。正数启用动态分卡 |
| `defaults.timeout_seconds` / `defaults.verifier_timeout_seconds` | 正整数，默认 `600` / `60` | 候选和验收各自的时间预算，单位为秒 |
| `resource_wait_seconds` | 正整数，默认 `300` | 动态分卡时，单试次等候空闲卡组的秒数 |
| `trusted_local_subscription` | 布尔值，默认 `false` | 允许可信候选及 `verifier.runtime: local` 的验收 Agent 复用本机 CLI 订阅。不适用于 Docker |
| `mounts`、`env`、`init_shell`、`shm_size`、`pids_limit`、`tmpfs_exec` | 需要 Docker，默认不填 | 见下方容器参数。极简格式把它们放在顶层 |
| `repeats`、`infra_retries`、`schedule`、`pricing`、`usage`、`cache_policy`、`pinned_files`、`verifier_inputs` | 可选 | 见下方共享参数 |
| `metrics`、`report_columns`、`report_agent` | 可选 | 见下方报表与计量参数 |

单题的 `task.yaml` 可设置 `cards`、`timeout_seconds`、`verifier_timeout_seconds`，也可追加 `metrics` 和 `report_columns`。预算采用单题值、`defaults`、内置默认值的顺序。多个配置位置声明同名指标会报错。

### 完整配置

使用完整格式时写 `schema_version: 1`。题库中已有生成脚本时，可以将生成的完整配置直接传给 CLI。

| 参数 | 类型或默认值 | 用法 |
| --- | --- | --- |
| **`schema_version`、`model`、`timeout_seconds`** | 必填；版本为 `1` | 声明格式、候选默认模型和候选的时间预算 |
| **`candidates`** | 必填，列表 | 每项填 `id`、`artifact_ref`。命令候选填 `entry`，BenchFlow 候选填 `benchflow_agent` |
| **`tasks` / `suite`** | 二选一 | `tasks` 是任务列表；`suite` 是包含任务列表的 YAML 路径，可共享验收配置。候选定义仍在主配置，路径规则见下方 |
| `verifier` | 省略时可由题目或题库提供 | 写命令参数列表，例如 `["{python}", "{root}/verify.py"]`。命令题需要验收脚本时，应与题库一起配置；无验收脚本可按 [验收指南](verification.md) 处理 |
| `sandbox` | 默认省略 | 配置完整镜像 ID 和容器参数。宿主适配器接管容器时，用该题库的配置入口 |
| `adapter` / `adapter_overhead_seconds` | 默认省略 | 外部题库适配器标识和准备、收尾的额外预算。由题库声明 |
| `environment` | 对象，默认 `{}` | 记录环境或实验条件，供冻结和对照。容器静态环境变量写在 `sandbox.env` |
| `pass_env` | 变量名列表，默认省略 | 指定允许传给宿主命令的变量名，值从执行进程的环境提供 |
| `verifier_timeout_seconds` | 正整数，默认 `60` | 独立验收的时间预算，单位为秒 |

候选条目中的 `kind` 可选 `native`、`skill`、`workflow`，省略时为普通命令。记录使用的 `harness`、候选 `environment`，可以为候选单独写 `model` 和 `usage`。Skill 目录用 `artifact` 指定。`trigger_mode` 取 `explicit` 或 `implicit`，可用 `trigger` 声明触发标记。`prompt_suffix` 仅用于显式模式。[候选配置示例](configuration.md#二完整配置standard-v2-config)

任务条目需要 `id`、`prompt` 和 `workspace`，可按题写 `verifier`、`verifier_inputs`、`pinned_files`、`adapter`、`environment` 和指标。共享 `resources` 值的试次在本次运行内互斥。填写 `[]` 表示不占用专属资源，省略时该题与本次运行中的其他试次串行。默认任务后端为 `command`，使用 BenchFlow 时填写 `backend: benchflow` 和 `benchflow_target`，验收按原生任务包配置。[BenchFlow 示例](../examples/benchflow/eval.yaml)

使用 `suite` 时，`prompt`、`workspace` 和 `benchflow_target` 的相对路径以题库 YAML 所在目录为基准。命令中的 `{root}`、验收私有输入和额外冻结文件仍以主配置目录为基准。

### 共享参数

| 参数 | 默认值 | 用法 |
| --- | --- | --- |
| **`repeats`** | `1` | 每道题对每个候选运行几轮 |
| **`infra_retries`** | 极简 `1`，完整 `0` | 基础设施故障时额外自动尝试的次数 |
| `schedule` | `balanced` | 按题和轮次交错候选；`listed` 依照声明的候选顺序 |
| `pricing` | 极简 `official`，完整默认省略 | 选择 `official`、`litellm` 或自定义价目快照 JSON，运行时冻结价目 |
| `cache_policy` | 省略，按观测记录 | 可显式写 `observed`，或用 `trial_prefix` 为各试次使用不同的提示前缀 |
| `usage` | `{}` | 配置用量来源与计费口径，具体字段见下方 |
| `pinned_files` | 默认省略 | 额外冻结的依赖文件或目录列表，适合由题库生成 |
| `verifier_inputs` | 默认省略 | Docker 验收容器可读的私有材料，放在候选工作区之外 |

### 容器、计量与报表

| 参数 | 类型或默认值 | 用法 |
| --- | --- | --- |
| `sandbox.image` | 完整配置的 Docker 模式必填 | 完整镜像 ID，格式 `sha256:` 加 64 位小写十六进制 |
| `sandbox.network` | 完整默认 `none` | `none` 离线，`relay` 模型 API 中继，`codex` Codex 模型通道。极简格式按用量配置决定 |
| `sandbox.host` / `remote_root` / `relay_port` | 主机默认 `local` | 完整格式可指定 `ssh://` 主机；后两项仅在 SSH 模式使用，分别配置远端暂存目录和中继端口 |
| `sandbox.devices` / `device_groups` | 默认无额外设备；权限组默认 `none` | 设备是 `/dev/…` 路径列表，权限组可设为 `auto` |
| `mounts` / `env` / `init_shell` | 默认省略 | 只读挂载用 `{source: /assets, target: /models}`；`env` 是字符串键值；`init_shell` 在命令前初始化环境 |
| `shm_size` / `pids_limit` / `tmpfs_exec` | 默认省略 | 共享内存如 `1g`，进程上限为 `64–65536`，临时目录执行权限为布尔值 |
| `usage.format` / `metering` | 默认按入口配置 | 记录原生日志格式，或选择 `openai-relay`、`anthropic-relay`、`gemini-relay` 采集请求用量 |
| `usage.provider` / `model` / `model_aliases` | 默认省略 | 指定计价渠道、日志未给出时的模型，或将日志模型名映射成实际模型名 |
| `usage.billing` / `price_tier` / `cache_write_ttl` | 默认省略 | 计费方式 `api`、`subscription`、`gateway`，以及已知价格档位和缓存写入期限 |
| `metrics` | 默认省略 | 数字指标可简写为 `score: higher`，或配置 `direction`、`label`、`format`、`unit`。数字格式可用 `g` 或带 0–8 位精度的 `f`、`g`、`%` 格式。验收 Agent 可用 `source: {tool: tests, metric: score}` 绑定离线工具指标 |
| `report_columns` | 默认按指标声明 | 可声明 `label`、`metric` 或 `pair`，可选 `format`。例如组合展示首步和末步的两个数字 |
| `report_agent` | 默认省略 | 开启容器内的报告 Agent 时需要 `image` 和 `model`。可选 `agent`（默认 `codex`）、`host` 和 `timeout`（默认 180 秒，范围 1–600） |

指标有 `direction`（`higher` 或 `lower`）才参与比较，省略方向时用于展示。详细示例见 [验收指南](verification.md)、[用量与价格](usage-and-pricing.md) 和 [任务指标与总表](configuration.md#任务指标与总表)。如果想在本机直接用 Codex 根据 `report.json` 生成自定义报告，操作见 [在本机用 Codex 出报告](remote-workflow-example.md#在本机用-codex-出报告)。

## 命令行参数

用 `cap-eval <命令> --help` 查看本机安装版本的参数。以下默认值以当前 V2 代码为准。

### 启动与预检

| 命令或参数 | 类型或默认值 | 用法 |
| --- | --- | --- |
| **`run CONFIG` / `check CONFIG`** | 位置参数，必填 | 输入配置文件路径。前者启动或续跑，后者检查并展开配置 |
| **`run/auto -o, --output, --run-dir DIR`** | 默认在配置目录下生成新的 `runs/` 子目录 | 指定归档位置，复用同目录表示续跑 |
| `run/auto --jobs N` | 通常为 `1`，动态分卡时默认按可执行主机数 | 并发槽数。固定卡组串行运行时用 `--jobs 1` |
| `run/auto --only CANDIDATE` | 默认执行全部，可重复 | 只执行指定候选，例如 `--only workflow --only raw-codex` |
| `run/auto --prepare-only` | 开关 | 冻结清单和输入，供检查或导入，同时跳过试次执行 |
| `run/auto --retry-infra` | 开关，与 `--prepare-only` 互斥 | 允许已耗尽自动重试次数的基础设施故障再试一次 |
| `check --json` | 开关 | 输出结构化的候选、任务、机器和预检问题 |
| `auto --tasks DIR --verifier PY` | 必填 | 免写 YAML 时指定任务目录和验收脚本 |
| `auto --workflow NAME=PY / --skill DIR` | 两者至少指定一个，均可重复 | 免写 YAML 时指定候选 |
| `auto --with-baseline / --harness / --image / --machine` | 基线默认关闭，宿主默认 `auto`，机器默认 `local` | 加裸基线、选宿主、指定镜像及执行机；多机可重复写 `--machine` |
| `auto --trusted-local-subscription` | 开关 | 复用可信本机候选的 CLI 订阅 |

### 报告、比较与归档

| 命令 | 位置参数 | 常用选项与默认值 |
| --- | --- | --- |
| `report` | 运行目录 | `--prices` 指定价格，`-o/--output` 写到单独目录，`--exploratory` 显示描述性差异，`--offline` 只重算 JSON |
| `report` 的报告 Agent | 运行目录 | `--agent codex\|claude-code` 配合 `--image`、`--model`，可选 `--host`。与 `--offline` 互斥 |
| `analyze-failures` | 运行目录 | `--image`、`--model` 必填。可选 `--harness`（`codex`）、`--host`、`--limit`（10，范围 1–100）、`--timeout`（120 秒，范围 1–600） |
| `compare` | 无 | 重复填写 `--arm LABEL=DIRECTORY:CANDIDATE`。默认第一组为基线，可用 `--baseline LABEL` 指定。可选 `--prices`、`--exploratory`、`-o/--output` |
| `usage` | 日志格式、日志文件 | `--provider`、`--model`、可重复的 `--model-alias REPORTED=ACTUAL`、`--price-tier`、`--cache-write-ttl`、`--billing`、`--partial`、`--prices`、`-o/--output` |
| `freeze-prices` | LiteLLM 价目文件 | `--model`（可重复）、`--as-of YYYY-MM-DD` 和 `-o/--output` 必填 |
| `import` | 运行目录、外部结果 JSON | 导入与运行清单匹配的外部结果 |
| `judge` | 运行目录 | `--task`、`--candidate`、`--repeat`、`--verdict pass\|fail`、`--evidence` 必填。证据可重复指定，另可填 `--reason` |

归档结构、用量格式、报告例子和跨运行比较规则，分别见 [CLI、报告与对比](cli-and-reports.md)、[用量与计价](usage-and-pricing.md) 和 [命令契约](configuration.md#三命令契约占位符与环境变量)。
