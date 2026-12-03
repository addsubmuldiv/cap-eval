# CapEval

**CapEval** 是一个面向 Agent、Skill 与 Workflow 的配对评测框架。它让不同候选在**同一批任务、相同的起点与预算**下执行，再通过**独立验收**与**请求级用量账本**，回答最核心的问题：

> 每个候选完成了多少题？花了多少 token、时间和费用？相比基线是提升还是退化？

## 核心特性

- **极简上手，平滑扩展**：支持一条 `cap-eval auto` 命令免写 YAML 试跑，也支持 5 行极简配置或完整 V2 配置。
- **候选与验收彻底隔离**：支持确定性脚本验收与只读的**独立验收 Agent**（离线必过检查 + 私有标准/审查 Skill + 独立计量）。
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

## 5 分钟快速上手

### 方式 1：跑通自带示例（无需模型 Key）

```sh
cap-eval run examples/workflow/eval.yaml -o runs/example-workflow
```

运行完成后，直接查看生成的 `runs/example-workflow/report.md` 和 `report.json`。更多示例见 [examples/README.md](examples/README.md)。

### 方式 2：免写 YAML 一键评测自己的题库

把每道题的描述放到 `tasks/<题目ID>/prompt.md`（可选放 `workspace/` 作为初始文件），准备一个验收脚本 `verify.py`，直接执行：

```sh
# 评测一个 Python Workflow
cap-eval auto --workflow review=./workflows/review.py --tasks ./tasks --verifier ./verify.py

# 评测 Skill 并自动对比裸基线（Codex / Claude Code）
cap-eval auto --skill ./skills/review --with-baseline --tasks ./tasks --verifier ./verify.py
```

### 方式 3：使用极简 `eval.yaml`（推荐）

```yaml
skills:
  - ./skills/review
workflows:
  - name: review-wf
    path: ./workflows/review.py
baseline: true
tasks: ./tasks
verifier: ./verify.py
```

先预检环境、路径与凭证，再正式执行并查看报告：

```sh
cap-eval check eval.yaml
cap-eval run eval.yaml -o runs/review
cap-eval report runs/review
```

---

## 评测流程一览

```mermaid
flowchart LR
    A["配置 / auto 参数"] --> B["check 预检与清单冻结"]
    B --> C["隔离执行候选（本机 / Docker / 多机分卡）"]
    C --> D["采集模型用量（宿主中继 / 原生日志）"]
    C --> E["独立验收（脚本 / 独立验收 Agent）"]
    D --> F["归档并生成 report.md / report.json"]
    E --> F
    F --> G["compare 跨运行配对对比"]
```

---

## 文档导航

按需查阅以下专题文档：

| 文档 | 内容说明 |
| --- | --- |
| [配置指南](docs/configuration.md) | 极简配置与完整配置全字段说明、题库目录约定、凭证模式、环境变量与占位符契约 |
| [验收机制指南](docs/verification.md) | 确定性脚本验收、独立验收 Agent（rubric / 审查 Skill / 离线工具）、`judge` 人工复核与 `import` 导入 |
| [运行环境、多机与动态分卡](docs/runtime-and-scheduling.md) | 本机进程 vs Docker 隔离、容器参数、SSH 多机认证、GPU/NPU 探测、动态分卡与断线租约回收 |
| [Token 用量与费用核算](docs/usage-and-pricing.md) | 宿主 API 中继、11 种原生日志格式、Claude Code 接入 GLM 等第三方渠道、`official`/`litellm`/自定义价目表 |
| [CLI 参考、报告与对比](docs/cli-and-reports.md) | 全部 9 个子命令用法、归档目录结构、通过率/耗时/成本指标解读、复用基线与 `compare` 核对规则 |
| [架构设计与核心原则](docs/architecture.md) | V2 设计理念、核心数据流与源码各模块职责 |

---

## 常用命令速查

```sh
cap-eval check eval.yaml                                  # 预检配置、机器、镜像、卡数与凭证（加 --json 输出结构化结果）
cap-eval run eval.yaml -o runs/exp1                       # 运行或续跑评测
cap-eval run eval.yaml --only workflow -o runs/exp2       # 仅运行指定候选，复用已有基线
cap-eval run eval.yaml --retry-infra -o runs/exp1         # 修复环境后仅重跑基础设施故障试验
cap-eval report runs/exp1 --prices litellm -o runs/re     # 使用其他价格快照离线重算报告
cap-eval compare --arm raw=runs/base:raw --arm wf=runs/exp2:workflow --baseline raw -o runs/cmp
cap-eval usage claude-code out.jsonl --prices official    # 解析单次原生用量日志并估算费用
```

---

## 开发与测试

```sh
python -m pytest -q
```

源码按职责拆分为 `planning`、`execution`、`sandbox`、`reporting`、`accounting`、`adapters` 六个子包，命令行入口在 [`cap_eval/cli.py`](cap_eval/cli.py)，详见 [架构设计与核心原则](docs/architecture.md)。
