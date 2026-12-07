[← 返回首页](../README.md) · [配置指南](configuration.md) · [CLI 与报告](cli-and-reports.md) · [参数参考](parameters.md)

# Token 用量、代理统计与费用核算

评估一个 Agent 或 Workflow 时，光看“做对了多少题”还不够，更要知道**花了多少 Token 和钱**。

CapEval 会把候选完成任务过程中的全部模型开销（主 Agent、子 Agent、Workflow 额外调用、返工与重试）纳入统一账本，同时将**独立验收开销**和**环境故障重跑开销**单独拆分列账，既不漏算，也不混账。

```mermaid
flowchart LR
    S1["宿主机本地代理 (host_relay，推荐)"] --> Norm["统一归一化为 4 类 Token (未缓存输入 / 缓存读 / 缓存写 / 输出)"]
    S2["11 种 CLI / SDK 原生日志 (native_cli)"] --> Norm
    S3["候选自报文件 (command_reported)"] --> Norm
    Norm --> Price["按锁定价格快照计费 (official / litellm / 自定义 JSON)"]
    Price --> Report["输出实测用量、覆盖度与每次通过成本"]
```

> **新手先记住两个词**：
> - **来源（`provenance`）**：告诉读者这笔用量是怎么采到的（宿主机代理实测最可靠，原生日志次之）。
> - **覆盖度（`coverage`）**：标注这轮用量是否完整（`complete` 完整、`partial` 部分观测、`unknown` 未知）。有缺口时会保留已观测数值并如实标出，绝不拿 0 凑数。

## 目录

- [一、用量采集的三种途径](#一用量采集的三种途径)
  - [本地 API 代理支持的协议](#本地-api-代理支持的协议)
- [二、支持的 11 种原生日志格式](#二支持的-11-种原生日志格式)
- [三、统计口径与覆盖度](#三统计口径与覆盖度)
- [四、实战示例：Claude Code 接入第三方渠道（如智谱 GLM）](#四实战示例claude-code-接入第三方渠道如智谱-glm)
- [五、价格表快照与自定义价目表](#五价格表快照与自定义价目表)
  - [1. 内置与外部价目表](#1-内置与外部价目表)
  - [2. 常用价格命令](#2-常用价格命令)
  - [3. 自定义价格 JSON 格式](#3-自定义价格-json-格式)

---

## 一、用量采集的三种途径

| 途径 | `provenance` 标识 | 工作方式 | 适用场景 |
| --- | --- | --- | --- |
| **本地 API 代理（推荐）** | `host_relay` | 容器或进程经本地代理访问上游 API，逐条请求记录完整用量、耗时与首 token 延迟（TTFT） | 正式评测、Docker 隔离、多机调度、需要最精确账本 |
| **原生 CLI / SDK 日志** | `native_cli` | 在配置中指定 `usage.format` 或用 `cap-eval usage` 解析候选输出 / 会话日志 | 本机订阅模式、导入外部运行日志 |
| **候选自报文件** | `command_reported` | 候选向 `CAP_EVAL_USAGE_FILE` 写入标准用量 JSON | 纯本地 Python Workflow 或自研 Agent 框架 |
| **控制器回执** | `host_controller` | 框架确认候选尚未启动时记录零请求 | 预启动故障与受控适配器 |

### 本地 API 代理支持的协议

- `openai-relay`：支持 Chat Completions 与 Responses API（需配置 `OPENAI_API_KEY`）
- `anthropic-relay`：支持 Messages API（需配置 `ANTHROPIC_API_KEY` 或 `ANTHROPIC_AUTH_TOKEN`）
- `gemini-relay`：支持 `generateContent`（需配置 `GOOGLE_API_KEY` 或 `GEMINI_API_KEY`）

> 并发请求的等待时间按时间区间的并集计算。上游明确声明不计费的拒绝可与后续成功请求合并结算；若出现无响应明细的 HTTP 错误、缺 usage 或流中断，账本会明确标注缺口。

执行中代理把请求追加到 `model-requests.jsonl`，结束时写入完整的 `usage.json`。Docker 试次意外中断时，可从宿主机请求日志恢复已观测用量。整轮覆盖度仍会按中断处理。

---

## 二、支持的 11 种原生日志格式

可通过 `cap-eval usage <format> <file>` 离线解析单次试验的原生日志，或在配置的 `usage.format` 中自动采集：

| 格式 | 对应的日志 / 导出内容 |
| --- | --- |
| `codex` | `codex exec --json` 的 JSONL（取最新汇总，若出现多个汇总则标为部分覆盖），或含 `token_usage_record` 的会话 JSONL（按响应 ID 逐请求读取） |
| `claude-code` | `claude -p --output-format json` 或 `--output-format stream-json --verbose`。优先读含子 Agent 的 `modelUsage`；中断时从逐消息记录恢复已观测输入与缓存 |
| `openai-api` | Chat Completions / Responses API 的 JSON、JSONL 或带 usage 的流式事件 |
| `anthropic-api` | Messages API 的 JSON、JSONL 或带 usage 的流式事件 |
| `opencode` | `opencode session export` 的 JSON，或 `opencode run --format json` 的逐步记录（仅逐步记录时标为 `partial`） |
| `cursor-sdk` | 单次运行的 SDK 导出（含 `usage`，可选附带 `getUsage()` 的 `cost`） |
| `copilot-sdk` | 运行中保存的 `assistant.usage`、`session.idle` 事件，可追加 `session.usage.getMetrics` 保留额度 |
| `gemini-cli` | Gemini CLI 的 JSON 或 stream-json 统计输出 |
| `antigravity-cli` | Antigravity CLI 的最终 `result.usage` |
| `grok-build` | Grok headless JSON 或 streaming-json 的最终用量 |
| `pi` | Pi 的 `--mode json` 消息事件 |

本机 Codex 超时或异常退出时，CapEval 会在清理前读取该试次的会话日志。能对应到当前会话、模型和请求 ID 的实测用量会标为 `partial`。完全没有记录的请求无法计入。

> 注意：CLI 会话日志可能包含整场会话的累计值。请确保每次试验使用全新会话，或提供限定在本次试验范围内的逐请求记录。

---

## 三、统计口径与覆盖度

- **统一拆分**：所有来源先保留原始字段与元数据（模型名、请求 ID、时间、服务档位），再归一化为：
  - 普通未缓存输入（`uncached_input_tokens`）
  - 缓存读取（`cache_read_input_tokens`）
  - 缓存写入（`cache_write_input_tokens`）
  - 输出（`output_tokens`，推理 token 按供应方定义归入输出）
- **覆盖度（`coverage`）**：标注为 `complete`、`partial` 或 `unknown`。仅当覆盖度完整时，报告才计算整批 token 节省比例与单位成功成本；有缺口时保留已观测值并标出缺口。
- **缓存命中率**：仅将输入总量与缓存读取量都已知的请求计入分母，以 `缓存读取总量 / 已测输入总量` 计算，并列出分母。缓存写入单独统计；网关未返回的字段保持未知。

---

## 四、实战示例：Claude Code 接入第三方渠道（如智谱 GLM）

`format` 决定如何解析日志，`provider` 决定计价渠道，`model_aliases` 将上游返回的代理模型名映射到真实计价模型（原名仍保留在原始记录中）：

```yaml
pricing: official
usage:
  format: claude-code
  metering: anthropic-relay
  provider: zhipu              # 智谱国内人民币价用 zhipu；Z.ai 美元价用 zai
  billing: subscription        # 可选：api / subscription / gateway
  model_aliases:
    claude-sonnet-4-6: glm-5.3
```

也可以离线解析单个日志文件并估算 API 等价费用：

```sh
cap-eval usage claude-code claude.jsonl \
  --provider zhipu \
  --model-alias claude-sonnet-4-6=glm-5.3 \
  --prices official
```

> 当使用订阅套餐（如 GLM Coding Plan）时，按量价算出的金额代表 **API 等价费用**，实际支出以订阅/平台扣费记录为准；客户端自身估算金额会单独列在回报金额栏，不与 API 价目表混淆。上述 `billing: subscription` 仅是第三方计费标记，实际凭证路由仍是 API 代理；应明确填写第三方 `provider`，配置相应宿主机 API Key 和 Base URL，不复用本机 CLI 登录。

运行 Claude Code 候选时，在启动端设置 `ANTHROPIC_BASE_URL`，并按服务商说明设置 `ANTHROPIC_API_KEY` 或 `ANTHROPIC_AUTH_TOKEN`。从 Profile 选择 Claude Code 和服务商支持的模型。`billing: gateway` 表示通过网关结算，费用估算仍依赖所选价目表及请求回执。

参考文档：[智谱按量价](https://docs.bigmodel.cn/cn/guide/start/pricing) · [智谱 Claude Code 配置](https://docs.bigmodel.cn/cn/guide/develop/claude) · [Z.ai 价目](https://docs.z.ai/guides/overview/pricing)

---

## 五、价格表快照与自定义价目表

CapEval 在创建运行时会将价格表快照锁定写入归档，确保日后随时可以离线复算一致的费用；也可以在不修改原归档的情况下用新价目表重算报告。

### 1. 内置与外部价目表

| 配置值 | 说明 |
| --- | --- |
| `pricing: official` | **默认**。内置官方价目快照，包含智谱 GLM 请求长度档位、DeepSeek 北京时间峰谷价（含节假日自动判档）、Kimi 缓存写入价以及部分 OpenAI / Anthropic 模型 |
| `pricing: litellm` | 随包固定的 [LiteLLM 模型价目快照](https://github.com/BerriAI/litellm/blob/763e8cd56db62fc1e422ac65bde5a4fc4773c43a/model_prices_and_context_window.json)，支持上下文长度阈值、服务档位与缓存写入 TTL |
| `pricing: ./prices.json` | 自定义 JSON 价目文件，适用于第三方网关、企业合同价或新发布模型 |

内置 DeepSeek 价目已包含北京时区的 2026、2027 年节假日。后续年份工作日白天缺少日历时，费用会标为缺口。周末和夜间依公开峰谷规则判档。[DeepSeek 费率说明](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/) · [2027 年放假安排](https://chinajob.mohrss.gov.cn/h5/c/2026-11-09/635850.shtml)

### 2. 常用价格命令

```sh
# 用另一份价格快照离线重算报告（输出到新目录，不改原归档）
cap-eval report runs/baseline --standard --prices litellm -o runs/repriced

# 只需要 report.json 时，使用 --offline
cap-eval report runs/baseline --offline --prices litellm -o runs/repriced-json

# 从本地 LiteLLM 价目文件提取指定模型生成轻量快照
cap-eval freeze-prices model_prices_and_context_window.json \
  --model gpt-6-luna \
  --as-of 2026-12-01 \
  -o prices.json
```

### 3. 自定义价格 JSON 格式

费率单位均为 **每百万 token**，不同币种分开汇总：

```json
{
  "version": 1,
  "as_of": "2026-11-30",
  "providers": {
    "my-gateway": {
      "currency": "CNY",
      "source": "合同费率",
      "models": {
        "glm-5.3": [
          {
            "input": "8",
            "cache_read": "2",
            "cache_write": "8",
            "output": "28"
          }
        ]
      }
    }
  }
}
```

- **阶梯与档位规则**：同一模型可写多条规则，按顺序匹配，支持 `tier`、`min_input_tokens`、`max_input_tokens`、`min_output_tokens`、`max_output_tokens`（下限包含、上限不包含）。
- **分时长缓存写入**：支持写成 `"cache_write": {"5m": 13, "1h": 26}`。若整次试验使用固定写入时长，可在配置中声明 `usage.cache_write_ttl`；单请求已有拆分时优先使用请求级拆分。
- **DeepSeek / Kimi 细节**：DeepSeek 已知统一档位时可声明 `usage.price_tier`；Kimi Chat Completions 导出可在响应旁附带 `headers` 中的 `Msh-Usage-Cache-Write-Tokens-*` 字段。参考：[DeepSeek 价目](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/) · [Kimi 模型费率](https://www.kimi.com/resources/model-api) · [Kimi 缓存字段](https://platform.kimi.com/docs/guide/context-caching)
