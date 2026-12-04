# CapEval

**CapEval** 是一个面向 Agent、Skill 与 Workflow 的配对评测框架。它让不同候选在**同一批任务、相同的起点与预算**下执行，再通过**独立验收**与**请求级用量账本**，回答最核心的问题：

> 每个候选完成了多少题？花了多少 token、时间和费用？相比基线是提升还是退化？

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

如果在 Windows 等客户端需要通过密码登录远程 SSH 执行机（含跳板机复用连接），额外安装 `ssh` 可选依赖：

```sh
python -m pip install -e ".[ssh]"
```

---

## 快速上手：一次评测中比较 Skill、Workflow 和裸 Agent

### 1. 创建 Skill 对照项目

本机安装 Codex 或 Claude Code，并先登录任一 CLI。以下模板默认使用可信本机订阅，不需要额外 API Key 或 Docker。若已配置模型 API Key，则可使用宿主 API 中继。

```sh
cap-eval init my-eval --template skill
cd my-eval
```

如果 `cap-eval` 不在 PATH，在安装 CapEval 的同一 Python 环境中使用 `python -m cap_eval` 替代命令。

### 2. 修改评测内容

- `skills/word-count/`：示例 Skill，换成你想测的 Skill（目录包含 SKILL.md）；在 `eval.yaml` 的 `skills` 中添加多个候选。
- `tasks/<id>/prompt.md`：每道题的提示，`workspace/` 是可选初始文件。缺少 prompt.md 会报错。
- `verify.py`：统一验收脚本，将 pass/fail 和证据写入约定的 JSON 文件。根据实际题目修改它。
- `eval.yaml`：`baseline: true` 加入裸 Agent；可取消注释 `workflows` 增加 Workflow 候选，显式指定 `harness` 与 `model` 控制模型条件。调用模型的自定义 Workflow 需要按用量指南配置计量，否则不能比较其 Token 效率。

### 3. 预检并执行

```sh
cap-eval check
cap-eval run -o runs/my-eval
```

预检展示候选、题目、凭证、运行机器和 `候选数 × 题目数 × 重复次数`。如果没配置 API Key 且已登录本机 CLI，确认 `trusted_local_subscription: true`（仅可信本机开发）。运行结束直接打开 `runs/my-eval/report-latest.md`，无需再运行 `report`。

本次报告优先展示通过数、总 Token、候选总耗时及各维度领先者；仅在同一批计划试验完整、条件无硬冲突时判断任务能力；唯一有通过记录的候选直接胜出，多种有效方案还需根据完整资源指标判断综合胜者或取舍。Token 未观测不当作零；本机结果明确标为探索性观测，正式受控对比仍需要严格隔离和计量证据。

### 其他可选模板

| 模板 | 适用场景 |
| --- | --- |
| `skill` | Skill vs 同一裸 Agent（可加 Workflow） |
| `script` | 两个 Python Workflow 的确定性对照，无模型 Key |
| `agent` | 可信本机 Agent 验收 |
| `hybrid` | 确定性门禁通过后 Agent 验收 |
| `manual` | 人工验收，报告给出 judge 命令 |

没有模型 CLI 时，可把第 1 步替换为 `cap-eval init my-eval --template script`，不改文件即可看到两候选实际通过与失败的对照报告。详见 [模板指南](cap_eval/templates/README.md)、[真实 FSDPTraining 历史案例](examples/fsdp-onboarding/README.md)。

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
