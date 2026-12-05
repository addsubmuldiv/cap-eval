[← 返回首页](../README.md) · [配置指南](configuration.md) · [CLI 与报告](cli-and-reports.md) · [运行环境与分卡](runtime-and-scheduling.md)

# 验收机制指南

在 CapEval 中，**候选程序退出码为 0 不等于任务通过**。所有候选（原生 Agent、Skill、Workflow）完成工作后，都必须经过与候选隔离的独立验收阶段，才能得出 `pass` 或 `fail` 结论。

> Workflow 内部的自检、Review、修复循环属于“候选执行”的一部分；CapEval 的独立验收面向所有候选统一执行，且最终结论不会回传给候选继续修改。

## 目录

- [三种验收方式对比](#三种验收方式对比)
- [一、脚本自动验收](#一脚本自动验收)
  - [最小验收脚本示例](#最小验收脚本示例)
  - [判决状态与可信度](#判决状态与可信度)
  - [隔离与防篡改规则](#隔离与防篡改规则)
- [二、独立验收 Agent](#二独立验收-agent)
  - [可信本机开发模式（无 Docker）](#可信本机开发模式无-docker)
  - [严格 Docker 模式配置示例](#严格-docker-模式配置示例)
  - [执行流程](#执行流程)
  - [计量与对比注意事项](#计量与对比注意事项)
- [三、人工录入与外部导入](#三人工录入与外部导入)
  - [为 `pending` 试验录入人工结论](#为-pending-试验录入人工结论)
  - [导入外部运行结果](#导入外部运行结果)

---

## 三种验收方式对比

| 验收方式 | 适用场景 | 运行环境 | 判决产出 |
| --- | --- | --- | --- |
| **脚本自动验收** | 单测、输出比对、静态检查、短训指标门禁 | 本机或 Docker | 脚本写入 `CAP_EVAL_VERDICT_FILE` |
| **独立验收 Agent** | 代码审查、架构/风格评估、测试 + 人工标准结合 | 可信本机开发或 Linux Docker | 必过工具 + 独立审查 Agent |
| **人工录入 / 外部导入** | 需要人工复核的 `pending` 试验或外部系统结果 | 离线 CLI | `cap-eval judge` / `cap-eval import` |

---

## 一、脚本自动验收

最简单、最可靠的验收方式是提供一个 Python 脚本：

```yaml
verifier:
  kind: script
  path: ./verify.py
```

多个题目可以共用同一个验收脚本，通过 `CAP_EVAL_TASK_ID` 区分当前题目；特殊题目可以用 `tasks.entries.<id>.verifier` 配置独立验收器。已有验收命令也可以用 `kind: script` 和 `command: [program, ...]` 接入，只需按约定写出结果 JSON 文件。

### 最小验收脚本示例

```python
import json
import os
from pathlib import Path

workspace = Path(os.environ["CAP_EVAL_WORKSPACE"])
task_id = os.environ.get("CAP_EVAL_TASK_ID", "")

result_file = workspace / "result.txt"
passed = result_file.is_file() and result_file.read_text(encoding="utf-8").strip() == "expected"

verdict_payload = {
    "verdict": "pass" if passed else "fail",
    # 可选：附加理由或业务指标
    "reason": "matched expected output" if passed else "output mismatch",
    # "metrics": {"speedup": 1.42},
    # "evidence_trust": "independent",
}
Path(os.environ["CAP_EVAL_VERDICT_FILE"]).write_text(
    json.dumps(verdict_payload, ensure_ascii=False),
    encoding="utf-8",
)
```

### 判决状态与可信度

- **`pass` / `fail`**：有效验收结果，计入通过率分母。
- **`infra_error`**：环境或网络故障（或验收器显式报告的可恢复环境错误），不计入通过率分母，会按重试策略自动重跑。
- **`verification_error`**：验收脚本本身崩溃、超时或没写出合法结果文件，**不算候选失败，也不重跑候选**（终端和报告会给出日志路径方便排查）。
- **`pending`**：待人工复核，后续通过 `cap-eval judge` 补录最终结果。
- **`evidence_trust`**：验收器可标注证据来源为 `independent`（独立验算）、`mixed` 或 `cooperative`（依赖候选自身回执）。

### 隔离与防篡改规则

- 验收脚本、私有用例和参考答案必须放在候选工作区之外。
- 在 Docker 模式下，验收阶段运行在**独立的断网容器**中，工作区以**只读**方式挂载，且仅验收容器可见 `verifier_inputs` 声明的私有材料。
- 候选超时或异常退出后，若工作区已有交付物，CapEval 仍按同一验收条件检查该产物；未达标记为 `fail`。

---

## 二、独立验收 Agent

当任务既有客观必过检查（如单测、构建），又需要结合代码质量、设计规范或 diff 进行主观判断时，可使用可信本机开发模式或 Linux Docker 严格模式。

### 可信本机开发模式（无 Docker）

```yaml
trusted_local_subscription: true
verifier:
  kind: agent
  agent: codex
  runtime: local
  rubric: ./acceptance.md
  usage: {billing: subscription}
defaults: {verifier_timeout_seconds: 600}
```

这种模式适合本地开发调试，不需要 Docker 或远程机器：
- **凭证与隔离**：已登录本机 Codex / Claude CLI 时可以直接复用订阅（也支持本地 API 代理）。候选和验收器各自使用独立的工作目录与会话，验收阶段以只读方式检查提交副本。
- **适用边界**：因为还是普通本机进程，没有容器级别的文件系统和网络隔离，所以不能拿它来防“作弊”或保护隐藏测试题。本机验收的结果在报告中会标为本地开发参考；正式评测请使用下方的 Docker 模式。

### 严格 Docker 模式配置示例

```yaml
image: eval-review:v1
tasks:
  directory: ./tasks
verifier:
  kind: agent
  agent: codex                 # 支持 codex 或 claude-code
  model: auto                  # 可选，默认 auto；显式指定模型会随计划锁定
  rubric: ./acceptance.md      # 必填：题库共用验收标准
  skills:                      # 可选：给验收 Agent 安装审查 Skill
    - ./review-skills/code-review
  tools:                       # 可选：先在断网容器运行的必过检查脚本
    tests: ./verify.py
```

- **单题补充标准**：在某道题的 `prompt.md` 同级目录下放置 `acceptance.md`，会自动追加到该题的验收标准中，且对候选不可见。
- **环境要求**：`image` 中需预装所选 CLI（`codex` 或 `claude`）以及 `tools` 脚本所需的 Python 运行环境。

### 执行流程

```mermaid
flowchart LR
    A["候选交付工作区"] --> B["阶段 1：断网容器执行 tools 必过检查"]
    B -->|任一必过检查失败| C["直接判定 fail"]
    B -->|全部通过| D["阶段 2：独立只读容器启动验收 Agent"]
    D --> E["读取只读交付物 + 工具回执 + 私有 rubric"]
    E --> F{"证据是否充分?"}
    F -->|充分| G["判定 pass / fail（附文件行号或 tool:tests 引用）"]
    F -->|不足| H["记为 pending 等待人工复核"]
```

### 计量与对比注意事项

- 严格 Docker 验收使用独立本地 API 代理，不支持订阅；可信本机验收可使用订阅，其模型用量来自客户端日志，不保证服务端确认。两种模式的耗时、token 与费用均单独归档，不混入候选执行成本。
- `rubric`、`skills`、`tools` 和 `model` 都会随运行清单锁定。若两次运行更改了验收标准、审查 Skill、检查工具或验收模型，`cap-eval compare` 会将其标记为不可直接正式对比。

---

## 三、人工录入与外部导入

人工验收使用 `verifier: {kind: manual}`，运行后结果为 `pending`。

### 为 `pending` 试验录入人工结论

```sh
cap-eval judge runs/my-eval \
  --task task-01 \
  --candidate workflow \
  --repeat 1 \
  --verdict pass \
  --evidence ./review-notes.md \
  --reason "Verified edge case handling manually"
```

可多次传入 `--evidence` 附加多份证据文件；录入后会刷新运行目录中的 `report.json`，并输出本次 Markdown 报告的路径，旧 Markdown 会保留。

### 导入外部运行结果

若某个历史 Workflow 只能在外部环境运行，可先锁定清单再导入标准结果包：

```sh
cap-eval run eval.yaml --prepare-only -o runs/external
cap-eval import runs/external results.json
```

`results.json` 需包含与归档匹配的 `manifest_fingerprint` 及 `records` 列表：

```json
{
  "manifest_fingerprint": "<manifest.json 中的 fingerprint>",
  "records": [
    {
      "task_id": "task-01",
      "candidate_id": "legacy-workflow",
      "repeat": 1,
      "verdict": "pass",
      "evidence": ["logs/task-01.log"],
      "native_usage": {
        "format": "claude-code",
        "file": "logs/claude.jsonl",
        "provider": "zhipu"
      }
    }
  ]
}
```

其中 `native_usage` 中的文件路径相对于导入文件所在目录，导入时会随记录一起归档。
