# CapEval

CapEval 比较同一批任务上不同 Agent、Skill 和 Workflow 的完成情况、耗时和 token 消耗。候选接收同一份任务描述，任务方提供验收入口。

## 源码目录

| 目录 | 职责 |
| --- | --- |
| [`cap_eval/planning/`](cap_eval/planning/) | 读取配置、预检、冻结任务清单 |
| [`cap_eval/execution/`](cap_eval/execution/) | 调度试次、执行候选和验收、导入结果 |
| [`cap_eval/sandbox/`](cap_eval/sandbox/) | 容器隔离、SSH、模型中继和加速卡租约 |
| [`cap_eval/reporting/`](cap_eval/reporting/) | 报告、对照条件与统计 |
| [`cap_eval/accounting/`](cap_eval/accounting/) | 原生用量、计量协议和定价 |
| [`cap_eval/adapters/`](cap_eval/adapters/) | 外部评测适配器契约和 BenchFlow 后端 |

命令行入口在 [`cap_eval/cli.py`](cap_eval/cli.py)。具体题库与宿主脚本分别在 [`benchmarks/`](benchmarks/) 和 [`scripts/`](scripts/)。

## 运行与报告

通用命令评测只需要任务输入、候选入口和验收命令。仓库里的 A2、FSDP 题库及其宿主适配器仅在运行对应配置时使用。

### 只填候选、题库与验收脚本

```yaml
workflows:
  - name: review
    path: ./workflows/review.py
tasks: ./tasks
verifier: ./verify.py
```

将每道题的提示保存为 `tasks/<题目 ID>/prompt.md`。需要初始文件时放进该题的 `workspace/`，也可用 `task.yaml` 覆盖候选或验收超时。Skill 可用 `skills: [./skills/review]`，名称从 `SKILL.md` 读取。需要裸基线时加 `baseline: true`。本机进程适合试跑，正式隔离可用已安装的 Docker 镜像。

```text
cap-eval check eval.yaml
cap-eval run eval.yaml -o runs/review
cap-eval auto --workflow review=./workflows/review.py --tasks ./tasks --verifier ./verify.py
```

`check --json` 提供机器可读的诊断。极简配置中的 `image` 可写标签，准备时固定镜像 ID，本次归档续跑时继续使用该 ID。完整配置照常使用。阶段规划参见 [V2 接口方案](V2-INTERFACE-DESIGN.md)。

原生候选默认使用宿主 API 中继。如果任务及候选可信，可在本机进程模式显式设置 `trusted_local_subscription: true`，或传入 `--trusted-local-subscription`，以复用已登录的订阅。认证文件只在运行期间复制到临时会话目录，候选进程可读取该目录。可用 `CAP_EVAL_CODEX_AUTH_FILE` 或 `CAP_EVAL_CLAUDE_AUTH_FILE` 指定相应文件。极简 Docker 配置使用 API 中继，由宿主持有真实凭证。

Windows 本机的极简配置让 Codex 自动优先使用可用的 MXC 沙箱，工作区内的文件可由候选编辑。

### 独立验收 Agent

在 Linux Docker 环境中，可为需要代码审查的题库配置独立验收 Agent。镜像需提供所选 CLI 和检查脚本所需的运行环境。以下配置替换极简清单中的脚本式 `verifier`。

```yaml
verifier:
  agent: codex
  rubric: ./acceptance.md
  skills: [./review-skills/code-review]
  tools:
    tests: ./verify.py
```

每道题可用自己的 `acceptance.md` 补充标准。工具先在离线容器里做必过检查。检查通过后，Agent 从另一容器读取交付物和检查结果，可引用代码路径或 `tool:tests`。证据不足时记录待复核。验收标准、Skill、工具和指定模型随计划冻结，验收用量和耗时单独归档。验收配置发生变化会影响正式对比。

### 多机和动态分卡

```yaml
machines: [local, "ssh://train-02"]
image: eval-training:v1
defaults:
  cards: 2
resource_wait_seconds: 300
```

`ssh://train-02` 可以引用本机 SSH 配置中的别名。先用 `check` 查看可达机器、镜像摘要和空闲卡。密码登录在运行终端由 SSH 处理。自动分卡要求在 Linux Docker 执行机上安装相应驱动和 `npu-smi` 或 `nvidia-smi`，镜像也需要能验证分到的设备。预检遇到镜像不一致时会排除该机器，续跑仍使用清单固定的镜像 ID。

使用容器的极简配置可以在顶层设置 `shm_size`、`pids_limit`、`tmpfs_exec`、`init_shell` 和 `env`。设备探针和执行阶段使用相同的容器设置。例如镜像需要加载 CANN 环境时，可以把环境脚本放在镜像或只读挂载中，并设置 `init_shell: ". /usr/local/Ascend/ascend-toolkit/set_env.sh"`。镜像需要提供 `/bin/bash`，脚本退出成功后才启动探针或任务命令。

Windows 等无法使用 OpenSSH 连接复用的客户端，可用 `python -m pip install -e '.[ssh]'` 启用交互式密码会话。会话先核对已有的主机密钥。密码只在终端输入，后续命令与转发复用同一条连接。

需要更多卡的任务优先等待同机整组。可在题目的 `task.yaml` 覆盖 `cards`。CapEval 在宿主上持有跨进程租约，并用独立的远端中继端口运行每次尝试。没有指定 `--jobs` 时，多机默认使用与可执行机器数相同的并发上限。等待超时的试验列在 `resource-wait.json`，之后可续跑。断线后续跑同一归档会按 `resource-leases.json` 核对本轮宿主身份与 Docker 容器。如果 Docker 创建结果不明确，终端会列出仍待回收的租约和待确认的容器名称。恢复原宿主的 Docker 连接后，用同一份配置和输出目录续跑，CapEval 会核对并清理关联容器。创建结果仍无法确认时，宿主继续保留占用。尝试记录包含实际设备和驱动，正式对比会核对这些条件。

### 完整配置

```text
python -m pip install -e .
cap-eval run <eval.yaml> -o <run-dir>
cap-eval report <run-dir>
```

运行目录包含固定的 `manifest.json`、逐次试验和 `report.json`、`report.md`。重用同一目录会核对配置、输入和声明的文件摘要。需要在修复环境后重跑无效试验时，使用 `run --retry-infra`。曾经失败且已有效验收的试验仍保留。

报告分别列出候选执行和验收耗时。受控 Docker、A2 和 FSDP 还记录环境准备、Agent 执行与收尾。普通宿主命令只能测量整个命令的耗时。逐题通过率的分母为通过或失败的有效验收次数，环境故障、待验收和未执行的轮次另列。报告用正常交付且通过的轮次计算耗时中位数，用全部候选尝试（包括失败和重试）计算每次通过消耗的 token、费用和时间。

- `run --prepare-only` 创建固定的清单和初始输入。
- `import <run-dir> <results.json>` 导入该清单下的外部运行。结果文件包含 `manifest_fingerprint` 和 `records`。每条记录提供 `task_id`、`candidate_id`、`repeat`、`verdict` 及可选的 `usage` 和 `evidence`。
- `judge <run-dir> --task <id> --candidate <id> --repeat 1 --verdict pass --evidence <file>` 为待人工验收的试验录入结果。

命令候选在该次试验的工作目录运行。任务提示在 `CAP_EVAL_PROMPT_FILE`，用量写到 `CAP_EVAL_USAGE_FILE`。独立验收命令向 `CAP_EVAL_VERDICT_FILE` 写入 `{"verdict":"pass"}` 或 `{"verdict":"fail"}`。环境异常可返回 `infra_error`。用量按模型提供 `input_tokens` 和 `output_tokens`，并用 `coverage` 标注 `complete`、`partial` 或 `unknown`。

宿主中继把网关返回的输入明细保存在逐请求账本的 `input_usage` 中。报告只将输入总量和缓存读取量都已知的请求计入命中率，用这些请求的缓存读取 token 总数除以输入 token 总数，并列出分母。缓存写入量单独统计，网关未返回的字段保留为未知。

宿主适配器用 `usage.provenance` 声明计量来源。中继账本使用 `host_relay`，从 CLI 日志读取的用量使用 `native_cli`，控制器确认未调用模型时使用 `host_controller` 并记录 `requests: 0`。验收器用 `evidence_trust` 标注证据为 `independent`、`mixed` 或 `cooperative`。题库可以在原始回执里保留自己的诊断字段。

### 实验环境怎样准备

通用命令任务可直接指定已经安装的 Linux Docker 镜像。镜像里要有候选和验收命令所需的解释器、CLI 和依赖。先构建或拉取一次，用 `docker image inspect --format '{{.Id}}' IMAGE` 取得完整镜像 ID，再写入配置。运行时复用镜像层，每个候选、轮次和验收阶段各起一个容器，使用独立的 HOME 和临时目录。候选可写本轮工作区，验收器只读该工作区，使用自己的输出目录。

A2 启动 Agent 之前会在同一镜像、挂载和卡上实际计算一个小张量，并检查 Triton 后端。即使利用率为零，已有容器也可能独占设备。驱动返回的占用错误会记入环境故障。候选和验收前后都会核对设备、Python 和实际加载的运行库。回执标明哪些依赖只抽查了部分文件，跨运行报告会据此限制结论。使用 A2 的 `--sandbox host` 排查部署问题时，移除配置中的 `adapter: a2`，让这次宿主运行按探索性结果处理。

```yaml
sandbox:
  image: "sha256:<替换为本机镜像的完整 ID>"
  network: none
schedule: balanced
repeats: 3
```

`network: none` 适合离线任务。需要调用模型的阶段可用 `relay` 和对应的 `usage.metering`，或为 Codex 配置 `codex` 模型通道。验收容器关闭网络。A2/FSDP 适配器还会只读挂载宿主已部署的 CANN、专用 Python 及任务依赖，按任务分配设备。宿主升级这些依赖后需要重新核验。普通宿主命令也使用逐轮 HOME，但仍能访问宿主文件系统，适合本地调试。

A2 的 Anthropic 模型请求由适配器自己的 SSH 中继计量。A2 使用 `--gateway native` 或 FSDP 使用 Codex 订阅时，CapEval 读取 CLI 的用量记录。此时省略 `usage.metering`，可以用 `usage.format: codex` 指定日志格式。

通用 Docker 记录实际 Docker 主机、体系结构、核数、内存和内核。验收器从自己的临时目录启动，通过 `CAP_EVAL_WORKSPACE` 或 `{workspace}` 读取交付物。把验收入口、私有用例和参考答案放在候选工作区之外。任务可用 `verifier_inputs: [private/expected.json]` 声明只有验收容器能读取的文件。使用 `pass_env` 传入额外变量时，回执只列变量名，报告会提示两次运行的变量值未经核实。若线程数等参数必须相同，可把它们固定在镜像或命令参数里。

候选可用 `model` 覆盖实验默认模型，用 `artifact` 固定本地文件或目录。目录内容进入清单摘要和每轮快照。对支持的 Codex、Claude Code 宿主，`kind: skill` 的单个 Skill 包会安装到该轮的技能目录。显式触发提示写在候选的 `prompt_suffix`，同时设置 `trigger_mode: explicit`。隐式组会检查公共提示中是否包含本地 Skill 的显式调用标记，也可用 `trigger` 声明其他触发词。每轮归档交给候选的公共提示及摘要。Claude Code 的结构化轨迹中，所选 Skill 的调用和成功回执能够按 ID 对上时才确认触发；只有安装记录的轮次保留为未知。

默认调度会在任务和轮次间轮换哪个候选先跑。`schedule: listed` 按清单顺序执行；`cache_policy: trial_prefix` 会在每次尝试的提示开头加入唯一编号，供应商仍可能复用公共系统前缀。用 `--jobs N` 开启并发时，任务可在 `resources` 中声明占用的卡或设备组。共享资源的任务互斥，`resources: []` 的任务可并行，未声明资源的任务独占当前运行。各次独立发起的实验应另行协调机器占用。

### 复用已有基线

新配置里的候选可声明 `kind`（`native`、`skill`、`workflow`）、`harness`（如 `codex`）和 `trigger_mode`（`explicit` 或 `implicit`）。在已有基线上试新版 Workflow 时，单独执行新版，再把两次归档交给 `compare`。

```text
cap-eval run benchmarks/fsdp-onboarding/eval.local.yaml --only mindspeed-workflow -o runs/new
cap-eval compare --arm raw=runs/baseline:raw-codex --arm workflow=runs/new:mindspeed-workflow --baseline raw --prices litellm -o runs/comparison
```

`--only` 可重复，运行记录会标明实际选了哪些候选。`compare` 核对任务输入、验收程序、实际隔离环境、请求档位和重试预算。换用轻量 reviewer 模型时，照样比较通过率、耗时和同币种、同价目表下的费用；直接比较 token 差值要求实际模型组合相同。报告列出实测模型、逐题回归、通过率的 95% 区间，以及重复 k 次中至少一次通过和全部通过的比例。

旧归档、普通宿主命令、外部手填结果，以及依赖训练进程自行观测的指标，会注明相应限制。可给 `report` 或 `compare` 加 `--exploratory` 查看描述性差值。正式对照缺少证据或存在条件冲突时，`compare` 保留报告并返回 2。单次通过或小样本上的优势仍需要结合任务重要性判断。

若验收器返回业务指标，可在任务清单里提前声明方向，例如 `metrics: {speedup: higher, max_abs_error: lower}`。两个候选在该题的有效轮次都测到这些指标后，报告才用它们判断质量回退以及通过率、费用、耗时之间的取舍。实际模型未知时，报告保留已测 token，注明模型名来自请求，并留空依赖模型身份的费用估值。

## 原生用量和费用

`cap-eval usage <format> <file>` 读取单次试验的原生输出。它保存原始用量字段和已知的模型、请求 ID、时间及档位，再换算成普通输入、缓存读写和输出。推理 token 按来源的定义归入输出。在命令候选的 `usage.format` 中指定格式，`run` 会读取候选的标准输出。候选原有的 `CAP_EVAL_USAGE_FILE` 仍可作为计量来源。

| 格式 | 文件内容 |
| --- | --- |
| `codex` | `codex exec --json` 的 JSONL，或含 `token_usage_record` 的会话 JSONL。前者取最新累计量，后者按响应 ID 读取单次请求。 |
| `claude-code` | `claude -p --output-format json` 或 `--output-format stream-json --verbose`。优先使用最终 `modelUsage`，包含子 Agent。中断时，可从逐消息记录恢复已看到的输入和缓存量。 |
| `openai-api`、`anthropic-api` | 试验的 Chat Completions、Responses 或 Messages API 响应，支持 JSON、JSONL 和带用量的流式事件。 |
| `opencode` | `opencode session export` 的 JSON，或 `opencode run --format json` 的逐步记录。只有逐步记录时标记为部分覆盖。 |
| `cursor-sdk` | 单次运行的 SDK 导出，包含 `usage`，也可附上 `getUsage()` 返回的 `cost`。 |
| `copilot-sdk` | 运行中保存的 `assistant.usage` 和 `session.idle` 事件，可追加 `session.usage.getMetrics` 的结果以保留额度。 |
| `gemini-cli`、`antigravity-cli` | Gemini CLI 的 JSON 或 stream-json 统计，Antigravity CLI 的最终 `result.usage`。 |
| `grok-build`、`pi` | Grok headless JSON 或 streaming-json 的最终用量，Pi 的 `--mode json` 消息事件。 |

CLI 输出可能已经包含整场会话的累计量。每次试验应使用新会话，或提供限定在本次试验的逐请求记录。需要将外部结果导入时，可在原有 `import` 记录里写 `"native_usage": {"format": "claude-code", "file": "claude.jsonl", "provider": "zhipu"}`。文件路径相对于导入清单，原文件随记录一起归档。

### Claude Code 使用 GLM

`format` 决定怎样取数，`provider` 指定计价渠道。可以在整个评测或单个候选上配置 `usage`。别名映射保留上游返回的原名，计价使用映射后的实际模型。

```yaml
pricing: official
usage:
  format: claude-code
  metering: anthropic-relay
  provider: zhipu
  billing: subscription
  model_aliases:
    claude-sonnet-4-6: glm-5.3
```

宿主计量支持 `anthropic-relay`（Messages）、`openai-relay`（Chat Completions 和 Responses）及 `gemini-relay`（generateContent）。代理按请求记录上游用量和耗时，流式响应另记首个内容 token 的延迟。并发请求的等待时间取各区间的并集。上游明确声明不计费的拒绝可以和后续成功请求一起完整结算；只有 HTTP 错误码、缺 usage 或流中断时会注明缺口。订阅扣费、客户端估算和按冻结价目表换算的 API 金额有各自的来源。缓存明细未返回时留空。

```powershell
cap-eval usage claude-code claude.jsonl --provider zhipu --model-alias claude-sonnet-4-6=glm-5.3 --prices official
```

智谱国内按量价用 `zhipu`，Z.ai 的美元价用 `zai`。如果该次调用消耗的是 GLM Coding Plan 额度，按量价算出的金额表示 API 等价费用，套餐实际支出以订阅或扣费记录为准。Claude Code 给出的估价留在回报金额栏。 [智谱按量价](https://docs.bigmodel.cn/cn/guide/start/pricing) · [智谱 Claude Code 配置](https://docs.bigmodel.cn/cn/guide/develop/claude) · [Z.ai 价目](https://docs.z.ai/guides/overview/pricing)

### 选择价格快照

`pricing: litellm` 采用随包固定的 LiteLLM 模型价目，支持不同上下文长度、服务档位和缓存写入时长。计价先按每个请求区分未缓存输入、缓存读取、缓存写入和输出，再汇总金额。推理 token 已包含在输出中。日志缺少服务档位时，报告注明有多少条按标准档估算。会话汇总可能横跨上下文价格阈值，这类记录保留 token 数，费用列显示缺口。[固定版本的 LiteLLM 价目](https://github.com/BerriAI/litellm/blob/763e8cd56db62fc1e422ac65bde5a4fc4773c43a/model_prices_and_context_window.json)

```text
cap-eval report runs/baseline --prices litellm -o runs/repriced
cap-eval freeze-prices model_prices_and_context_window.json --model gpt-6-luna --as-of 2026-12-01 -o prices.json
```

第一条命令将新报告写在原归档以外。第二条命令从本地价目文件提取指定模型，将来源摘要和单价写入快照。模型名能唯一对应公开渠道时，可以用公开单价估算 API 等价费用。若明确指定了第三方网关，则使用该网关自己的价目。已计价小计、完整估值和客户端或平台回报的扣费、额度各自列出。

`pricing: official` 把内置价目固定在新运行的清单里，`report` 可以离线重算。也可以指定自己的 JSON 价目文件，用于第三方网关、合同价和其它模型。费率按百万 token 填写，币种分别汇总。价目包含渠道、来源、日期和每个模型的计价规则。

```json
{
  "version": 1,
  "as_of": "2026-11-30",
  "providers": {
    "my-gateway": {
      "currency": "CNY",
      "source": "合同费率",
      "models": {
        "glm-5.3": [{"input": "8", "cache_read": "2", "cache_write": "8", "output": "28"}]
      }
    }
  }
}
```

同一模型可以有多条规则。规则按顺序检查，可指定 `tier`、`min_input_tokens`、`max_input_tokens`、`min_output_tokens` 和 `max_output_tokens`，下限包含、上限不包含。不同缓存写入时长用 `"cache_write": {"5m": 13, "1h": 26}` 表达。已知整个试验使用同一写入时长时可以设置 `usage.cache_write_ttl`，单次请求已有拆分时保留拆分。

内置价目包含智谱 GLM 的请求长度档位、DeepSeek 的北京时间峰谷价和 Kimi 的缓存写入价，也包含部分 OpenAI、Anthropic 模型。DeepSeek 逐请求自动判档使用快照中的节假日，已知统一档位也可声明 `usage.price_tier`。Kimi 的 Messages 用量可提供缓存写入时长，Chat Completions 导出可在每条响应旁附上 `headers` 里的两个 `Msh-Usage-Cache-Write-Tokens-*` 字段。分档所需的请求记录或 TTL 缺失时，费用栏显示已能计价的部分。 [DeepSeek 价目](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/) · [Kimi 模型费率](https://www.kimi.com/resources/model-api) · [Kimi 缓存字段](https://platform.kimi.com/docs/guide/context-caching)

`cap-eval report <run-dir> --prices <file>` 用另一份快照估算，报告保存使用的价目和摘要。费用汇总保留失败、超时、重试和独立验收的已观测消耗。模型 token 费用估算、平台回报金额和订阅额度分别保留来源。旧归档缺少的用量明细仍标为未知。

## BenchFlow 文件任务

在有 Docker 的 Linux 环境安装 BenchFlow 0.9.3，然后运行示例配置。

```sh
bench --version
cap-eval run benchmarks/files/benchflow.yaml -o runs/benchflow-files
```

可用 `CAP_EVAL_BENCHFLOW_BIN` 指定其可执行文件。示例中 `oracle` 写出订单汇总，`nop` 保留初始状态，由独立验收器给出对应结果。BenchFlow 任务包管理其原生验收时限。命令任务使用 CapEval 配置中的 `verifier_timeout_seconds`。

## A2 算子对比

`benchmarks/a2/eval.yaml` 固定了 MindSpeed-Agent、CANN Bot 的版本和共同的 FP16 BiasReLU 任务。运行前在目标主机的专用目录准备下列内容。

- 将本项目的 `benchmarks/a2/`、`scripts/a2-host.sh`、`scripts/a2_container.py`、`scripts/a2_runtime.py`、`cap_eval/__init__.py`、`cap_eval/sandbox/__init__.py` 和 `cap_eval/sandbox/sandbox_network.py` 按相对路径同步到 `payload/`。适配器会核对两端文件摘要。
- `sources/` 包含 `mindspeed`、`cannbot`、`cannbot-skills` 和 `cannbot-knowledge` 四个 Git 仓库。受控运行会用 `git archive` 提取该候选所需的固定提交，给每轮单独的副本。
- `venv/bin/python` 可导入 PyTorch、torch_npu、Triton-Ascend、PyYAML 和 requests。`node-tools/node_modules/.bin/claude` 为 Claude Code 2.1.332。运行环境需要 Node、Git、jq、C++ 编译器和与其兼容的运行库。专用工具可放在 `bin/`，兼容运行库可放在 `host-libs/`。同时安装通用 Triton 和 Triton-Ascend 时，先安装 PyTorch 及其依赖，最后安装 Triton-Ascend，再检查可导入昇腾后端。

在启动端设置 `CAP_EVAL_A2_TARGET`、`CAP_EVAL_A2_ROOT` 和 `CAP_EVAL_A2_DEVICE`。按需设置 `CAP_EVAL_A2_SSH_PORT` 和机器已允许的 `CAP_EVAL_A2_RELAY_PORT`，默认分别为 22 和 17897。计量代理读取本机的 Anthropic 兼容网关配置，只向 A2 传递本次试验的临时访问令牌。

示例中的两个候选均启用 `--sandbox docker`。启动端的 `CAP_EVAL_A2_IMAGE` 取 A2 主机 `docker image inspect --format '{{.Id}}' IMAGE` 返回的完整镜像 ID。候选和验收器分别启动同一镜像，均使用 `--network none`。只有候选持有本轮模型通道。验收器读取提交、参考实现和用例，写入独立结果目录。自定义入口使用 `--sandbox host` 时，回执会记录实际执行方式。

A2 默认记录网关用量。要按合同价估算费用，在 `usage.provider` 填写实际渠道，并在 `pricing` 指定包含该渠道的快照。

```text
cap-eval run benchmarks/a2/eval.yaml -o runs/a2-triton
```

同一张卡上顺序运行两个候选。准确率检查使用 CPU FP32 计算结果转 FP16 的参考值，`rtol=1e-3`、`atol=1e-3`。验收记录包含逐用例的误差和 Triton 实际启动证据。

## 测试

```text
python -m pytest -q
```
