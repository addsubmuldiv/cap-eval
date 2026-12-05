# V2 参数参考

日常使用只需要 [README](../README.md) 中的三个部分（`candidates`、`tasks`、`verifier`）。需要查找某个可选参数、设置单题预算或扩展模型/环境/报告时，再读本篇。所有新项目使用同一份字段表；[配置指南](configuration.md) 有完整的使用示例。

## 可直接运行的示例

- [基础示例 eval.minimal.yaml](../examples/workflow/parameters/eval.minimal.yaml)：一个 Workflow，自动扫描题库并独立验收。
- [扩展示例 eval.extended.yaml](../examples/workflow/parameters/eval.extended.yaml)：在同一结构中增加第二个候选、参照 ID、项目预算、单题覆盖和交付指标。

```sh
cap-eval check examples/workflow/parameters/eval.extended.yaml
cap-eval run examples/workflow/parameters/eval.extended.yaml -o runs/parameters
```

两个示例都无需模型或 Docker。扩展示例的词数 Workflow 通过（计数 3），行数对照失败（计数 1）。只跑自己的候选时，直接修改列表；没有另一个需要选择的配置格式。

## 一、项目 YAML 参数

### 顶层字段与默认值

相对路径统一以主 `eval.yaml` 所在目录为基准，命令行 `auto` 的输入路径以当前工作目录为准。

| 参数 | 必填 / 默认值 | 用法 |
| --- | --- | --- |
| **`candidates`** | 必填，非空列表 | 被评测对象；见候选字段 |
| **`tasks`** | 必填，对象 | `directory` 自动发现，`entries` 显式配置或覆盖，`file` 引用同样结构 |
| **`verifier`** | 默认验收对象（也可逐题指定） | 选择 `kind: script / agent / manual / benchflow` |
| `profile` | 可选，`default` | 继承全局默认环境；没有全局配置文件则使用内置 `local-auto`。`none` 禁止继承 |
| `reference` | 可选候选 ID | 明确单次报告比较的参照方向，不影响执行或选择胜出者 |
| `harness` / `model` | `auto` / `auto` | 原生 CLI 和请求模型；可由 Profile 或单候选覆盖 |
| `defaults.cards` | 非负整数，`0` | 默认每题需要的加速卡数 |
| `defaults.timeout_seconds` | 正整数，`600` | 候选时间预算（秒） |
| `defaults.verifier_timeout_seconds` | 正整数，`60` | 验收时间预算（秒）；Profile 可覆盖 |
| `repeats` | 正整数，`1` | 每题对每个候选重复次数 |
| `infra_retries` | 非负整数，`1` | 基础设施故障额外尝试次数；验收脚本错误不重跑候选 |
| `schedule` | `balanced` | 交错轮换候选；`listed` 依照声明顺序 |
| `pricing` | `official` | 官方、`litellm` 或自定义价目快照 JSON |
| `cache_policy` | 省略，按观测记录 | `observed` 或 `trial_prefix` |
| `usage` | `{}` | 模型计量与计费设置，可单候选覆盖 |
| `pinned_files` | 可选文件路径列表 | 额外冻结的固定依赖 |
| `verifier_inputs` | 可选文件路径列表 | Docker 验收阶段专用私有输入 |
| `environment` | `{}` | 记录实验或环境元数据（不是注入的环境变量） |
| `adapter` / `adapter_overhead_seconds` | 可选 | 现有可信宿主适配器标识与额外准备/收尾预算，须符合其契约 |
| `pass_env` | 可选变量名列表 | 宿主进程向命令传递的变量名；不要在 YAML 里写密钥 |
| `metrics`、`report_columns`、`report_agent` | 可选 | 自定义观测指标与报告 |

框架内置值由软件 Profile、项目字段、单题/单候选配置逐级覆盖。已有归档使用冻结的实际执行计划，不受以后全局设置修改影响。

### candidates：候选条目

| 字段 | 用途 |
| --- | --- |
| `kind` | 必填：`skill`、`workflow`、`agent` 或 `benchflow` |
| `id` | 唯一候选 ID。Skill 可从 SKILL.md name 推导；裸 Agent 默认固定为 `raw-agent`；多个裸 Agent 或其他候选需要明确不同 ID |
| `path` | Skill 目录/入口文件；或单文件 Python Workflow |
| `command` | Workflow 原始命令参数数组，与 Workflow.path 二选一；Skill/Agent 也可显式提供所选 CLI 的完整命令 |
| `stdin` / `prompt_file` / `env` | Workflow 的可选输入适配：`stdin: prompt`、安全工作区相对文件名，或映射脚本原有环境变量 |
| `harness` | Skill/Agent 的 CLI，`auto`、`codex` 或 `claude-code`，默认继承 |
| `model` | 候选请求模型，可覆盖项目默认；自定义 Agent/Skill command 必须与明确指定的模型一致。若模型为 auto，会记录命令中的 `--model` |
| `trigger_mode` / `trigger` / `prompt_suffix` | Skill 默认 `explicit`；可用 `implicit` 检查自然触发。仅显式模式可追加提示 |
| `agent` | BenchFlow 候选的原生 agent 名称，例如 oracle；除 oracle/nop 外必须明确指定候选或项目 `model` |
| `artifact` | Workflow 或裸 Agent 的附加文件/目录快照，可用 `{artifact}` 引用 |
| `artifact_ref` | 可选展示版本标识；省略时自动生成，输入仍单独冻结 |
| `usage` / `environment` | 候选级计量设置与条件记录 |

候选命令必须保留自己原来的输入契约，CapEval 只负责传入参数与控制执行环境。见 [Workflow 黑盒接入](configuration.md#workflow-黑盒接入推荐)。

### tasks：题库与单题扩展

| 字段 | 用途 |
| --- | --- |
| `directory` | 自动发现目录下的题目；每个直接子目录需要 prompt.md 或显式 prompt 覆盖 |
| `entries` | 以题目 ID 为键的映射；可覆盖已发现题目，也可指定目录外题目 |
| `file` | 可选，指向包含同样 directory/entries 的 YAML，与这两项互斥；路径基准仍是主 eval.yaml |
| `entries.<id>.prompt` / `workspace` | 提示词文件和初始工作区。新增未发现题目时 prompt 必填；workspace 可省略 |
| `entries.<id>.cards` / `timeout_seconds` / `verifier_timeout_seconds` | 覆盖该题默认预算；BenchFlow 的 verifier_timeout_seconds 由原生题包管理，不允许在单题覆盖 |
| `entries.<id>.verifier` | 同一验收对象结构，覆盖项目验收方式 |
| `entries.<id>.resources` | 默认 `[]`；共享非空资源 ID 的试次在静态调度时互斥 |
| `entries.<id>.backend` / `benchflow_target` | 默认 command；使用 BenchFlow 时填写 backend: benchflow 与题包路径 |
| `entries.<id>.metrics` / `report_columns` | 追加单题指标和显示列；同名指标、列重复时报错 |
| `entries.<id>.environment` / `pinned_files` / `verifier_inputs` / `adapter` | 单题环境记录、固定依赖、独立验收私有材料及已有适配器 |
| 运行环境字段 | 参见下方；可逐题固定 Docker 镜像和宿主等静态条件 |

自动发现的题目可以在自己的 `task.yaml` 写相同的单题字段。`tasks.entries.<id>` 优先于该文件；指标和报告列不是静默覆盖，而是合并并检查重复。验收对象按项目、task.yaml、entries 顺序合并，同类型继承未覆盖字段，切换类型则清除原类型字段。镜像等运行环境参数按照合并后的字段统一判断，不受题目配置来源影响。

### verifier：验收对象

| 字段 | 用途 |
| --- | --- |
| `kind` | script、agent、manual、benchflow；项目默认必填，单题沿用同类型时可省略 |
| `path` / `command` | script 二选一：Python 脚本路径或任意验收命令参数数组。验收器写出结构化 verdict JSON，退出码不代替业务结果 |
| `rubric` | agent 审查标准文件；必填 |
| `tools` | agent 可选，名称到回归脚本路径的映射；启用混合验收 |
| `skills` | agent 可选，验收专用 Skill 路径列表 |
| `agent` / `model` / `runtime` / `usage` | Agent 验收基础设施，默认继承 Profile；本机仅限可信任务 |
| manual / benchflow | 只声明 kind；分别由人工和原生 BenchFlow 判定 |

项目级及逐题验收采用完全相同对象字段，见 [验收机制](verification.md)。

### Docker、机器与资源

通常统一写到 [软件 Profile](software-profiles.md)，只有需要项目特例时再覆盖。项目级及逐题静态覆盖使用相同字段（而非另写一套 sandbox YAML）。

| 参数 | 类型或默认值 | 用法 |
| --- | --- | --- |
| `image` | 可省略 | 标签或完整 SHA-256 镜像 ID；准备阶段解析、冻结实际镜像 |
| `machines` | `[local]` | 自动调度执行机列表，支持 ssh://；远端与 cards > 0 要求 Docker |
| `resource_wait_seconds` | `300` | 动态分卡等待健康空闲卡组的秒数 |
| `trusted_local_subscription` | `false` | 仅允许明确可信的本机原生 CLI／验收 Agent 复用订阅。Docker 禁止 |
| `mounts` / `env` / `init_shell` | 可省略 | 只读挂载、容器环境变量、初始化命令 |
| `shm_size` / `pids_limit` / `tmpfs_exec` | 可省略 | 共享内存（如 1g）、进程上限 64–65536、临时目录执行权限 |
| `host` / `remote_root` / `relay_port` | host 默认 local | 静态放置；可设 SSH 地址、远端暂存路径与中继端口 |
| `devices` / `device_groups` | 可省略 | 静态设备列表（/dev/…）与设备组权限；组可设 auto |
| `network` | 自动推导 | 由候选用量采集决定 none 或 relay；通常不要设置。显式指定时必须与推导结果一致 |

逐题 `image/host/devices` 等覆盖要求各任务使用 Docker，不与自动调度的多台 machines 或正数 cards 混用。请使用同一试题的相同环境以保证公平。详见 [运行环境、多机与动态分卡](runtime-and-scheduling.md)。

### 计量与自定义报告

| 参数 | 默认值 | 用法 |
| --- | --- | --- |
| `usage.format` / `metering` | 按入口/配置 | 记录原生日志格式，或选择 openai-relay、anthropic-relay、gemini-relay；原生 Agent 的自动 CLI 选择受这些字段约束，明确指定 API 中继时不会退回订阅；BenchFlow 不支持 CapEval API 中继 |
| `usage.provider` / `model` / `model_aliases` | 可省略 | 计价渠道、日志缺失时的模型和实际模型名映射 |
| `usage.billing` / `price_tier` / `cache_write_ttl` | 可省略 | api、subscription、gateway，价格档位与缓存写入期限；本机登录订阅与 API 中继互斥，明确声明第三方 `provider` 的订阅网关除外 |
| `metrics` | 可省略 | score: higher 或 direction/label/format/unit/source 声明；数值格式支持 g、0–8 位精度的 f/g/%；source 可绑定 Agent 回归工具指标 |
| `report_columns` | 按指标声明 | 可配置 label、metric 或 pair，及可选 format |
| `report_agent` | 可省略 | 容器报表 Agent 的完整镜像 ID、model；可选 agent（默认 codex）、host、timeout（默认 180 秒，1–600） |

指标只有在声明方向时才参与质量差异比较，否则只展示。查看 [用量与计价](usage-and-pricing.md)、[任务指标与总表](configuration.md#任务指标与总表)。旧项目 YAML 仍可读取，旧默认值保持原有行为；新生成配置统一采用本表。


## 命令行参数

用 `cap-eval <命令> --help` 查看本机安装版本的参数。以下默认值以当前 V2 代码为准。

### 启动与预检

| 命令或参数 | 类型或默认值 | 用法 |
| --- | --- | --- |
| **`run [CONFIG]` / `check [CONFIG]`** | 默认 ./eval.yaml | 输入配置文件路径。前者启动或续跑，后者检查并展开配置 |
| **`run/auto -o, --output, --run-dir DIR`** | 默认在配置目录下生成新的 `runs/` 子目录 | 指定归档位置，复用同目录表示续跑 |
| `run/auto --jobs N` | 通常为 `1`，动态分卡时默认按可执行主机数 | 并发槽数。固定卡组串行运行时用 `--jobs 1` |
| `run/auto --only CANDIDATE` | 默认执行全部，可重复 | 只执行指定候选，例如 `--only workflow --only raw-agent` |
| `run/auto --prepare-only` | 开关 | 冻结清单和输入，供检查或导入，同时跳过试次执行 |
| `run/auto --retry-infra` | 开关，与 `--prepare-only` 互斥 | 允许已耗尽自动重试次数的基础设施故障再试一次 |
| `check --json` | 开关 | 输出结构化的候选、任务、机器和预检问题 |
| `auto --tasks DIR --verifier PY` | 必填 | 免写 YAML 时指定任务目录和验收脚本 |
| `auto --workflow NAME=PY / --skill DIR` | 至少一个候选，均可重复 | 免写 YAML 时指定候选 |
| `auto --with-baseline / --harness / --image / --machine` | 基线默认关闭，宿主默认 `auto`，机器默认 `local` | 加裸基线、选宿主、指定镜像及执行机；多机可重复写 `--machine` |
| `run/auto/check --profile NAME` | 可选 | 覆盖项目 Profile，none 禁用继承 |
| `auto --dry-run / --write-config FILE` | 可选 | 不执行模型的预检；导出同一套项目 YAML，不覆盖已有文件。本机项目跨目录导出会将题目覆盖展开成绝对路径；Docker/宿主适配器项目在原目录导出 |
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
