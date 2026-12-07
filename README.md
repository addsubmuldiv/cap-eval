# CapEval

**CapEval** 是一个用于评测和对比 **Agent、Skill 与 Workflow** 效果的工具。它让不同方案在**同一批题目、相同的初始工作区和相同的时间预算**下完成任务，再由**与候选隔离的独立验收器**评判结果，并自动统计 Token、耗时与费用，帮你客观回答最关心的问题：

> 每个方案究竟做对了多少题？一共花了多少 Token、时间和费用？在哪些题上拉开了差距？

## 目录

- [为什么用 CapEval](#为什么用-capeval)
- [1 分钟看懂核心概念](#1-分钟看懂核心概念)
- [安装](#安装)
- [30 秒跑通第一个评测（零配置体验）](#30-秒跑通第一个评测零配置体验)
- [不想敲命令？使用本地 Web 界面](#不想敲命令使用本地-web-界面)
- [快速上手：对比自己的 Skill、Workflow 和裸 Agent](#快速上手对比自己的-skillworkflow-和裸-agent)
- [进阶：统一管理模型、账号和运行环境（Profile）](#进阶统一管理模型账号和运行环境profile)
- [常用操作与命令速查](#常用操作与命令速查)
- [运行模式与平台支持](#运行模式与平台支持)
- [评测流程一览](#评测流程一览)
- [文档导航](#文档导航)
- [参与开发与测试](#参与开发与测试)

---

## 为什么用 CapEval

- **上手简单，按需扩展**：最简配置只需写清楚“测谁、跑哪些题、怎么验收”；更复杂的预算、单题覆盖和多卡配置直接在同一份 `eval.yaml` 里按需追加，免写配置的 `cap-eval auto` 也遵循同一套规则。
- **独立验收，防止“既当运动员又当裁判”**：候选在可写工作区里解题，验收阶段在独立进程或断网 Docker 容器里以只读方式检查交付物，隐藏测试集和评分标准对候选全程不可见。
- **从笔记本平滑扩展到多机多卡**：支持本机进程调试、单机 Docker 隔离、SSH 多机 Docker 和多节点分布式训练，自动探测 NVIDIA GPU / Ascend NPU 并按任务所需卡数整组分配。
- **诚实透明的用量与费用账本**：内置 OpenAI / Anthropic / Gemini 本地 API 代理统计，支持 11 种 CLI/SDK 原生日志解析，自带官方与 LiteLLM 价格表快照，也支持自定义合同价；缺数据时如实标注，绝不拿 0 凑数。
- **全链路可复现、支持复用历史基线**：开跑前自动锁定题目、候选版本、Docker 镜像 ID 和价格表；迭代新版时只需跑新方案，再用 `compare` 与历史基线公平配对对比。

---

## 1 分钟看懂核心概念

开始之前，只需记住 CapEval 里的 **4 个基本概念**：

| 概念 | 在配置里的位置 | 通俗理解 |
| --- | --- | --- |
| **候选（Candidate）** | `eval.yaml` 中的 `candidates` | 被评测的方案，可以是 **Skill**、现成的 **Workflow 脚本**，或是不带外挂的 **裸 Agent**（常用作对照组） |
| **题库（Task）** | `eval.yaml` 中的 `tasks` | 一组评测题目。每道题是一个子目录，包含题目说明 `prompt.md` 和可选的初始文件 `workspace/` |
| **验收器（Verifier）** | `eval.yaml` 中的 `verifier` | 独立裁判，决定每道题最终是 `pass` 还是 `fail`。可以是自动化脚本（如单测 `verify.py`），也可以是独立审查 Agent |
| **环境配置（Profile）** | 全局 `~/.cap-eval/config.yaml` | 把“用哪个模型、哪种登录/API 凭证、在本地还是远程 Docker 跑”抽离出来，供多个评测项目复用 |

---

## 安装

环境要求：**Python >= 3.11**。

```sh
python -m pip install -e .
```

> 如果后续需要通过**密码**连接远程 SSH 机器，可额外安装 SSH 依赖：`python -m pip install -e ".[ssh]"`。

---

## 30 秒跑通第一个评测（零配置体验）

**不需要大模型、不需要 API Key、不需要 Docker，也不用改任何文件**，4 条命令即可完整体验一次评测和报告生成：

```sh
cap-eval init demo
cd demo
cap-eval check
cap-eval run
```

默认模板会在本机自动对比两个 Python 脚本（一个通过、一个失败）。跑完后，按终端最后打印的路径打开 `report-latest.md`，就能看到各方案的通过题数、耗时、逐题对比和失败原因。每次运行的历史报告都会保留归档，而 `report-latest.md` 始终指向最新一份。

> 提示：如果终端提示找不到 `cap-eval` 命令，可以用当前 Python 环境的 `python -m cap_eval` 代替。

---

## 不想敲命令？使用本地 Web 界面

在任意评测项目目录运行：

```sh
cap-eval ui .
```

浏览器会自动打开本地工作台，你可以在网页里可视化地：
- 编辑和预检 `eval.yaml`、切换全局 Profile；
- 一键启动评测并实时查看运行日志与进度；
- 筛选历史归档、查看每道题的交付物、失败日志与报告。

网页和命令行共用同一份 `eval.yaml` 和 `runs/` 归档目录。在「编辑配置」中还提供「AI 辅助填写」功能（使用 Windows 上已登录的 Codex 和内置配置生成 Skill）：它会先展示字段变更和草稿预检结果，确认后再填入表单，不会擅自保存或开跑。详见 [本地 Web 界面说明](docs/cli-and-reports.md#本地-web-界面)。

---

## 快速上手：对比自己的 Skill、Workflow 和裸 Agent

### 第 1 步：创建 Skill 对照项目

本机先安装并登录 **Codex** 或 **Claude Code**（任选其一）。如果你还没做过全局配置，CapEval 会优先使用已配置 API Key 的 CLI；如果没有，则自动复用本机已登录的订阅账号（仅适合自己信任的本地项目）。

```sh
cap-eval init my-eval --template skill
cd my-eval
```

### 第 2 步：换成你的题目、候选和验收脚本

项目目录里只有 4 类核心文件：
- `skills/word-count/`：示例 Skill。换成自己的方案时，**不需要复制文件**，直接在 `eval.yaml` 里填现有 Skill 目录或 `SKILL.md` 的路径即可（Workflow 也一样）。
- `tasks/<题号>/prompt.md`：每道题的题目描述（必填）；如果有初始代码或数据文件，放在同级 `workspace/` 目录下。
- `verify.py`：统一的验收脚本，按你的标准判断交付物是否达标，并把 `pass`/`fail` 和原因写入框架指定的 JSON 文件。
- `eval.yaml`：评测主配置文件。所有被测方案写在 `candidates` 列表里；`kind: agent` 表示不带任何 Skill 的裸 Agent（默认 ID 为 `raw-agent`）。

一份典型的对照配置长这样：

```yaml
candidates:
  - id: my-skill
    kind: skill
    path: ../existing-skill
  - id: raw-agent
    kind: agent
reference: raw-agent
tasks:
  directory: ./tasks
verifier:
  kind: script
  path: ./verify.py
```

- `reference` 仅用来指定报告里“以谁为参照计算差值”，不影响实际执行。
- 需要自定义超时时间、重复轮数或单题特殊规则时，直接在同一份文件里追加 `defaults` 或 `tasks.entries.<题号>` 即可，不需要换格式。

**不想手写 YAML？** 可以把 [`cap-eval-config` Skill](skills/cap-eval-config/SKILL.md) 交给你的 AI 助手，直接告诉它：

> 帮我比较已有的 ../my-skill、../workflow.py 和裸 Agent。题库在 ./tasks，按 ./acceptance.md 进行验收。生成 eval.yaml，只做预检，先不要运行。

它会自动核对路径和启动命令、生成 `eval.yaml` 并执行预检，不会擅自开跑。如果想让 Agent 代为走完整个评测流程，可使用 [CapEval 操作 Skill](skills/cap-eval/SKILL.md)。

**已有现成的 Workflow 脚本？** **无需修改它的源码**，在 `eval.yaml` 里按原本的命令行启动方式填好即可，CapEval 会自动把 `{prompt}` 和 `{workspace}` 替换成真实路径（也支持通过 `stdin`、固定文件或环境变量传参）：

```yaml
candidates:
  - id: existing-workflow
    kind: workflow
    command: ["python", "../workflow-repo/main.py", "--task", "{prompt}", "--output", "{workspace}"]
```

### 第 3 步：零费用预检，再正式开跑

```sh
cap-eval check
cap-eval run
```

`cap-eval check` 会在**不花一分钱调模型**的前提下，把候选、题目、模型、计费方式、运行环境和总运行次数全部核对一遍。确认无误后再运行 `cap-eval run`，结束后按终端提示打开 `report-latest.md`。

> **关于输出目录 `-o`**：每次省略 `-o` 都会新建一个运行目录；只有断点续跑同一份未修改的配置时才复用原来的 `-o` 目录，改过题目或候选后请换用新目录。

报告中会客观呈现：
- 每个方案通过了多少次、有效验收几次、一共消耗了多少 Token 和时间（包含失败与重试开销）；多轮评测时会区分“每轮均通过”与“至少通过一次”的题数；
- 同一道题同一轮里，双方均通过、仅一方通过、均失败，以及未得出有效结果的情况；
- 聚合后的失败原因及对应的 `stderr` 日志链接；完整逐题记录和业务指标保存在 `report.json` 中。

> **为什么报告里不打“综合总分”？** 单次报告只客观展示实测数据，不做主观加权排名；没采集到用量的地方会标为未知，不会伪装成 0。本机直接运行缺少容器隔离，报告中会标注为“本地开发参考”；正式对比建议使用 Docker。

### 其他开箱即用模板

| 模板 | 适合什么场景 |
| --- | --- |
| `script` | 两个 Python 脚本的离线对照，无需模型和 API Key（默认模板） |
| `skill` | 对比 Skill 与同一个裸 Agent（也可顺便加入 Workflow） |
| `agent` | 本机或容器内用独立审查 Agent 自动做代码/质量验收 |
| `hybrid` | 先跑自动化脚本检查，通过后再让独立 Agent 验收 |

更多说明见 [模板指南](cap_eval/templates/README.md) 和 [可运行示例](examples/README.md)。

---

## 进阶：统一管理模型、账号和运行环境（Profile）

如果只是跑离线示例或用本机默认环境，这一步可以先跳过。当你需要统一切换模型、CLI 工具、远程机器或 Docker 镜像时，可以使用全局环境配置（Profile）：

```sh
cap-eval config show              # 查看当前全局配置和所有内置 Profile
cap-eval config use local-codex   # 切换默认 Profile（也可选 local-claude / local-api 等）
cap-eval config check             # 预检环境、CLI 和账号凭证是否就绪（不调模型）
```

首次执行 `config use` 会自动生成 `~/.cap-eval/config.yaml`（Windows 位于用户主目录下）；想先生成再手动编辑，可运行 `cap-eval config init`。出于安全考虑，API Key 请放在系统环境变量或网页凭证管理中，CLI 订阅账号由各自工具登录，不要写进项目 YAML。详见 [全局环境配置（Profile）](docs/software-profiles.md)。

**只想快速试跑，不想写任何 YAML？** 可以用 `cap-eval auto`：

```sh
cap-eval auto --skill ./my-skill --with-baseline --tasks ./tasks --verifier ./verify.py --dry-run
```

先加 `--dry-run` 免费看一遍预检结果，确认无误后去掉 `--dry-run` 即可开跑；加上 `--write-config eval.yaml` 还能把命令行参数导出成可编辑的 YAML 文件。

---

## 常用操作与命令速查

### 常见改动在哪里改？

| 我想做什么 | 在哪里改 / 用什么命令 |
| --- | --- |
| 增加或更换 Skill | `candidates` 中 `kind: skill` 的 `path`，直接指向已有目录或 `SKILL.md` |
| 增加或更换 Workflow | `candidates` 中 `kind: workflow` 的 `command`，填原有启动命令 |
| 加上裸 Agent 做对照组 | 增加 `kind: agent` 的候选，并用 `reference` 指定对比基准 ID |
| 添加评测题目 | 在 `tasks/` 下新建子目录，放入 `prompt.md`（可选附带 `workspace/`） |
| 修改验收标准 | 修改顶层 `verifier`；单题特例写在 `tasks.entries.<题号>.verifier` |
| 统一切换模型、账号、镜像或机器 | 运行 `cap-eval config show` 查看并修改全局 Profile |

### 常用 CLI 命令

```sh
cap-eval check eval.yaml                                            # 零费用预检配置、机器、镜像、卡数与凭证（加 --json 输出结构化结果）
cap-eval run eval.yaml -o runs/exp1                                 # 运行或断点续跑评测
cap-eval run eval.yaml --retry-infra -o runs/exp1                   # 修复环境或网络问题后，仅重跑故障试验
cap-eval report runs/exp1 --standard --prices litellm -o runs/re    # 使用其他价格表离线重算报告
cap-eval usage claude-code out.jsonl --prices official              # 解析单次原生用量日志并估算费用
```

**验收脚本自己报错了怎么办？**
不用担心误伤候选：当验收脚本崩溃、超时或没写出合法结果文件时，该轮会记为 `verification_error`（验收异常），**不会**把候选判负，也不会白白重跑候选。终端会直接打印报错尾部和完整日志路径。修好验收脚本后，换一个新的 `-o` 目录重新跑即可。

**退出码说明**：只要选定范围产生了至少一条有效的 `pass` 或 `fail`（哪怕候选全部 `fail`），`run` 都会返回退出码 `0`；如果整批都没有有效判决，则返回退出码 `2`。

---

## 运行模式与平台支持

| 模式 | Windows / macOS | Linux / WSL | 说明 |
| --- | --- | --- | --- |
| 本机 Workflow + 脚本验收 | 支持 | 支持 | 无需模型，适合快速上手与离线回归 |
| 本机原生 Skill / Agent 及本机 Agent 验收 | 支持（可信开发） | 支持（可信开发） | 复用已登录 CLI 或本地代理，无容器级隔离 |
| 严格 Docker + 本地 API 代理 | 通过 WSL 或远程 SSH Docker | 原生支持 | 正式评测推荐，需提前准备镜像与 API Key |

---

## 评测流程一览

```mermaid
flowchart LR
    A["项目配置 / auto 参数"] --> B["check 零费用预检与版本锁定"]
    B --> C["隔离执行候选 (本机 / Docker / 多机分卡)"]
    C --> D["计量模型用量 (本地代理 / 原生日志)"]
    C --> T["按需调起多机训练节点 (capeval-job)"]
    C --> E["独立验收 (只读工作区 / 断网容器)"]
    T --> E
    D --> F["归档并生成 report-latest.md 与 report.json"]
    E --> F
    F --> R["按 Profile 可选生成 AI 定制报告"]
    F --> G["compare 跨运行公平配对对比"]
```

---

## 文档导航

### 使用指南（按上手顺序推荐）

| 文档 | 适合什么时候看 |
| --- | --- |
| [统一项目配置指南](docs/configuration.md) | 接入自己的候选、题库、单题覆盖、环境变量与 Workflow 黑盒接入 |
| [全局环境配置（Profile）](docs/software-profiles.md) | 把模型、账号、机器和镜像抽离到全局，多项目复用 |
| [验收机制指南](docs/verification.md) | 编写 `verify.py`、配置独立验收 Agent 或导入外部历史结果 |
| [CLI 参考、报告与对比](docs/cli-and-reports.md) | 查阅子命令、Web 界面、归档目录结构、报告指标解读与 `compare` 跨运行对比 |
| [Token 用量与费用核算](docs/usage-and-pricing.md) | 了解本地 API 代理、11 种原生日志格式、第三方网关接入与自定义价目表 |
| [运行环境、多机与动态分卡](docs/runtime-and-scheduling.md) | 配置 Docker 隔离、SSH 多机认证、GPU/NPU 自动分卡与多机分布式训练 |
| [参数参考](docs/parameters.md) | 查阅全部 YAML 字段的必填项、默认值与 CLI 参数速查表 |

### 进阶案例、Skill 与开发文档

| 文档 | 内容说明 |
| --- | --- |
| [架构设计与开发者指南](docs/architecture.md) | **推荐贡献者先读**：系统分层架构图、核心链路图、源码模块职责与二次开发扩展指南 |
| [报告 Agent 设计](docs/design-report-agent.md) | Windows/容器 AI 报告 Agent 的协议兼容、凭证隔离与扩展设计 |
| [远程 Workflow 对照与自定义报告](docs/remote-workflow-example.md) | 在 SSH 执行机上对比 Workflow 与裸 Agent，并用 Codex 生成自定义报告 |
| [模板指南](cap_eval/templates/README.md) · [可运行示例](examples/README.md) | 4 种开箱即用模板说明与内置案例（含 [FSDPTraining 昇腾实战](examples/fsdp-onboarding/README.md)） |
| [配置生成 Skill](skills/cap-eval-config/SKILL.md) · [评测操作 Skill](skills/cap-eval/SKILL.md) | 让 AI 助手自动生成 `eval.yaml` 或代为执行完整评测流程 |

> **Skill 安装位置**：安装 Python 包后，可在安装环境的 `share/cap-eval/skills/cap-eval-config` 找到配置 Skill；评测操作 Skill 可从仓库 `skills/cap-eval` 复制。将整个 Skill 目录放到 CLI 的 Skill 目录（如 Codex 的 `.agents/skills/` 或 Claude Code 的 `.claude/skills/`），或直接在 CapEval 配置中引用仓库路径即可使用。

---

## 参与开发与测试

欢迎一起参与 CapEval 的开发与维护！源码按职责拆分为 `planning`、`execution`、`sandbox`、`accounting`、`reporting`、`ui`、`adapters` 七个子包，命令行入口位于 [`cap_eval/cli.py`](cap_eval/cli.py)。

运行全量单元测试：

```sh
python -m pytest -q
```

想快速了解系统分层、核心数据流、常见功能扩展点与协作规范，请直接阅读 [**架构设计与开发者指南**](docs/architecture.md)。
