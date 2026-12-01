# CapEval

CapEval 比较同一批任务上不同 Agent、Skill 和 Workflow 的完成情况、耗时和 token 消耗。候选接收同一份任务描述，任务方提供验收入口。

## 运行与报告

```text
python -m pip install -e .
cap-eval run <eval.yaml> -o <run-dir>
cap-eval report <run-dir>
```

运行目录包含固定的 `manifest.json`、逐次试验和 `report.json`、`report.md`。重用同一目录会核对配置、输入和声明的文件摘要。需要在修复环境后重跑无效试验时，使用 `run --retry-infra`。曾经失败且已有效验收的试验仍保留。

报告分别列出候选执行和独立验收的耗时。命令任务的执行耗时包括启动脚本准备和远程调度。BenchFlow 使用原生的 `agent_execution` 和 `verifier` 耗时。每个任务、每个候选取各轮最后一次尝试计算通过率。耗时对比使用正常交付且通过验收的轮次，每题取中位数。旧归档缺少的数值留空。

- `run --prepare-only` 创建固定的清单和初始输入。
- `import <run-dir> <results.json>` 导入该清单下的外部运行。结果文件包含 `manifest_fingerprint` 和 `records`。每条记录提供 `task_id`、`candidate_id`、`repeat`、`verdict` 及可选的 `usage` 和 `evidence`。
- `judge <run-dir> --task <id> --candidate <id> --repeat 1 --verdict pass --evidence <file>` 为待人工验收的试验录入结果。

命令候选在该次试验的工作目录运行。任务提示在 `CAP_EVAL_PROMPT_FILE`，用量写到 `CAP_EVAL_USAGE_FILE`。独立验收命令向 `CAP_EVAL_VERDICT_FILE` 写入 `{"verdict":"pass"}` 或 `{"verdict":"fail"}`。环境异常可返回 `infra_error`。用量按模型提供 `input_tokens` 和 `output_tokens`，并用 `coverage` 标注 `complete`、`partial` 或 `unknown`。

A2 计量代理把网关提供的未缓存输入、缓存读取和缓存写入保存在逐请求账本的 `input_usage` 中。报告按模型用缓存读取 token 除以这三项齐全的输入 token 总数，并列出已测输入量。字段不齐全的请求仍保留原有用量，缓存命中率只使用有明细的输入。

### 复用已有基线

新配置里的候选可声明 `kind`（`native`、`skill`、`workflow`）、`harness`（如 `codex`）和 `trigger_mode`（`explicit` 或 `implicit`）。在已有基线上试新版 Workflow 时，单独执行新版，再把两次归档交给 `compare`。

```text
cap-eval run benchmarks/fsdp-onboarding/eval.local.yaml --only mindspeed-workflow -o runs/new
cap-eval compare --arm raw=runs/baseline:raw-codex --arm workflow=runs/new:mindspeed-workflow --baseline raw --prices litellm -o runs/comparison
```

`--only` 可重复，清单仍记录整个实验。`compare` 按任务核对输入、验收命令与文件、模型、运行环境、执行时限和隔离记录。报告列出条件有差异的题目。所有题都不可比时，命令写出报告并返回退出码 2。缺少隔离记录的旧归档会在报告里标明。重复试验按题比较通过率和耗时中位数。相同轮数、用量完整时才计算 token 差值，费用差值还要求两边有同一快照、同一币种的完整估值。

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

`metering: anthropic-relay` 适用于本地命令候选。它沿用启动端配置的 `ANTHROPIC_BASE_URL` 和凭据，逐请求记录用量及时间，并给候选进程发放本次试验的临时令牌。已经自行启动计量代理的 A2 适配器可直接使用它写出的账本。已知的别名和计价渠道也可以在读旧日志时提供。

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

- 将本项目的 `benchmarks/a2/`、`scripts/a2-host.sh`、`scripts/a2_container.py`、`cap_eval/__init__.py` 和 `cap_eval/sandbox_network.py` 按相对路径同步到 `payload/`。适配器会核对两端文件摘要。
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
