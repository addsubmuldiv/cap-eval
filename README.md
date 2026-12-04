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

## 项目模板

| 模板 | 验收方式 |
| --- | --- |
| `script`（默认） | 本机可运行的确定性验收 |
| `agent` | 可信本机 Agent 审查（已登录 Codex）；可切换严格 Docker 模式 |
| `hybrid` | 确定性测试通过后独立 Agent 审查（本机开发或 Docker） |
| `manual` | 人工验收，完整 V2 配置 |

```sh
cap-eval init my-eval --template script
cd my-eval
cap-eval check
cap-eval run
```

复制后编辑 `eval.yaml`、`tasks/<id>/prompt.md`、可选 `workspace/` 与对应的验收文件。模板使用 V2 原生协议，不需要自行编写适配器。`agent` 和 `hybrid` 默认使用显式可信本机开发模式，先登录 Codex；无需 Docker。正式评测按模板注释切换 Docker 模式，并构建参考镜像。详见 [模板指南](cap_eval/templates/README.md)、[FSDPTraining 历史实战案例](examples/fsdp-onboarding/README.md)。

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

## SSH 执行机上对比 Workflow 和裸 Agent

把每道任务的提示放在 `tasks/<id>/prompt.md`，准备一个独立验收脚本 `verify.py`。下面是通用 Docker 题库的 `eval.yaml`。`baseline: true` 会为同一批任务加入裸 Codex。

```yaml
workflows:
  - name: onboarding
    path: ./workflows/onboard.py
baseline: true
harness: codex
model: your-model-id
tasks: ./tasks
verifier: ./verify.py
image: eval-runtime:local
usage: {provider: openai, metering: openai-relay}
repeats: 1
infra_retries: 0
```

把模型 ID 和镜像标签换成本题库使用的值。镜像需要预先放在执行机上。它需要有 Python、Codex CLI 和题库依赖。本例使用 OpenAI API，在执行机的环境中配置 `OPENAI_API_KEY`。会调用模型的 Workflow 读取 `CAP_EVAL_MODEL`，并使用框架提供的模型入口。已有宿主适配器的训练题库可以直接使用题库生成的完整 YAML。[配置指南](docs/configuration.md) · [运行环境](docs/runtime-and-scheduling.md)

### 在执行机上安装和启动

`eval-worker` 是你自己的 SSH 别名。先将 V2 源码和题库放到执行机。在 CapEval 源码目录安装，随后到 `eval.yaml` 所在目录启动。

```sh
ssh eval-worker
cd ~/cap-eval
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .

cd ~/eval-suite
cap-eval check eval.yaml &&
  cap-eval run eval.yaml --jobs 1 -o runs/workflow-vs-raw
```

同一题的候选使用同一验收脚本，交付和验收分别计时。命令结束后，运行目录中有 `report.md` 和 `report.json`。使用宿主适配器时，另按题库说明确认镜像、权重和设备可用。有些适配器在试次启动时才会在容器内实测设备。

### 在本机用 Codex 出报告

把原始报告拉回本机。下面的命令适用于本机 Linux 或 WSL，需在本机的命令环境中登录 Codex CLI，并准备 `bwrap`。

```sh
mkdir -p reports
mkdir reports/workflow-vs-raw
cd reports/workflow-vs-raw
scp eval-worker:eval-suite/runs/workflow-vs-raw/report.json .
scp eval-worker:eval-suite/runs/workflow-vs-raw/report.md .

cat > report-prompt.txt <<'PROMPT'
只输出可运行的 Python 源码，不加代码围栏。
脚本从 sys.argv[1] 读取 CapEval report.json，用标准库生成 Markdown 到 stdout。
顶层 matrix 是列表。每项含 task_id、repeat 和 results。
results 是以候选 ID 为键的字典。遍历 matrix 中每项的 results.items()，
每个候选写一行，以该候选对象中的 verdict 原值（如 pass 或 fail）作为判定。
列顺序为任务、轮次、候选、判定、候选耗时、独立验收耗时、输入和输出
token、框架重试次数、验收指标、最终失败原因。
分别读取 timing.candidate_seconds 和 timing.verifier_seconds。输入和输出 token 各自
累加 usage.by_model 的用量，保留覆盖状态。框架重试次数为 max(attempts - 1, 0)。
验收指标取 metrics，失败原因取该行最终判定的 reason。缺测写 —，零保留 0。
PROMPT

codex exec --skip-git-repo-check --sandbox read-only \
  --output-last-message report-renderer.py - < report-prompt.txt

bwrap --unshare-all --die-with-parent --ro-bind /usr /usr \
  --symlink usr/bin /bin --symlink usr/lib /lib --symlink usr/lib64 /lib64 \
  --dev /dev --proc /proc --tmpfs /tmp --chdir /tmp \
  --ro-bind "$PWD" /input --clearenv --setenv PATH /usr/bin \
  /usr/bin/python3 -I -S /input/report-renderer.py /input/report.json > report-codex.md
```

在 Windows 上已登录 Codex CLI 时，可在同一报告目录用 PowerShell 执行写脚本这一步，再用 WSL 执行上面的离线渲染命令。

```powershell
Get-Content .\report-prompt.txt -Raw -Encoding UTF8 |
  codex exec --skip-git-repo-check --sandbox read-only --output-last-message report-renderer.py -
```

分享 `report-codex.md` 前，对照 `report.json` 核对实际候选行、判定、耗时、用量和重试数。生成失败或数值有出入时，把错误和要修的列交给 Codex 改脚本，再重新执行。保留 `report.md` 和 `report.json` 供复核。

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
