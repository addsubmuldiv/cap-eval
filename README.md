# CapEval

**CapEval** 是一个面向 Agent、Skill 与 Workflow 的配对评测框架。它让不同候选在**同一批任务、相同的起点与预算**下执行，再通过**独立验收**与**请求级用量账本**，回答最核心的问题：

> 每个候选完成了多少题？花了多少 token、时间和费用？哪些题目的实际结果不同？

## 核心特性

- **统一配置，按需扩展**：项目只需指定候选、题目和验收方式，复杂需求在同一套 YAML 中增加可选字段；`cap-eval auto` 也生成并使用这套配置。
- **独立验收与两种运行模式**：可信本机开发使用独立进程及副本，正式评测使用 Docker 隔离、离线必过检查、私有标准及独立计量。
- **多机与动态分卡**：原生支持本机进程、单机 Docker 与 SSH 多机 Docker，自动探测 NVIDIA GPU / Ascend NPU 并按任务卡数整组分配租约。
- **精确的用量与计费**：内置 OpenAI / Anthropic / Gemini 宿主 API 中继与 11 种原生 CLI/SDK 日志解析，自带 `official` / `litellm` 价格快照与自定义价目表。
- **严格可复现与跨运行对比**：运行前冻结任务输入、候选版本、镜像 ID 与价格快照；支持复用已有基线，用 `compare` 自动核对可比条件。

---

## 安装

环境要求：Python >= 3.11。

```sh
python -m pip install -e .
```

## 30 秒跑通第一个评测

**不需要大模型、不需要 API Key、不需要 Docker，也不用改任何文件**，直接就能看到评测流程和报告长什么样：

```sh
cap-eval init demo
cd demo
cap-eval check
cap-eval run
```

默认模板会自动对比两个本地 Python 脚本（Workflow）。运行结束后，按终端最后打印的路径打开 `report-latest.md`，就能看到各候选的通过题数、耗时、逐题对比和失败原因。每次运行的历史报告都会保留，而 `report-latest.md` 始终指向最新一份。

> 如果终端提示找不到 `cap-eval`，可以用当前 Python 环境的 `python -m cap_eval` 代替。

---

## 快速上手：比较 Skill、Workflow 和裸 Agent

### 1. 创建 Skill 对照项目

本机先安装并登录 Codex 或 Claude Code（任选其一）。模板、手写新版 YAML 和 `auto` 都默认使用同一个软件环境；如果你还没做过全局配置，内置本机环境会优先选择具有可用 API 凭证的 CLI，否则复用已登录订阅（仅适合可信本机项目）。

```sh
cap-eval init my-eval --template skill
cd my-eval
```

### 2. 换成你自己的题目和候选

- `skills/word-count/`：这只是个示例。你可以在 `eval.yaml` 里直接填你现有 Skill 的目录或 `SKILL.md` 路径，不用把文件复制过来；Workflow 也一样，直接写现有脚本路径就行。
- `tasks/<题号>/prompt.md`：每道题的题目描述（必填）；如果需要初始代码或数据文件，放在同级 `workspace/` 目录下。
- `verify.py`：统一的验收脚本，按你的标准判断做没做对，并把 `pass`/`fail` 和原因写入框架指定的 JSON 文件。
- `eval.yaml`：统一的评测主配置文件。所有评测对象都写在 `candidates` 列表；`kind: agent` 是不带 Skill 的裸 Agent（默认 ID 为 `raw-agent`）。模型、凭证和执行环境默认继承软件 Profile（自定义 Workflow 自己调用模型时，仍需接入可靠用量采集）。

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

`reference` 只指定报告的参照方向。需要更多自定义时，直接在同一结构中增加字段，例如 `defaults` 或 `tasks.entries.<题号>`，不需要切换配置格式。

**不想手写 YAML？** 加载 [`cap-eval-config` Skill](skills/cap-eval-config/SKILL.md) 的整个目录（包含 references），或直接让你的 Agent 阅读仓库中的 SKILL.md 与配置示例。例如告诉它：

> 帮我比较已有的 ../my-skill、../workflow.py 和裸 Agent。题库在 ./tasks，按 ./acceptance.md 进行验收。生成 eval.yaml，只做预检，先不要运行。

它会核对已有路径和 Workflow 原始启动命令，必要时询问缺失的业务信息，生成或修改同一套 YAML 并完成预检，不自动启动实际评测。

如果你已经有现成的 Workflow 脚本，**不需要改它的源码**，直接在 `eval.yaml` 里按原本的启动方式写命令，CapEval 会自动替换题目和工作区占位符（也支持通过 `stdin`、固定文件或环境变量传参）：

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

`cap-eval check` 会在不调用模型的前提下，把候选、题目、模型、计费方式、运行环境和总试验数先列出来检查一遍。确认没问题后再执行 `run`。跑完打开终端打印的 `report-latest.md`，不用再手动运行 `report`。每次省略 `-o` 都会生成新运行目录；只有续跑同一份未变更的配置才复用原来的 `-o`，修改题目或候选后请换新目录。

报告里会清楚列出：
- 每个候选通过了多少试次、有效验收几次、一共花了多少 token 和时间（包含失败和重试的消耗）；多轮时还区分每轮均通过和至少通过一次的题数，未执行的候选单独标明；
- 同一道题同一轮里，哪些是双方都通过、只有一方通过、都失败，或者有一方没得出有效结果；
- 失败原因以及对应的 `stderr` 日志链接，重复原因合并列出；完整逐题记录及业务指标保存在 `report.json`。

> 说明：单次报告只客观展示各项实测数据，不打总分、不做候选排名或推荐；更低的原始消耗不等于更高的交付效率。没采集到用量的地方会标为未知，不会当成 0 来算。此外，本机直接运行缺少容器隔离，报告中会明确标注为“探索性观测”（仅作开发参考，正式对比请使用 Docker）。

### 其他可用模板

| 模板 | 适合什么场景 |
| --- | --- |
| `skill` | 对比 Skill 和同一个裸 Agent（也可顺便加 Workflow） |
| `script` | 两个 Python 脚本的离线对照，不需要模型和 API Key（默认模板） |
| `agent` | 本机用 Agent 自动做代码/质量验收 |
| `hybrid` | 先跑自动化脚本检查，通过后再让 Agent 验收 |
| `manual` | 人工验收，运行后报告里会给出 `judge` 录入命令 |

想无门槛体验的话，直接跑 `cap-eval init my-eval --template script`（默认就是它），不改任何文件就能看到一胜一负的对照报告。更多说明见 [模板指南](cap_eval/templates/README.md) 和 [真实 FSDPTraining 历史案例](examples/fsdp-onboarding/README.md)。

## 可选：全局管理模型、凭证和运行环境

如果只是跑离线示例，或者直接用本机默认环境，这一步可以跳过。当你需要统一切换模型、CLI 工具、远程机器或 Docker 环境时，可以使用全局 Profile：

```sh
cap-eval config show              # 查看当前全局配置和可用 Profile
cap-eval config use local-codex   # 切换默认 Profile（也可选 local-claude / local-api 等）
cap-eval config check             # 检查环境、CLI 和凭证是否就绪
```

首次执行 `config use` 会自动生成 `~/.cap-eval/config.yaml`（Windows 在用户主目录下）；如果只想先生成文件自己编辑，可以运行 `cap-eval config init`。出于安全考虑，API Key 请留在系统环境变量里，订阅凭证由 CLI 各自登录管理，不要写进 YAML 文件。正式评测需要严格隔离时，请使用 Linux Docker + API 凭证。详见 [全局环境配置（Profile）](docs/software-profiles.md)。

如果你想**不写任何 YAML** 直接快速试跑一个可信的本机 Skill，可以这样：

```sh
cap-eval auto --skill ./my-skill --with-baseline --tasks ./tasks --verifier ./verify.py --dry-run
```

先用 `--dry-run` 看一遍预检结果，确认无误后把 `--dry-run` 去掉就会真正开始跑。
> 小提示：不需要先创建全局配置，也不需要指定 `--profile default`。可用 `--write-config eval.yaml` 将参数导出为同一套 YAML；`profile: none`（或 `--profile none`）可关闭环境继承。

如果需要通过密码连接远程 SSH 机器，请额外安装 `ssh` 依赖：

```sh
python -m pip install -e ".[ssh]"
```

## 常用操作速查

| 我想做什么 | 在哪里改 / 用什么命令 |
| --- | --- |
| 增加或更换 Skill | `candidates` 中 `kind: skill` 的 `path`，直接引用已有目录或 SKILL.md |
| 增加或更换 Workflow | `candidates` 中 `kind: workflow` 的 `command`，填原有启动命令 |
| 加上裸 Agent 做对照组 | 增加 `kind: agent` 的候选，可用 `reference` 指定参照 ID |
| 添加评测题目 | 在 `tasks/` 下新建子目录，放入 `prompt.md`（可选附带 `workspace/`） |
| 修改验收标准 | 修改 `verifier`；单题特例写在 `tasks.entries.<题号>.verifier` |
| 统一切换模型、账号、镜像或机器 | 运行 `cap-eval config show` 查看，修改全局配置并切换 Profile |
| 跑之前检查配置和环境 | `cap-eval check` |
| 开始（或断点续跑）评测 | `cap-eval run` |
| 查看最新结果 | 打开终端最后打印的 `report-latest.md` |

**如果验收脚本自己报错了怎么办？**
不用担心被误判成候选失败：当验收脚本崩溃、超时或没写出合法结果文件时，这一轮会记为 `verification_error`（验收异常），**不会**把候选判负，也不会白白重跑候选。终端会直接打印报错尾部和完整日志路径。修好验收脚本后，换一个新的 `-o` 输出目录重新跑即可。
另外，如果这次运行的所有有效范围内全是异常或缺失（没有产生任何有效 `pass`/`fail`），`run` 会返回退出码 `2` 提醒你；只要正常完成验收（哪怕候选全部 `fail`）或处于人工待验收（`pending`），都算流程正常完成（退出码 `0`）。

## 功能与平台

| 模式 | Windows / macOS | Linux / WSL | 注意 |
| --- | --- | --- | --- |
| 本机 Workflow + 脚本或人工验收 | 支持 | 支持 | 无需模型 |
| 本机原生 Skill / Agent 及本机 Agent 验收 | 支持可信开发 | 支持可信开发 | 已登录 CLI 或宿主 API；不是严格隔离 |
| 严格 Docker + 宿主模型中继 | 使用 Linux/WSL 或远程 SSH Docker | 支持 | 需构建或准备镜像、宿主 API 凭证 |

## 进阶入口

- [让 Agent 帮你写 eval.yaml：配置生成 Skill](skills/cap-eval-config/SKILL.md)（只写配置、迁移与预检）。
- [让 Agent 帮你创建和执行评测：CapEval 操作 Skill](skills/cap-eval/SKILL.md)（完整评测流程）。
- [CLI 与报告](docs/cli-and-reports.md)：`auto --dry-run` 预检、`--write-config` 导出、人工验收和报告归档。
- [统一项目配置](docs/configuration.md)、[参数说明](docs/parameters.md)：从基础配置到逐题/逐候选覆盖。
- [SSH 执行机上对比 Workflow 与裸 Agent、自定义报告](docs/remote-workflow-example.md)。

---

## 评测流程一览

```mermaid
flowchart LR
    A["配置 / auto 参数"] --> B["check 预检与清单冻结"]
    B --> C["隔离执行候选（本机 / Docker / 多机分卡）"]
    C --> D["采集模型用量（宿主中继 / 原生日志）"]
    C --> E["独立验收（脚本 / 独立验收 Agent）"]
    D --> F["归档并生成 report-latest.md / report.json"]
    E --> F
    F --> G["compare 跨运行配对对比"]
```

---

## 文档导航

按需查阅以下专题文档：

| 文档 | 内容说明 |
| --- | --- |
| [V2 参数参考](docs/parameters.md) | 同一套配置的必填项、可选字段、统一默认值、CLI 参数 |
| [配置指南](docs/configuration.md) | 候选、题库与验收，逐题扩展、凭证模式、环境变量与占位符契约 |
| [验收机制指南](docs/verification.md) | 确定性脚本验收、独立验收 Agent（rubric / 审查 Skill / 离线工具）、`judge` 人工复核与 `import` 导入 |
| [运行环境、多机与动态分卡](docs/runtime-and-scheduling.md) | 本机进程 vs Docker 隔离、容器参数、SSH 多机认证、GPU/NPU 探测、动态分卡与断线租约回收 |
| [Token 用量与费用核算](docs/usage-and-pricing.md) | 宿主 API 中继、11 种原生日志格式、Claude Code 接入 GLM 等第三方渠道、`official`/`litellm`/自定义价目表 |
| [CLI 参考、报告与对比](docs/cli-and-reports.md) | 子命令用法、归档目录结构、通过率/耗时/成本指标解读、复用基线与 `compare` 核对规则 |
| [架构设计与核心原则](docs/architecture.md) | V2 设计理念、核心数据流与源码各模块职责 |

---

## 常用命令速查

```sh
cap-eval check eval.yaml                                  # 预检配置、机器、镜像、卡数与凭证（加 --json 输出结构化结果）
cap-eval run eval.yaml -o runs/exp1                       # 运行或续跑评测
cap-eval run eval.yaml --retry-infra -o runs/exp1         # 修复环境后仅重跑基础设施故障试验
cap-eval report runs/exp1 --prices litellm -o runs/re     # 使用其他价格快照离线重算报告
cap-eval usage claude-code out.jsonl --prices official    # 解析单次原生用量日志并估算费用
```

---

## 开发与测试

```sh
python -m pytest -q
```

源码按职责拆分为 `planning`、`execution`、`sandbox`、`reporting`、`accounting`、`adapters` 六个子包，命令行入口在 [`cap_eval/cli.py`](cap_eval/cli.py)，详见 [架构设计与核心原则](docs/architecture.md)。
