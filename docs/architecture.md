[← 返回首页](../README.md) · [配置指南](configuration.md) · [CLI 与报告](cli-and-reports.md)

# 架构设计与模块说明

CapEval 的核心目标是：**在可复现、可核对的隔离条件下，回答“不同 Agent / Skill / Workflow 在同一批任务上完成了多少题、花了多少 token、时间和费用”**。

## 目录

- [一、核心设计原则](#一核心设计原则)
- [二、一次评测的数据流](#二一次评测的数据流)
- [三、源码模块职责](#三源码模块职责)

---

## 一、核心设计原则

1. **同一套起点，公平对照**：所有候选从相同的初始工作区、任务提示、预算和隔离条件出发，默认采用 `balanced` 调度在不同题目和轮次间轮换候选顺序，减少模型服务时段波动偏差。
2. **版本锁定与可追溯**：运行前将任务输入、候选版本（Git 提交号 / SHA-256）、Docker 不可变镜像 ID、验收协议和价格表全部锁定写入 `manifest.json`。续跑和跨运行对比严格核对指纹。
3. **候选与验收彻底隔离**：候选可写工作区，验收阶段在独立会话/断网容器中以只读方式检查交付物，且私有用例和验收标准对候选不可见。
4. **账本诚实优先于强行凑数**：区分本地 API 代理账本（`host_relay`）、原生日志（`native_cli`）和控制器回执（`host_controller`）；用量覆盖不足、缺少档位或模型未知时如实标出缺口，不把估算值伪装成实测值。
5. **统一的配置入口与执行模型**：新项目统一声明候选、题目和验收对象，按需增加可选字段，`init` 与 `auto` 使用相同语法。配置层解析 Profile、默认值和单项覆盖后构建统一的执行计划，由执行内核锁定清单。

---

## 二、一次评测的数据流

```mermaid
flowchart LR
    A["YAML 配置 / auto 参数"] --> B["planning：编译与预检（check）"]
    B --> C["锁定 manifest.json 与输入快照"]
    C --> D["execution：按调度与分卡策略展开轮次"]
    D --> E["sandbox：本机 / Docker / SSH 多机动态分卡"]
    E --> F["执行候选（经 accounting 代理/原生日志统计用量）"]
    F --> T["多机任务调用训练控制器启动节点"]
    T --> G
    F --> G["独立验收（脚本或只读验收 Agent）"]
    G --> H["归档逐次结果、证据与用量"]
    H --> I["reporting：生成单次报告与跨运行 compare"]
    I --> J["可选 AI 报告：使用 Profile 中的独立配置"]
```

---

## 三、源码模块职责

| 目录 / 文件 | 职责 |
| --- | --- |
| [`cap_eval/cli.py`](../cap_eval/cli.py) | 命令行解析与 12 个子命令入口（`run`、`auto`、`init`、`check`、`config`、`report`、`analyze-failures`、`compare`、`freeze-prices`、`usage`、`import`、`ui`） |
| [`cap_eval/ui/`](../cap_eval/ui/) | 本地网页、配置预检、运行进度和归档读取 |
| [`cap_eval/planning/`](../cap_eval/planning/) | 统一项目结构及兼容转换（`project_config.py`）、Profile 继承（`profiles.py`）、解析与预检（`quickstart.py`）、执行计划和清单锁定（`config.py`） |
| [`cap_eval/execution/`](../cap_eval/execution/) | 轮次调度（`runner.py`、`trials.py`、`dynamic.py`）、独立验收 Agent（`reviewer.py`）、终端进度渲染（`progress.py`）、外部导入与历史裁决读取（`external.py`） |
| [`cap_eval/sandbox/`](../cap_eval/sandbox/) | Docker 容器隔离（`command_sandbox.py`）、远端 SSH Docker 与密码复用（`remote_docker.py`、`ssh_password.py`）、设备探测与跨机分卡（`resource_pool.py`）、多机训练和节点凭证（`distributed.py`、`distributed_ssh.py`、`worker_ssh.py`）、代理网络与 Windows 作业控制（`sandbox_network.py`、`windows_job.py`） |
| [`cap_eval/accounting/`](../cap_eval/accounting/) | 本地 API 代理统计（`metering.py`、`relay_protocols.py`）、11 种原生日志解析（`native_usage.py`、`usage.py`）、官方与 LiteLLM 价目快照及计费引擎（`pricing.py`、`litellm.py`） |
| [`cap_eval/reporting/`](../cap_eval/reporting/) | 单次评测报告（`report.py`、`decision.py`、`overview.py`）、AI 报告（`author.py`、`windows_agent.py`、`report_credentials.py`）、跨运行配对对比（`crossrun.py`）、可比条件和统计区间（`conditions.py`、`task_stats.py`） |
| [`cap_eval/metrics.py`](../cap_eval/metrics.py) · [`cap_eval/report_columns.py`](../cap_eval/report_columns.py) | 验收指标与报告自定义列的共享校验、显示和格式化 |
| [`cap_eval/adapters/`](../cap_eval/adapters/) | 外部评测适配器契约（`adapter_contract.py`）与 BenchFlow 后端集成（`benchflow_backend.py`） |
| [`cap_eval/native_harness.py`](../cap_eval/native_harness.py) | Codex / Claude Code 的 Skill 安装、触发检测与订阅凭证定位 |
| [`cap_eval/storage.py`](../cap_eval/storage.py) | 文件锁定、SHA-256 摘要、原子 JSON/文本读写与快照复制 |
