# CapEval

**CapEval** 是一个用于对比 Agent、Skill 和 Workflow 效果的评测工具。它让不同方案在**同一批题目、相同初始文件和相同时间预算**下运行，再通过**独立验收**和**自动用量统计**，帮你回答最核心的问题：

> 每个方案完成了多少题？花了多少 token、时间和费用？哪些题目的结果不一样？

## 目录

- [核心特性](#核心特性)
- [安装](#安装)
- [30 秒跑通第一个评测](#30-秒跑通第一个评测)
- [快速上手：比较 Skill、Workflow 和裸 Agent](#快速上手比较-skillworkflow-和裸-agent)
- [可选：统一管理模型、账号和运行环境](#可选统一管理模型账号和运行环境)
- [常用操作与命令速查](#常用操作与命令速查)
- [运行模式与平台支持](#运行模式与平台支持)
- [评测流程一览](#评测流程一览)
- [专题文档导航](#专题文档导航)
- [开发与测试](#开发与测试)

---

## 核心特性

- **一份配置，按需扩展**：只需写明“测什么、跑哪些题、怎么验收”，复杂需求在同一份 YAML 里加字段即可；免写配置的 `cap-eval auto` 也对应同一套规则。
- **独立验收，两种安全级别**：本机调试用独立进程和临时副本，方便快捷；正式评测用 Docker 隔离，防止候选修改验收标准或偷看答案。
- **多机调度与自动分卡**：支持本机运行、单机 Docker 和 SSH 多机 Docker，自动检测 NVIDIA GPU / Ascend NPU 并按任务所需卡数整组分配。
- **精确的用量与费用统计**：内置 OpenAI / Anthropic / Gemini 本地代理统计，支持 11 种 CLI/SDK 日志解析，自带官方和 LiteLLM 价格表，也支持自定义费率。
- **可复现与跨轮次对比**：运行前自动锁定题目、候选版本、Docker 镜像和价格表；支持只跑新版本再和历史基线用 `compare` 对比。

---

## 安装

环境要求：Python >= 3.11。

```sh
python -m pip install -e .
```

## 30 秒跑通第一个评测

**不需要大模型、不需要 API Key、不需要 Docker，也不用改任何文件**，直接就能体验完整评测流程和报告样式：

```sh
cap-eval init demo
cd demo
cap-eval check
cap-eval run
```

默认模板会自动对比两个本地 Python 脚本。跑完后，按终端最后打印的路径打开 `report-latest.md`，就能看到各方案的通过题数、耗时、逐题对比和失败原因。每次运行的历史报告都会保留，而 `report-latest.md` 始终指向最新一份。

也可以在项目目录运行 `cap-eval ui .` 打开本地网页，编辑和预检配置、启动评测、查看运行进度与历史结果。网页使用同一个 `eval.yaml` 和评测归档。 [Web 界面命令](docs/cli-and-reports.md#本地-web-界面)

「编辑配置」中的「AI 辅助填写」使用 Windows 上已登录的 Codex 和内置的配置生成 Skill。它先展示变更字段和草稿预检结果，确认后再把草稿填入表单。保存和开跑由你通过页面上的按钮触发。

> 如果终端提示找不到 `cap-eval`，可以用当前 Python 环境的 `python -m cap_eval` 代替。

---

## 快速上手：比较 Skill、Workflow 和裸 Agent

### 1. 创建 Skill 对照项目

本机先安装并登录 Codex 或 Claude Code（任选其一）。如果你还没做过全局配置，CapEval 会自动优先使用已配置 API Key 的 CLI；如果没有，则直接复用本机已登录的订阅账号（仅适合自己信任的本地项目）。

```sh
cap-eval init my-eval --template skill
cd my-eval
```

### 2. 换成你自己的题目和候选

- `skills/word-count/`：这只是个示例。你可以在 `eval.yaml` 里直接填现有 Skill 目录或 `SKILL.md` 的路径，不用把文件复制过来；Workflow 也一样，直接写原有脚本路径即可。
- `tasks/<题号>/prompt.md`：每道题的题目描述（必填）；如果有初始代码或数据文件，放在同级 `workspace/` 目录下。
- `verify.py`：统一的验收脚本，按你的标准判断做没做对，并把 `pass`/`fail` 和原因写入框架指定的 JSON 文件。
- `eval.yaml`：评测主配置文件。所有评测对象都写在 `candidates` 列表里；`kind: agent` 表示不带任何 Skill 的裸 Agent（默认 ID 为 `raw-agent`）。

下面是一份可以按需增减候选的配置：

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

`reference` 只用来指定报告里“以谁作为对比基准”。需要更多自定义设置（如超时时间、重复次数、单题特殊规则）时，直接在同一份文件里增加 `defaults` 或 `tasks.entries.<题号>`，不用换格式。

**不想手写 YAML？** 可以加载 [`cap-eval-config` Skill](skills/cap-eval-config/SKILL.md)（包含 references），或直接让你的 Agent 阅读该文件并告诉它：

> 帮我比较已有的 ../my-skill、../workflow.py 和裸 Agent。题库在 ./tasks，按 ./acceptance.md 进行验收。生成 eval.yaml，只做预检，先不要运行。

它会核对路径和启动命令，生成或修改 `eval.yaml` 并做预检，不会擅自开跑。如果想让 Agent 直接帮你完成整套评测，可使用 [CapEval 操作 Skill](skills/cap-eval/SKILL.md)。

如果你已经有现成的 Workflow 脚本，**不需要改它的源码**，直接在 `eval.yaml` 里按原本的启动方式写命令，CapEval 会自动替换题目和工作区路径（也支持通过标准输入 `stdin`、固定文件或环境变量传参）：

```yaml
candidates:
  - id: existing-workflow
    kind: workflow
    command: ["python", "../workflow-repo/main.py", "--task", "{prompt}", "--output", "{workspace}"]
```

### 3. 预检并运行

```sh
cap-eval check
cap-eval run
```

`cap-eval check` 会在**不花钱调模型**的前提下，把候选、题目、模型、计费方式、运行环境和总运行次数列出来检查一遍。确认没问题后再执行 `run`。跑完打开终端打印的 `report-latest.md`。

> 每次省略 `-o` 都会新建一个运行目录；只有续跑同一份未修改的配置时才复用原来的 `-o` 目录，改过题目或候选后请换新目录。

报告里会清楚列出：
- 每个方案通过了多少次、有效验收几次、一共花了多少 token 和时间（包含失败和重试的消耗）；多轮评测时还会区分“每轮都过”和“至少过一次”的题数；
- 同一道题同一轮里，哪些是双方都通过、只有一方通过、都失败，或者有一方没得出有效结果；
- 失败原因及对应的 `stderr` 日志链接，重复原因会合并展示；完整逐题记录和业务指标保存在 `report.json` 中。

> 说明：单次报告只客观展示实测数据，不打总分、不做排名推荐；没采集到用量的地方会标为未知，不会当成 0。此外，本机直接运行缺少容器隔离，报告中会标注为本地开发参考（正式对比请使用 Docker）。

### 其他可用模板

| 模板 | 适合什么场景 |
| --- | --- |
| `script` | 两个 Python 脚本的离线对照，不需要模型和 API Key（默认模板） |
| `skill` | 对比 Skill 和同一个裸 Agent（也可顺便加 Workflow） |
| `agent` | 本机或容器内用独立 Agent 自动做代码/质量验收 |
| `hybrid` | 先跑自动化脚本检查，通过后再让 Agent 验收 |

更多说明见 [模板指南](cap_eval/templates/README.md) 和 [可运行示例](examples/README.md)。

---

## 可选：统一管理模型、账号和运行环境

如果只是跑离线示例，或者直接用本机默认环境，这一步可以跳过。当你需要统一切换模型、CLI 工具、远程机器或 Docker 环境时，可以使用全局环境配置（Profile）：

```sh
cap-eval config show              # 查看当前全局配置和可用 Profile
cap-eval config use local-codex   # 切换默认 Profile（也可选 local-claude / local-api 等）
cap-eval config check             # 检查环境、CLI 和账号凭证是否就绪
```

首次执行 `config use` 会自动生成 `~/.cap-eval/config.yaml`（Windows 在用户主目录下）；如果只想先生成文件再自己改，运行 `cap-eval config init`。出于安全考虑，API Key 请放在系统环境变量里，订阅账号由 CLI 各自登录，不要写进 YAML。详见 [全局环境配置（Profile）](docs/software-profiles.md)。

如果你想**不写任何 YAML** 直接快速试跑一个可信的本机 Skill，可以这样：

```sh
cap-eval auto --skill ./my-skill --with-baseline --tasks ./tasks --verifier ./verify.py --dry-run
```

先用 `--dry-run` 看一遍预检结果，确认无误后去掉 `--dry-run` 就会真正开跑。加上 `--write-config eval.yaml` 可以把命令行参数导出成 YAML 文件。

如果需要通过密码连接远程 SSH 机器，请额外安装 `ssh` 依赖：

```sh
python -m pip install -e ".[ssh]"
```

---

## 常用操作与命令速查

### 常见修改在哪里改

| 我想做什么 | 在哪里改 / 用什么命令 |
| --- | --- |
| 增加或更换 Skill | `candidates` 中 `kind: skill` 的 `path`，直接填已有目录或 `SKILL.md` |
| 增加或更换 Workflow | `candidates` 中 `kind: workflow` 的 `command`，填原有启动命令 |
| 加上裸 Agent 做对照组 | 增加 `kind: agent` 的候选，可用 `reference` 指定对比基准 ID |
| 添加评测题目 | 在 `tasks/` 下新建子目录，放入 `prompt.md`（可选附带 `workspace/`） |
| 修改验收标准 | 修改 `verifier`；单题特例写在 `tasks.entries.<题号>.verifier` |
| 统一切换模型、账号、镜像或机器 | 运行 `cap-eval config show` 查看，修改全局配置并切换 Profile |

### 常用 CLI 命令

```sh
cap-eval check eval.yaml                                  # 预检配置、机器、镜像、卡数与凭证（加 --json 输出结构化结果）
cap-eval run eval.yaml -o runs/exp1                       # 运行或断点续跑评测
cap-eval run eval.yaml --retry-infra -o runs/exp1         # 修复环境或网络问题后，仅重跑故障试验
cap-eval report runs/exp1 --standard --prices litellm -o runs/re     # 使用其他价格表离线重算报告
cap-eval usage claude-code out.jsonl --prices official    # 解析单次原生用量日志并估算费用
```

**如果验收脚本自己报错了怎么办？**
不用担心被误判成候选失败：当验收脚本崩溃、超时或没写出合法结果文件时，这一轮会记为 `verification_error`（验收异常），**不会**把候选判负，也不会白白重跑候选。终端会直接打印报错尾部和完整日志路径。修好验收脚本后，换一个新的 `-o` 输出目录重新跑即可。

如果选定范围没有产生有效的 `pass` 或 `fail`，`run` 会返回退出码 `2`。只要出现有效判决，哪怕候选全部 `fail`，评测流程也会返回退出码 `0`。

---

## 运行模式与平台支持

| 模式 | Windows / macOS | Linux / WSL | 注意 |
| --- | --- | --- | --- |
| 本机 Workflow + 脚本或人工验收 | 支持 | 支持 | 无需模型 |
| 本机原生 Skill / Agent 及本机 Agent 验收 | 支持可信开发 | 支持可信开发 | 使用已登录 CLI 或本地代理；不是严格隔离 |
| 严格 Docker + 本地 API 代理 | 使用 Linux/WSL 或远程 SSH Docker | 支持 | 需提前准备镜像与 API Key |

---

## 评测流程一览

```mermaid
flowchart LR
    A["配置 / auto 参数"] --> B["check 预检与版本锁定"]
    B --> C["隔离执行候选（本机 / Docker / 多机分卡）"]
    C --> D["统计模型用量（本地代理 / 原生日志）"]
    C --> E["独立验收（脚本 / 独立验收 Agent）"]
    C --> T["按需申请训练节点与设备"]
    T --> E
    D --> F["归档并生成 report-latest.md / report.json"]
    E --> F
    F --> R["按 Profile 生成 AI 报告"]
    F --> G["compare 跨运行配对对比"]
```

---

## 专题文档导航

| 文档 | 内容说明 |
| --- | --- |
| [统一项目配置指南](docs/configuration.md) | 候选、题库与验收写法，单题扩展、环境变量、占位符与黑盒接入 |
| [参数参考](docs/parameters.md) | 全部 YAML 字段的必填项、默认值与 CLI 命令行参数表 |
| [全局环境配置（Profile）](docs/software-profiles.md) | 把模型、账号、机器和镜像从项目配置中抽离，多项目复用 |
| [验收机制指南](docs/verification.md) | 脚本自动验收、独立验收 Agent 与 `import` 外部导入 |
| [运行环境、多机与动态分卡](docs/runtime-and-scheduling.md) | 本机进程 vs Docker 隔离、SSH 多机认证、GPU/NPU 探测与自动分卡 |
| [Token 用量与费用核算](docs/usage-and-pricing.md) | 本地 API 代理、11 种原生日志格式、Claude Code 接入第三方渠道、价格表 |
| [CLI 参考、报告与对比](docs/cli-and-reports.md) | 子命令用法、归档目录结构、指标解读、复用基线与 `compare` 核对 |
| [远程 Workflow 对照与自定义报告](docs/remote-workflow-example.md) | SSH 执行机上对比 Workflow 与裸 Agent，并用 Codex 生成自定义报告 |
| [架构设计与模块说明](docs/architecture.md) | 设计原则、数据流与源码各目录职责 |
| [模板指南](cap_eval/templates/README.md) · [可运行示例](examples/README.md) | 4 种开箱即用模板说明与内置示例（含 [FSDPTraining 案例](examples/fsdp-onboarding/README.md)） |
| [配置生成 Skill](skills/cap-eval-config/SKILL.md) · [评测操作 Skill](skills/cap-eval/SKILL.md) | 让 Agent 自动生成 `eval.yaml` 或代为执行完整评测流程 |

安装 Python 包后，可在安装环境的 `share/cap-eval/skills/cap-eval-config` 找到配置 Skill。评测操作 Skill 从仓库的 `skills/cap-eval` 复制。把对应 Skill 的整个目录放到 CLI 的 Skill 目录，例如 Codex 项目的 `.agents/skills/` 或 Claude Code 项目的 `.claude/skills/`，也可在 CapEval 配置里直接引用仓库路径。

---

## 开发与测试

```sh
python -m pytest -q
```

源码按职责拆分为 `planning`、`execution`、`sandbox`、`reporting`、`accounting`、`adapters` 六个子包，命令行入口在 [`cap_eval/cli.py`](cap_eval/cli.py)，详见 [架构设计与模块说明](docs/architecture.md)。
