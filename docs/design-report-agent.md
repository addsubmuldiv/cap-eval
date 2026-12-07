[← 返回首页](../README.md) · [架构设计](architecture.md) · [全局 Profile](software-profiles.md) · [CLI 与报告](cli-and-reports.md)

# CapEval 报告 Agent 设计

> 本文面向希望了解或扩展 **AI 自动报告（Report Agent）** 机制的开发者与进阶用户。第一阶段已接入 Windows Codex 与 Claude Code（报告模型支持手填，Codex 订阅也可选 `auto`），其余 CLI 与模型目录为后续兼容设计。记录于 2026-12-06。

## 目标与现状

用户应能在同一个 Profile 里为评测和报告各自选择 CLI、模型服务商、模型、服务地址和凭证。例如，评测在 A2 Docker 里用 Codex 和 OpenAI API，报告在 Windows 上用已经登录的 Codex。需要换模型时，报告仍可用 Claude Code 或 OpenCode 之类的 CLI，由 GLM、DeepSeek 或 MiniMax 提供模型。

CapEval 先生成结构化的 `report.json` 和标准 Markdown。启用 Windows 报告 Agent 的 Profile 使用它自己的模型及凭证。项目 YAML 也可启用容器版 `report_agent`，继承评测 Profile 的模型。[报告生成代码](../cap_eval/reporting/report.py) · [报告模型解析](../cap_eval/planning/quickstart.py)

## Profile 设置

「管理 Profile」把现有的 CLI、模型标成「评测 Agent CLI」「评测默认模型」，并新增「报告生成」。默认是「标准报告」。选择「AI 报告」后，展示以下设置。

| 设置 | 交互 |
| --- | --- |
| 运行位置 | 明确显示「本机 Windows」，同时显示检测到的 CLI 路径和版本。 |
| 报告 CLI | 显示已接入的 CLI 和本机检测结果。缺少程序时可以保存配置，页面标明需要安装哪个 CLI。 |
| 模型服务商 | 按所选 CLI 支持的协议展示原生服务、GLM、DeepSeek、MiniMax 和「自定义服务」。预设填好协议和对应的 Base URL，地区与套餐不同的地址分别列出。 |
| 凭证方式 | 可复用适配器支持的原生登录，例如「Windows 上已登录的 ChatGPT」。用第三方模型时选择该报告服务的 API Key。 |
| 服务地址 | API Key 模式下可编辑 Base URL。「自定义服务」需同时选择协议。切换服务后，重新核对报告凭证与服务地址的绑定。 |
| 报告模型 | 填写服务支持的模型 ID。原生 Codex 登录可用 `auto` 跟随该 CLI 的默认模型。 |
| 生成超时 | 默认 180 秒，计算整个报告阶段的时间。 |

保存设置时会校验字段组合。点「检查报告环境」可核对 CLI、登录状态或密钥配置，该检查只读取本机环境。报告端配置异常时，用户仍可运行评测并查看标准报告。

### 配置示例

下面的 Profile 用远程 Docker 跑评测，用 Windows Codex 订阅生成报告。

```yaml
runtime: docker
machines: [ssh://capeval-a2]
image: capeval-remote-a2-codex:0.172.0
harness: codex
model: gpt-6-luna
credential_mode: api
report_agent:
  runtime: windows
  agent: codex
  model: auto
  credential_mode: subscription
  timeout_seconds: 180
```

如果报告改用 Claude Code 接 DeepSeek，把上例的 `report_agent` 换成下面这段。

```yaml
report_agent:
  runtime: windows
  agent: claude-code
  model: deepseek-flash
  credential_mode: api
  provider:
    id: deepseek
    protocol: anthropic_messages
    base_url: https://api.deepseek.com/anthropic
    credential_ref: report-deepseek
  timeout_seconds: 180
```

`credential_ref` 是独立保存的报告凭证名称。Claude Code 由适配层设置 `ANTHROPIC_BASE_URL` 和 `ANTHROPIC_AUTH_TOKEN`，模型名按所选服务传入。Codex 的自定义 API 地址需要兼容 Codex 使用的 Responses 接口。Base URL 保留用户填写的路径前缀，由对应 CLI 按协议拼接请求路径。 [DeepSeek 接入 Claude Code](https://api-docs.deepseek.com/zh-cn/quick_start/agent_integrations/claude_code/) · [Codex 非交互认证](https://learn.chatgpt.com/docs/non-interactive-mode)

API 凭证绑定到服务的协议、主机和端口。用户更换服务域名时，页面要求为新服务选择或保存对应密钥。凭证存放在服务端的独立凭证存储里，Profile 只保存引用。HTTP 用于回环地址的本机服务，远程服务使用 HTTPS。

## CLI 与模型服务的兼容设计

CLI 决定如何启动、传递配置并读取结果。协议决定怎样调用模型服务。同一套报告生成流程可以跑不同 CLI，同一个服务也可以提供多种协议。兼容状态按 **CLI 版本、服务商、协议、模型** 验证。下表的官方接法作为实现和联调依据。

| CLI | 自动化入口 | 服务接入方式 |
| --- | --- | --- |
| Codex | `codex exec --json` | Windows 已登录的 ChatGPT、OpenAI API、经验证的 OpenAI Responses 兼容服务。[官方文档](https://learn.chatgpt.com/docs/non-interactive-mode) |
| Claude Code | `claude -p`，支持 JSON 或流式 JSON | Anthropic Messages，可使用兼容网关接入 GLM、DeepSeek 和 MiniMax。[官方 CLI 文档](https://code.claude.com/docs/en/cli-reference) |
| OpenCode | `opencode run --format json` | 原生服务商或临时的自定义 provider 配置，可选对应的 Anthropic 或 OpenAI 兼容适配器。[命令](https://opencode.ai/docs/cli/commands/) · [服务商配置](https://opencode.ai/docs/providers) |
| Qwen Code | `qwen -p --output-format stream-json` | 用临时模型服务配置指定 `baseUrl`、密钥环境变量和对应协议。[非交互运行](https://qwenlm.github.io/qwen-code-docs/en/users/features/headless/) · [模型服务商](https://qwenlm.github.io/qwen-code-docs/en/users/configuration/model-providers/) |
| Gemini CLI | `gemini -p --output-format json` | 优先接入 Gemini API 或 Vertex AI。第三方服务按实际 CLI 版本支持的协议验证。[非交互运行](https://geminicli.com/docs/cli/headless/) · [认证方式](https://geminicli.com/docs/get-started/authentication/) |
| Kimi Code CLI | `kimi -p --output-format stream-json` | 原生 Kimi 和 CLI 文档提供的自定义 provider 类型，可设置模型、服务地址和认证。[非交互运行](https://moonshotai.github.io/kimi-cli/en/customization/print-mode.html) · [模型服务商](https://moonshotai.github.io/kimi-code/en/configuration/providers) |
| Cursor / Grok Build CLI | 使用检测到的 CLI 及其版本对应的 headless 输出 | 先验证原生登录、模型选择和受限运行，再按该版本测试自定义服务。[官方 headless 文档](https://docs.grok.com/build/cli/headless-scripting) |

GLM、DeepSeek 和 MiniMax 优先用 **Claude Code 的 Anthropic Messages 路径** 做首轮联调。这个组合三家都有官方的协议接入说明。随后用 OpenCode 验证同一批服务的兼容接口，并分开验证 Codex 的 Responses 路径。

| 模型服务 | Anthropic Messages Base URL 示例 |
| --- | --- |
| GLM | 智谱开放平台 `https://open.bigmodel.cn/api/anthropic`，Z.AI `https://api.z.ai/api/anthropic`。[智谱接入说明](https://docs.bigmodel.cn/cn/coding-plan/tool/claude) · [Z.AI 接入说明](https://docs.z.ai/devpack/tool/claude) |
| DeepSeek | `https://api.deepseek.com/anthropic`。[官方接入说明](https://api-docs.deepseek.com/zh-cn/quick_start/agent_integrations/claude_code/) |
| MiniMax | 国内 `https://api.minimax.cn/anthropic`，国际 `https://api.minimax.io/anthropic`。[国内文档](https://platform.minimax.cn/docs/api-reference/text-anthropic-api) · [国际文档](https://platform.minimax.io/docs/api-reference/text-anthropic-api) |

OpenAI Chat Completions、OpenAI Responses、Anthropic Messages 和 Gemini API 分开描述。同一个“OpenAI 兼容”标签无法区分 Chat Completions 与 Responses。DeepSeek 与 MiniMax 都有 Responses 文档，进入 Codex 支持列表前还要验证实际 CLI 所用的请求参数、流式结束事件、结构化输出和用量字段。报告归档记录最终报出的模型，网关若映射了别名则分别显示请求模型和实际模型。 [DeepSeek Responses](https://api-docs.deepseek.com/guides/responses_api/) · [MiniMax Responses](https://platform.minimax.io/docs/api-reference/responses-create)

## Windows 调用方式

评测调度和报告执行各自读取本角色的配置。报告模块定义检查、列模型和生成三个入口。每个 CLI 适配器声明支持的协议与凭证方式，负责把选中的服务配置翻译成该 CLI 的环境变量或临时配置，并把结束事件、报告内容与用量转成同一份结果。新增 CLI 只接这三个入口。新增服务商优先复用现有协议，补地址预设和验证样例即可。

当 CapEval 跑在 Windows 上，直接以当前 Windows 用户调用 CLI。当 CapEval 跑在同一台电脑的 WSL 中，通过 WSL 互操作启动 Windows 进程，使用 Windows 盘上的临时工作目录，通过标准输入输出传递数据。启动前核对找到的是哪个 Windows CLI 和登录方式。当服务运行在无法访问 Windows 的远程 Linux 上，预检将报告 Agent 显示为不可用。

原生登录由对应 Windows CLI 自己读取已保存的登录状态。报告进程只接收所选报告凭证或登录方式，把评测进程使用的 API Key、服务地址、代理配置及认证覆盖项排除在这次启动环境之外。多服务 CLI 按次生成临时配置，通过环境变量引用报告 Key，避免修改用户的日常 CLI 配置。API 密钥、访问令牌或认证文件内容均不进入命令参数、日志或归档。

本机已核验 Codex 0.172.0、Claude Code 2.1.335 和 Gemini CLI 0.37.1 可以启动。用 A2 的评测归档验证了 Windows Codex 订阅、Claude Code 接 GLM 和 Claude Code 接 DeepSeek 三条报告链路。用隔离网页样例验证了 WSL 到 Windows Codex 的完整报告流程，以及 MiniMax 国内预设和凭证绑定。 [Codex 登录与凭证存储](https://learn.chatgpt.com/docs/auth)

## 评测结束后怎么生成报告

1. 评测和独立验收结束后，CapEval 先写入标准 JSON 和 Markdown，结果看板立即可以打开。
2. 启用 AI 报告时，报告模块从标准 JSON 提取经过裁剪的事实表和证据引用，发送给所选模型。输入包括判定、指标、耗时、用量和必要的失败摘要。候选代码、完整日志、环境变量和原始凭证不进入报告请求。
3. Agent 返回结构化的报告内容，例如摘要、观察和引用的证据 ID。CapEval 校验结构和引用，按标准事实表渲染数值、表头及全部已有列。Windows Agent 在受限模式下工作，在临时目录内启用必要权限，报告文本按数据处理，生成过程不执行模型返回的代码。 [Codex 结构化输出](https://learn.chatgpt.com/docs/non-interactive-mode) · [Claude Code 命令参考](https://code.claude.com/docs/en/cli-reference)
4. 页面显示「正在生成 AI 报告」「AI 报告已生成」或「已提供标准报告」及具体原因。登录失效、模型不可用、超时或输出校验失败都保有标准报告和试次结果。用户可单独重新生成报告，复用已归档的评测数据。

报告的运行位置、CLI、服务地址、请求模型、可确认的实际模型、耗时和用量记录在报告阶段。订阅调用可以展示 CLI 报出的 Token 用量，费用显示「订阅」。API 模式按可证明的服务、实际模型和用量估算，缺少依据时显示「费用未知」。

## 验收条件

| 场景 | 通过条件 |
| --- | --- |
| 远程 Docker 评测 + Windows Codex | 容器沿用原评测模型及 API 凭证。报告走 Windows 已登录的 Codex，用报告自己的模型选项。 |
| Windows Claude Code + GLM、DeepSeek、MiniMax | 三个服务分别用各自的 Base URL 和凭证生成最小样例报告。核对实际请求的模型、终态与证据引用。 |
| 其他 CLI | 每个 CLI 用一个官方支持的服务从同一份报告事实表生成报告，再测试 CLI 退出、输出校验、用户取消与超时后的进程清理。支持自定义服务的 CLI 额外验证一个兼容网关。 |
| 服务地址或 CLI 切换 | 页面重新检查相应的凭证和模型。把报告地址改成另一个域名时，原服务的 Key 不被用于新地址。 |
| 报告失败或耗时较长 | 标准结果先可查看，失败原因明确，重新生成只运行报告阶段。 |
| 数据完整性 | AI 报告中的数值和判定由已归档数据提供，现有明细列都在，报告用量单独记录。 |
