# CapEval

**CapEval** 是一个面向 Agent、Skill 与 Workflow 的配对评测框架。它让不同候选在**同一批任务、相同的起点与预算**下执行，再通过**独立验收**与**请求级用量账本**，回答最核心的问题：

> 每个候选完成了多少题？花了多少 token、时间和费用？哪些题目的实际结果不同？

## 核心特性

- **极简上手，平滑扩展**：支持一条 `cap-eval auto` 命令免写 YAML 试跑，也支持 5 行极简配置或完整 V2 配置。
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

**不需要模型、API Key、Docker，也不需要修改任何文件。**

```sh
cap-eval init demo
cd demo
cap-eval check
cap-eval run
```

默认模板是两个离线 Workflow 的对照。按终端最后给出的路径打开 `report-latest.md`，即可查看通过题数、耗时、逐题对照和失败原因。历史报告保留，最新报告路径始终不变。

如果 `cap-eval` 不在 PATH，在安装 CapEval 的同一 Python 环境中使用 `python -m cap_eval` 替代命令。

---

## 快速上手：一次评测中比较 Skill、Workflow 和裸 Agent

### 1. 创建 Skill 对照项目

安装并登录 Codex 或 Claude Code 任选其一。对于你信任的本机项目，Skill 模板自带 `profile: default`，若软件配置还不存在，会选用内置可信本机 Profile（优先已有 API 凭证，否则使用已登录订阅）；已配置环境则直接继承。

```sh
cap-eval init my-eval --template skill
cd my-eval
```

### 2. 修改评测内容

- `skills/word-count/`：仅是示例。直接在 `eval.yaml` 中填写现有 Skill 的目录或 SKILL.md 路径即可，无需复制；Workflow 同样可直接引用已有 Python 脚本。
- `tasks/<id>/prompt.md`：每道题的提示，`workspace/` 是可选初始文件。缺少 prompt.md 会报错。
- `verify.py`：统一验收脚本，将 pass/fail 和证据写入约定的 JSON 文件。根据实际题目修改它。
- `eval.yaml`：`baseline: true` 添加裸 Agent，可取消注释 `workflows` 加入 Workflow；`profile: default` 自动继承软件配置，不必重复指定模型或凭证。自定义 Workflow 仍需按其实际情况提供模型用量。

已有 Workflow 无需修改源代码：直接填写原有执行命令。CapEval 会替换任务与工作区占位符，支持命令行参数、stdin、固定输入文件以及自定义环境变量映射。

```yaml
workflows:
  - name: existing-workflow
    command: ["python", "../workflow-repo/main.py", "--task", "{prompt}", "--output", "{workspace}"]
```

### 3. 预检并执行

```sh
cap-eval check
cap-eval run -o runs/my-eval
```

预检展示候选、题目、请求模型（MODEL）、计费模式（BILLING）、计量方式（METERING）、运行环境和评测规模；使用登录订阅时选择可信本机 Profile。评测结束后直接打开 `runs/my-eval/report-latest.md`，不需要额外运行 `report`。

报告按候选逐一描述通过题数、有效验收数、总 Token 和候选总耗时，并列出同题同轮双方均通过、仅一方通过、均失败和无双有效判决的实测情况。失败原因及 stderr 链接直接出现在报告中，分别给出有可比证据的指标名次。不设指标权重、不提供综合胜者或选择建议；原始总消耗包含失败和重试，缺失用量不当作零。可信本机结果明确标为探索性观测。

### 其他可选模板

| 模板 | 适用场景 |
| --- | --- |
| `skill` | Skill vs 同一裸 Agent（可加 Workflow） |
| `script` | 两个 Python Workflow 的确定性对照，无模型 Key |
| `agent` | 可信本机 Agent 验收 |
| `hybrid` | 确定性门禁通过后 Agent 验收 |
| `manual` | 人工验收，报告给出 judge 命令 |

也可以使用 `cap-eval init my-eval --template script` 创建离线对照项目（默认）。详见 [模板指南](cap_eval/templates/README.md)、[真实 FSDPTraining 历史案例](examples/fsdp-onboarding/README.md)。

## 可选：统一管理模型、凭证和执行环境

只做离线示例或使用可信本机默认环境时，无需先设置全局配置。需要切换模型、CLI、机器或 Docker 环境时：

```sh
cap-eval config show
cap-eval config use local-codex  # 也可选 local-claude / local-api / 自定义 Profile
cap-eval config check
```

首次 `config use` 会自动创建软件配置文件 `~/.cap-eval/config.yaml`（Windows 为用户主目录下同名文件）。若只想生成可编辑配置，可手动运行 `cap-eval config init`。API Key 留在宿主环境，订阅凭证由 CLI 登录管理。可信本机模式不提供严格隔离；正式评测应配置 Linux Docker 和 API 凭证。详见 [软件 Profile 配置](docs/software-profiles.md)。

如需免 YAML 快速试跑可信的 Skill，可显式选择默认 Profile：

```sh
cap-eval auto --skill ./my-skill --with-baseline --tasks ./tasks --verifier ./verify.py --profile default --dry-run
```

确认预检后去掉 `--dry-run` 即可执行。为保持旧配置的凭证行为，在没有软件配置时，未显式选择 Profile 的 `auto` 和手写 YAML 不会自动复用登录订阅；可信本机任务可使用 `--profile default` 或在 YAML 中填写 `profile: default`。复杂 Workflow 或 Agent 验收建议用 YAML。

需要通过密码登录远程 SSH 执行机时，再额外安装 `ssh` 可选依赖：

```sh
python -m pip install -e ".[ssh]"
```

## 常用操作速查

| 我想做什么 | 在哪里修改或执行 |
| --- | --- |
| 增加或更换 Skill | eval.yaml 的 skills，直接填写已有 SKILL.md 路径 |
| 更换 Workflow | eval.yaml 的 workflows，填写原始 command |
| 加入裸 Agent 对照 | baseline: true |
| 增加题目 | tasks/ 下新增题目目录和 prompt.md，可附 workspace/ |
| 设置验收标准 | verifier（Python 脚本或独立 Agent rubric） |
| 更换模型、订阅、镜像或机器 | cap-eval config show；修改软件配置并选择 Profile |
| 查验评测环境 | cap-eval check |
| 开始评测 | cap-eval run |
| 查看最新报告 | report-latest.md（CLI 直接返回此路径） |

如果验收脚本报错，试次记为 verification_error，而不是候选失败；不会自动重跑候选。终端会给出错误原因和 stderr 日志路径。修复验收器后用新输出目录重新评测。若选定范围内所有试次都因异常或缺失而无法形成有效验收，run 返回退出码 2；已完成验收但候选全部 fail 不属于程序异常。人工待验收属于正常流程。

## 功能与平台

| 模式 | Windows / macOS | Linux / WSL | 注意 |
| --- | --- | --- | --- |
| 本机 Workflow + 脚本或人工验收 | 支持 | 支持 | 无需模型 |
| 本机原生 Skill / Agent 及本机 Agent 验收 | 支持可信开发 | 支持可信开发 | 已登录 CLI 或宿主 API；不是严格隔离 |
| 严格 Docker + 宿主模型中继 | 使用 Linux/WSL 或远程 SSH Docker | 支持 | 需构建或准备镜像、宿主 API 凭证 |

## 进阶入口

- [让 Agent 帮你创建和执行评测：CapEval 操作 Skill](skills/cap-eval/SKILL.md)。
- [CLI 与报告](docs/cli-and-reports.md)：`auto --dry-run` 预检、`--write-config` 导出、人工验收和报告归档。
- [极简与完整 YAML 配置](docs/configuration.md)、[参数说明](docs/parameters.md)。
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
| [V2 参数参考](docs/parameters.md) | 必填项、默认值、极简和完整 YAML 字段、CLI 参数 |
| [配置指南](docs/configuration.md) | 极简配置与完整配置配置示例、题库目录约定、凭证模式、环境变量与占位符契约 |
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
