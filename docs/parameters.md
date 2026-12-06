[← 返回首页](../README.md) · [配置指南](configuration.md) · [全局 Profile](software-profiles.md) · [CLI 与报告](cli-and-reports.md)

# 参数参考

日常使用只需要 [README](../README.md) 中的三个部分（`candidates`、`tasks`、`verifier`）。需要查找某个可选字段、设置单题预算或查阅命令行参数时，再查本篇；完整用法示例见 [配置指南](configuration.md)。

## 目录

- [可直接运行的示例](#可直接运行的示例)
- [一、项目 YAML 参数](#一项目-yaml-参数)
  - [顶层字段与默认值](#顶层字段与默认值)
  - [candidates：候选条目](#candidates候选条目)
  - [tasks：题库与单题扩展](#tasks题库与单题扩展)
  - [verifier：验收对象](#verifier验收对象)
  - [Docker、机器与资源](#docker机器与资源)
  - [计量与自定义报告](#计量与自定义报告)
- [二、命令行参数](#二命令行参数)
  - [启动与预检](#启动与预检)
  - [报告、比较与归档](#报告比较与归档)

---

## 可直接运行的示例

- [基础示例 eval.minimal.yaml](../examples/workflow/parameters/eval.minimal.yaml)：一个 Workflow，自动扫描题库并独立验收。
- [扩展示例 eval.extended.yaml](../examples/workflow/parameters/eval.extended.yaml)：在同一结构中增加第二个候选、对比基准、项目预算、单题覆盖和交付指标。

```sh
cap-eval check examples/workflow/parameters/eval.extended.yaml
cap-eval run examples/workflow/parameters/eval.extended.yaml -o runs/parameters
```

两个示例都无需模型或 Docker，直接在本机即可运行。

---

## 一、项目 YAML 参数

### 顶层字段与默认值

相对路径统一以主 `eval.yaml` 所在目录为基准；命令行 `cap-eval auto` 的输入路径以当前工作目录为准。

| 参数 | 必填 / 默认值 | 用法 |
| --- | --- | --- |
| **`candidates`** | 必填，非空列表 | 被评测对象列表，见下文候选字段 |
| **`tasks`** | 必填，对象 | `directory` 自动发现，`entries` 显式配置或覆盖，`file` 引用外部题库 YAML |
| **`verifier`** | 默认验收对象（也可逐题指定） | 选择 `kind: script / agent / benchflow` |
| `profile` | 可选，`default` | 继承全局默认环境；没有全局配置文件则使用内置 `local-auto`；`none` 禁止继承 |
| `reference` | 可选候选 ID | 指定单次报告里以谁作为对比基准，不影响执行 |
| `harness` | `auto` | 原生 CLI。请求模型由所选 Profile 的 `model` 提供 |
| `defaults.cards` | 非负整数，`0` | 默认每题需要的 GPU/NPU 卡数 |
| `defaults.timeout_seconds` | 正整数，`600` | 候选单轮时间预算（秒） |
| `defaults.verifier_timeout_seconds` | 正整数，`60` | 验收单轮时间预算（秒）；Profile 可覆盖 |
| `repeats` | 正整数，`1` | 每题对每个候选重复测试的轮数 |
| `infra_retries` | 非负整数，`1` | 环境或网络故障的额外重试次数；验收脚本报错不重跑候选 |
| `schedule` | `balanced` | `balanced` 交错轮换候选顺序；`listed` 按声明顺序执行 |
| `pricing` | `official` | `official`、`litellm` 或自定义价目表 JSON 路径 |
| `cache_policy` | 省略，按实际记录 | `observed`（按实际观测）或 `trial_prefix` |
| `usage` | `{}` | 模型用量统计与计费设置，可单候选覆盖 |
| `pinned_files` | 可选文件路径列表 | 额外需要锁定校验的依赖文件 |
| `verifier_inputs` | 可选文件路径列表 | Docker 验收阶段专用的私有输入材料（候选不可见） |
| `environment` | `{}` | 仅用于记录实验环境备注（不会注入为环境变量） |
| `adapter` / `adapter_overhead_seconds` | 可选 | 外部宿主适配器标识与额外准备/收尾时间预算 |
| `pass_env` | 可选变量名列表 | 向本机命令透传的宿主机环境变量名；不要在 YAML 里写密钥 |
| `metrics`、`report_columns`、`report_agent` | 可选 | 自定义业务指标、总表列与 AI 自动排版报表 |

### candidates：候选条目

| 字段 | 用途 |
| --- | --- |
| `kind` | 必填：`skill`、`workflow`、`agent` 或 `benchflow` |
| `id` | 唯一候选 ID。`skill` 可从 `SKILL.md` 的 `name` 推导；`agent` 默认固定为 `raw-agent`；多个裸 Agent 或其他类型需填不同 ID |
| `path` | Skill 目录或 `SKILL.md`；或单文件 Python Workflow 脚本 |
| `command` | Workflow 原始命令参数数组（与 `path` 二选一）；Skill/Agent 也可显式提供 CLI 完整命令 |
| `stdin` / `prompt_file` / `env` | Workflow 的输入适配：`stdin: prompt`、工作区相对输入文件名，或映射脚本原有环境变量 |
| `harness` | Skill/Agent 的 CLI：`auto`、`codex` 或 `claude-code` |
| `trigger_mode` / `trigger` / `prompt_suffix` | Skill 触发方式：默认 `explicit`（显式提示）；`implicit` 测试自然触发。`prompt_suffix` 仅显式模式可用 |
| `agent` | BenchFlow 候选的原生 agent 名称（如 `oracle`） |
| `artifact` | Workflow 或裸 Agent 的附加文件/目录快照，可用 `{artifact}` 引用 |
| `artifact_ref` | 可选展示版本号；省略时自动生成 |
| `usage` / `environment` | 候选级用量统计设置与环境备注 |

更多接入细节见 [Workflow 黑盒接入](configuration.md#workflow-黑盒接入推荐)。

### tasks：题库与单题扩展

| 字段 | 用途 |
| --- | --- |
| `directory` | 自动扫描目录下的直接子目录；每个子目录需有 `prompt.md` 或显式 `prompt` 覆盖 |
| `entries` | 按题目 ID 覆盖已发现题目，或补充目录外题目 |
| `file` | 可选，指向包含 `directory`/`entries` 的外部 YAML（与这两项互斥） |
| `entries.<id>.prompt` / `workspace` | 提示词文件和初始工作区路径。新增目录外题目时 `prompt` 必填；`workspace` 可省略 |
| `entries.<id>.cards` / `timeout_seconds` / `verifier_timeout_seconds` | 覆盖该题默认卡数和超时预算（BenchFlow 题目不允许覆盖 `verifier_timeout_seconds`） |
| `entries.<id>.verifier` | 单题验收配置，结构与顶层 `verifier` 相同 |
| `entries.<id>.distributed` | 多机任务同时申请的节点数 `nodes`、每节点设备数 `devices_per_node` 及设备类型 `accelerator`。CPU 任务填 `cpu` 和 0 个设备。见[多机配置](runtime-and-scheduling.md) |
| `entries.<id>.resources` | 默认 `[]`；共享非空资源名时在静态调度下互斥排队 |
| `entries.<id>.backend` / `benchflow_target` | 默认 `command`；使用 BenchFlow 时填 `backend: benchflow` 与题包路径 |
| `entries.<id>.metrics` / `report_columns` | 追加单题指标和报告列；同名重复时报错 |
| `entries.<id>.environment` / `pinned_files` / `verifier_inputs` / `adapter` | 单题备注、锁定依赖、验收私有材料与适配器 |
| 静态运行环境字段 | 见下方“Docker、机器与资源”，可逐题固定镜像和执行机 |

自动发现的题目也可以在题目录下放 `task.yaml`，写法与 `tasks.entries.<id>` 相同（`tasks.entries.<id>` 优先级更高）。

### verifier：验收对象

| 字段 | 用途 |
| --- | --- |
| `kind` | `script`、`agent`、`benchflow`；项目默认必填，单题沿用同类型时可省略 |
| `path` / `command` | `script` 二选一：Python 脚本路径或任意验收命令数组；需写出结构化判决 JSON |
| `rubric` | `agent` 验收标准文件（必填） |
| `tools` | `agent` 可选，名称到检查脚本路径的映射（启用“先脚本后 Agent”混合验收） |
| `skills` | `agent` 可选，验收专用 Skill 路径列表 |
| `agent` / `runtime` / `usage` | Agent 验收使用的 CLI、运行环境与计费设置。验收模型在 Profile 的 `reviewer.model` 中设置 |
| `benchflow` | 只需声明 `kind` |

详细契约见 [验收机制指南](verification.md)。

### Docker、机器与资源

通常统一写到 [全局环境配置（Profile）](software-profiles.md)，只在需要项目或单题特例时写在这里：

| 参数 | 类型或默认值 | 用法 |
| --- | --- | --- |
| `image` | 可省略 | Docker 镜像标签或完整 SHA-256 ID；运行前自动解析并锁定 |
| `machines` | `[local]` | 自动调度执行机列表，支持 `ssh://`；远端或 `cards > 0` 要求 Docker |
| `resource_wait_seconds` | `300` | 自动分卡时等待空闲卡组的最长秒数 |
| `trusted_local_subscription` | `false` | 是否允许明确可信的本机进程复用 CLI 登录订阅（Docker 模式禁止） |
| `mounts` / `env` / `init_shell` | 可省略 | 只读挂载目录、容器环境变量、容器启动初始化脚本 |
| `shm_size` / `pids_limit` / `tmpfs_exec` | 可省略 | 共享内存（如 `1g`）、进程上限（64–65536）、临时目录执行权限 |
| `host` / `remote_root` / `relay_port` | `host` 默认 `local`，SSH 默认每用户私有工作目录和自动分配的转发端口 | 可指定 SSH 地址、远端工作目录和固定端口 |
| `devices` / `device_groups` | 可省略 | 静态固定设备列表（`/dev/...`）与设备组权限（组可设 `auto`） |
| `network` | 自动推导 | 根据用量采集自动选择 `none` 或 `relay`，通常不用手动填 |

详见 [运行环境、多机与动态分卡](runtime-and-scheduling.md)。

### 计量与自定义报告

| 参数 | 默认值 | 用法 |
| --- | --- | --- |
| `usage.format` / `metering` | 按入口/配置 | 原生日志格式，或选 `openai-relay` / `anthropic-relay` / `gemini-relay` |
| `usage.provider` / `model` / `model_aliases` | 可省略 | 计价渠道、缺省模型名以及代理模型名映射 |
| `usage.billing` / `price_tier` / `cache_write_ttl` | 可省略 | `api` / `subscription` / `gateway`，价格档位与缓存写入 TTL |
| `metrics` | 可省略 | 业务指标声明（如 `score: higher`），支持 `direction`、`label`、`format`、`unit`、`source` |
| `report_columns` | 按指标声明 | 自定义总表列，支持 `label`、`metric` 或 `pair`，及 `format` |
| `report_agent` | 可省略 | 此处配置项目的容器报告 Agent，与 Profile 的 `report_agent` 互斥。Windows 本机报告的独立模型与凭证见[全局环境配置](software-profiles.md#示例团队共享配置)。容器 AI 报表使用 Profile 的模型。需指定完整镜像 ID，可选 `agent`（默认 `codex`）、`host`、`timeout`（默认 180 秒） |

详见 [Token 用量与费用核算](usage-and-pricing.md) 和 [任务指标与总表](configuration.md#任务指标与总表)。

---

## 二、命令行参数

用 `cap-eval <命令> --help` 可查看本机版本的完整参数说明。

### 启动与预检

| 命令或参数 | 类型或默认值 | 用法 |
| --- | --- | --- |
| `init DIR [--template NAME]` | 默认 `script` | 创建可运行的示例，可选 `skill`、`agent` 或 `hybrid` |
| `config init / show / use NAME / check` | 全局 Profile | `show` 和 `check` 可加 `--profile NAME`，`check --json` 输出诊断 |
| `ui [WORKSPACE]` | 默认当前目录 | 用 `--config`、`--runs-dir` 指定配置和归档目录，`--host`、`--port` 设置监听地址。修改操作需用本机回环地址访问，其他地址只读。`--no-browser` 跳过自动打开网页 |
| **`run [CONFIG]` / `check [CONFIG]`** | 默认 `./eval.yaml` | 接受 YAML 路径或包含 `eval.yaml` 的项目目录。前者启动或续跑评测，后者检查配置与环境 |
| **`run/auto -o, --output, --run-dir DIR`** | 默认在配置目录下新建 `runs/` 子目录 | 指定输出目录；复用同一个目录会自动断点续跑 |
| `run/auto --jobs N` | 默认 `1`（多机分卡默认等于机器数） | 并发槽位数；固定卡组串行跑时请用 `--jobs 1` |
| `run/auto/check --only CANDIDATE` | 默认检查或执行全部，可重复 | 只检查指定候选的运行环境，`run/auto` 也只执行这些候选。例如 `--only workflow` |
| `run/auto --prepare-only` | 开关 | 只锁定版本和输入快照，不实际执行 |
| `run/auto --retry-infra` | 开关（与 `--prepare-only` 互斥） | 修复环境/网络后，仅重跑之前遇到 `infra_error` 的轮次 |
| `check --json` / `auto --dry-run --json` | 开关 | 输出结构化预检结果，便于接入 CI |
| `auto --tasks DIR --verifier PY` | 必填 | 免写 YAML 时指定题库目录和验收脚本 |
| `auto --workflow NAME=PY / --skill DIR` | 至少一个候选，可重复 | 免写 YAML 时指定被测候选 |
| `auto --with-baseline / --harness / --image / --machine` | 基线默认关闭，CLI 默认 `auto`，机器默认 `local` | 加上裸 Agent 对照组、选 CLI、指定镜像及执行机 |
| `run/auto/check --profile NAME` | 可选 | 临时覆盖 Profile，`none` 表示不继承 |
| `auto --dry-run / --write-config FILE` | 可选 | `--dry-run` 只做免费预检。`--write-config` 在通过后导出标准 YAML，目标必须是新文件 |
| `auto --trusted-local-subscription` | 开关 | 允许可信本机候选复用 CLI 登录订阅 |

### 报告、比较与归档

| 命令 | 位置参数 | 常用选项与默认值 |
| --- | --- | --- |
| `report` | 运行目录 | `--prices` 重算价格，`-o/--output` 输出到新目录，`--exploratory` 显示参考差值，`--offline` 只重算 JSON，`--standard` 刷新 JSON 和标准 Markdown（跳过报告 Agent） |
| `report`（AI 报表） | 运行目录 | `--agent codex\|claude-code` 配合 `--image`、`--model`，可选 `--host`（与 `--offline`、`--standard` 互斥） |
| `analyze-failures` | 运行目录 | `--image`、`--model` 必填；可选 `--harness`、`--host`、`--limit`（默认 10）、`--timeout`（默认 120 秒） |
| `compare` | 无 | 重复填写 `--arm LABEL=DIR:CANDIDATE`，可用 `--baseline LABEL` 指定基准；支持 `--prices`、`--exploratory`、`-o` |
| `usage` | 日志格式、日志文件 | `--provider`、`--model`、`--model-alias REPORTED=ACTUAL`、`--price-tier`、`--cache-write-ttl`、`--billing`、`--partial`、`--prices`、`-o` |
| `freeze-prices` | LiteLLM 价目文件 | `--model`（可重复）、`--as-of YYYY-MM-DD`、`-o/--output` 必填 |
| `import` | 运行目录、结果 JSON | 向 `--prepare-only` 建好的目录导入外部运行结果 |

### 启动端环境变量

| 变量 | 用途 |
| --- | --- |
| `CAP_EVAL_CONFIG` / `CAP_EVAL_SECRETS_DIR` | 全局 Profile 文件 / 本机保存凭证的目录 |
| `CAP_EVAL_CODEX_AUTH_FILE` / `CAP_EVAL_CLAUDE_AUTH_FILE` | 可信本机订阅模式下分别指定 Codex 或 Claude Code 的登录凭证文件 |
| `CAP_EVAL_SSH_KNOWN_HOSTS` | 密码方式连接训练节点时使用的可信 SSH 主机密钥文件 |
| `OPENAI_API_KEY` / `OPENAI_BASE_URL` | 在启动端配置 OpenAI 兼容代理的凭证和可选服务地址 |
| `ANTHROPIC_API_KEY` / `ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_BASE_URL` | 在启动端配置 Anthropic 兼容代理的凭证和可选服务地址 |
| `GEMINI_API_KEY` / `GOOGLE_API_KEY` / `GEMINI_BASE_URL` | 在启动端配置 Gemini 代理的凭证和可选服务地址 |
| `CAP_EVAL_BENCHFLOW_BIN` | 指定 BenchFlow CLI 的路径 |
| `CAP_EVAL_HTTPS_PROXY` | Codex HTTPS 桥接的上游 HTTP 代理地址，URL 不带凭证 |

归档目录结构、指标解读与跨运行对比规则见 [CLI 参考、报告与对比](cli-and-reports.md)，命令占位符与环境变量见 [命令契约](configuration.md#三命令契约占位符与环境变量)。
