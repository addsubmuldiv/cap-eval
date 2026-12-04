# CapEval

CapEval 比较同一批任务上不同 Agent、Skill 和 Workflow 的完成情况、耗时和 token 消耗。候选接收同一份任务描述，任务方提供验收入口。

## 运行与报告

```text
python -m pip install -e .
cap-eval run <eval.yaml> -o <run-dir>
cap-eval report <run-dir>
```

运行目录包含固定的 `manifest.json`、逐次试验和 `report.json`、`report.md`。重用同一目录会核对配置、输入和声明的文件摘要。需要在修复环境后重跑无效试验时，使用 `run --retry-infra`。曾经失败且已有效验收的试验仍保留。

报告分别列出候选执行和独立验收的墙钟耗时。执行耗时包括候选启动脚本自身的准备和远程调度时间。汇总取每个任务和轮次的最后一次尝试，并列出有耗时记录的轮次。比较耗时节省时，只使用双方均通过验收、执行正常退出且已记录耗时的配对。旧运行可以直接用 `report` 重算，缺失耗时留空。

- `run --prepare-only` 创建固定的清单和初始输入。
- `import <run-dir> <results.json>` 导入该清单下的外部运行。结果文件包含 `manifest_fingerprint` 和 `records`。每条记录提供 `task_id`、`candidate_id`、`repeat`、`verdict` 及可选的 `usage` 和 `evidence`。
- `judge <run-dir> --task <id> --candidate <id> --repeat 1 --verdict pass --evidence <file>` 为待人工验收的试验录入结果。

命令候选在该次试验的工作目录运行。任务提示在 `CAP_EVAL_PROMPT_FILE`，用量写到 `CAP_EVAL_USAGE_FILE`。独立验收命令向 `CAP_EVAL_VERDICT_FILE` 写入 `{"verdict":"pass"}` 或 `{"verdict":"fail"}`。环境异常可返回 `infra_error`。用量按模型提供 `input_tokens` 和 `output_tokens`，并用 `coverage` 标注 `complete`、`partial` 或 `unknown`。

A2 计量代理把网关提供的未缓存输入、缓存读取和缓存写入保存在逐请求账本的 `input_usage` 中。报告按模型用缓存读取 token 除以这三项齐全的输入 token 总数，并列出已测输入量。字段不齐全的请求仍保留原有用量，缓存命中率只使用有明细的输入。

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

- `payload/` 包含本项目的 `benchmarks/a2` 和 `scripts/a2-host.sh`。适配器会核对两端文件摘要。
- `sources/` 包含 `mindspeed`、`cannbot`、`cannbot-skills` 和 `cannbot-knowledge` 四个固定版本源码目录。在 Linux 解包时保留 Git 元数据和符号链接，并使用 LF 换行的 shell 脚本。
- `venv/bin/python` 可导入 PyTorch、torch_npu、Triton-Ascend、PyYAML 和 requests。`node-tools/node_modules/.bin/claude` 为 Claude Code 2.1.332。运行环境需要 Node、Git、jq、C++ 编译器和与其兼容的运行库。专用工具可放在 `bin/`，兼容运行库可放在 `host-libs/`。同时安装通用 Triton 和 Triton-Ascend 时，先安装 PyTorch 及其依赖，最后安装 Triton-Ascend，再检查可导入昇腾后端。

在启动端设置 `CAP_EVAL_A2_TARGET`、`CAP_EVAL_A2_ROOT` 和 `CAP_EVAL_A2_DEVICE`。按需设置 `CAP_EVAL_A2_SSH_PORT` 和机器已允许的 `CAP_EVAL_A2_RELAY_PORT`，默认分别为 22 和 17897。计量代理读取本机的 Anthropic 兼容网关配置，只向 A2 传递本次试验的临时访问令牌。

```text
cap-eval run benchmarks/a2/eval.yaml -o runs/a2-triton
```

同一张卡上顺序运行两个候选。准确率检查使用 CPU FP32 计算结果转 FP16 的参考值，`rtol=1e-3`、`atol=1e-3`。验收记录包含逐用例的误差和 Triton 实际启动证据。

## 测试

```text
python -m pytest -q
```
