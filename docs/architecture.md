[← 返回首页](../README.md) · [配置指南](configuration.md) · [CLI 与报告](cli-and-reports.md) · [运行环境与分卡](runtime-and-scheduling.md)

# 架构设计与开发者指南

如果你想了解 CapEval 内部是如何运作的，或者希望参与功能开发、Bug 修复与维护，这篇文档会帮你快速建立全局视角。

CapEval 的核心目标可以浓缩为一句话：

> **在可复现、可核对的隔离条件下，回答“不同 Agent / Skill / Workflow 在同一批任务上完成了多少题，以及各自花了多少 Token、时间和费用”。**

## 目录

- [一、为什么这样设计：五大核心原则](#一为什么这样设计五大核心原则)
- [二、系统整体分层架构](#二系统整体分层架构)
- [三、四条核心运行链路](#三四条核心运行链路)
  - [1. 配置合并与清单锁定](#1-配置合并与清单锁定)
  - [2. 单次试验（Trial）的生命周期与容错](#2-单次试验trial的生命周期与容错)
  - [3. 多机调度、分卡与分布式训练拓扑](#3-多机调度分卡与分布式训练拓扑)
  - [4. 本地 API 代理计量与费用账本](#4-本地-api-代理计量与费用账本)
- [四、源码目录与模块职责](#四源码目录与模块职责)
- [五、开发者上手与扩展指南](#五开发者上手与扩展指南)
  - [本地开发与测试](#本地开发与测试)
  - [常见扩展点：我想改某个功能该看哪？](#常见扩展点我想改某个功能该看哪)
  - [协作与代码约定](#协作与代码约定)

---

## 一、为什么这样设计：五大核心原则

阅读源码前，先了解这 5 条约束——它们解释了代码里很多看似“严格”的校验逻辑：

1. **同一套起点，公平对照**
   所有候选从完全相同的初始工作区、提示词、超时预算和隔离条件出发。调度器默认采用 `balanced` 策略，在不同题目和轮次间交错轮换候选顺序，避免模型服务在不同时间段波动带来的偏差。
2. **先锁定再执行，一切可追溯**
   真正跑题目之前，`planning` 层会把生效配置、题目输入、候选源码/Skill 快照、Docker 不可变镜像 ID（`sha256:...`）、验收规则与价格表全部冻结到 `manifest.json`。断点续跑和跨运行 `compare` 都会严格核对指纹，防止“悄悄改了题还拿来对比”。
3. **候选与验收彻底隔离**
   候选拥有可写的工作区；但候选结束后，独立验收阶段会在独立进程或**断网容器**中以**只读**方式挂载交付物，且私有测试用例和评分标准（`rubric`）全程对候选不可见。
4. **账本诚实优先于强行凑数**
   用量账本明确区分数据来源：宿主机代理实测（`host_relay`）、CLI 原生日志（`native_cli`）、候选自报（`command_reported`）与控制器回执（`host_controller`）。遇到断流、未知模型或缺少计价档位时，如实标注 `partial` / `unknown`，绝不把缺失当成 `0` 或拿估算值冒充实测值。
5. **配置分层解耦，内核高度统一**
   无论是手写 `eval.yaml`、`cap-eval auto` 命令行，还是通过 Web UI 表单生成，最终都会经由同一套配置编译器合并全局 Profile 与项目覆盖项，产出一份标准的执行计划交给内核执行。

---

## 二、系统整体分层架构

CapEval 采用清晰的**分层 + 子系统解耦**架构，上层负责交互与编译，中层负责调度编排，下层由沙箱、计量、报告三大子系统以及存储/适配器基础设施支撑：

```mermaid
flowchart TB
    subgraph Entry["1. 入口与交互层"]
        CLI["CLI 命令行 (cap_eval/cli.py)"]
        WebUI["本地 Web UI 与 AI 配置助手 (cap_eval/ui/)"]
    end

    subgraph Planning["2. 配置编译与预检层 (cap_eval/planning/)"]
        Profiles["全局 Profile 继承 (profiles.py)"]
        ProjectCfg["统一项目配置解析 (project_config.py)"]
        Preflight["零费用预检 (quickstart.py)"]
        Manifest["计划编译与清单锁定 (config.py)"]
    end

    subgraph Execution["3. 调度与执行内核 (cap_eval/execution/)"]
        Runner["主调度与并发控制 (runner.py / dynamic.py)"]
        Trials["单次试次状态机 (trials.py / harness.py)"]
        Reviewer["独立验收 Agent (reviewer.py)"]
        Progress["终端与实时进度 (progress.py / external.py)"]
    end

    subgraph Subsystems["4. 三大核心支撑子系统"]
        Sandbox["沙箱与多机分卡 (cap_eval/sandbox/)"]
        Accounting["代理计量与费用账本 (cap_eval/accounting/)"]
        Reporting["报告生成与跨运行对比 (cap_eval/reporting/)"]
    end

    subgraph Infra["5. 基础层与外部适配"]
        Storage["原子读写 / 文件锁 / 摘要 (storage.py)"]
        Harness["Codex & Claude Code 适配 (native_harness.py)"]
        Adapters["外部评测适配与 BenchFlow (cap_eval/adapters/)"]
    end

    CLI --> Profiles
    CLI --> Preflight
    CLI --> Runner
    CLI --> Reporting
    WebUI --> Preflight
    WebUI --> CLI
    WebUI --> Reporting

    Profiles --> ProjectCfg --> Preflight --> Manifest
    Manifest --> Runner
    Runner --> Trials
    Trials --> Reviewer
    Runner --> Progress

    Trials --> Sandbox
    Trials --> Accounting
    Trials --> Harness
    Trials --> Adapters
    Reviewer --> Sandbox
    Reviewer --> Accounting

    Runner --> Reporting
    Accounting --> Reporting

    Manifest --> Storage
    Trials --> Storage
    Sandbox --> Storage
    Reporting --> Storage
```

---

## 三、四条核心运行链路

### 1. 配置合并与清单锁定

新手常困惑：“Profile、项目 `eval.yaml`、单题 `task.yaml` 和命令行参数同时存在时，到底谁生效？”
CapEval 在 `planning` 阶段按以下优先级自左向右逐级合并，预检通过后一次性冻结为不可变的 `manifest.json`：

```mermaid
flowchart LR
    D["内置默认值"] --> P["全局 Profile (~/.cap-eval/config.yaml)"]
    P --> E["项目 eval.yaml (顶层与 defaults)"]
    E --> T["单题覆盖 (task.yaml -> tasks.entries)"]
    T --> C["命令行参数 (--profile / --only / --jobs)"]
    C --> CHK["preflight 预检 (零模型费用)"]
    CHK --> LOCK["冻结 manifest.json + inputs/ 快照"]
```

- **覆盖规则**：绝大多数标量与对象参数都是**后者覆盖前者**；`defaults`、`usage`、`env` 按子字段合并；自定义 `metrics` 与 `report_columns` 会合并展示，重名时预检直接报错。
- **为什么预检不花钱**：`quickstart.py` 中的 `preflight` 只检查路径存在性、凭证就绪、Docker 镜像 ID、SSH 连通性与空闲卡数，绝不调用大模型，也不会自动拉取镜像。

### 2. 单次试验（Trial）的生命周期与容错

一次评测由多组 `(task_id, candidate_id, repeat)` 组成，每组称为一个 **Trial**；每次实际执行称为一次 **Attempt**（如 `attempt-0001`）。下面是单个 Attempt 从申领资源到落盘归档的完整生命周期：

```mermaid
flowchart TD
    Start["调度器派发 Trial"] --> Lease["向 ResourcePool 申领机器与设备租约"]
    Lease -->|等卡超时| Wait["记录到 resource-wait.json (不扣重试次数)"]
    Lease -->|申领成功| Snap["准备干净工作区副本与提示词快照"]
    Snap --> Cand["阶段 1: 执行候选 (本机 / Docker / 代理计量)"]
    Cand --> CheckInfra{"是否发生环境或网络故障?"}
    CheckInfra -->|是| Retry{"剩余 infra_retries > 0?"}
    Retry -->|是| NextAttempt["释放租约并进入下一次 attempt"]
    Retry -->|否| InfraErr["标记 infra_error (不计入通过率分母)"]
    CheckInfra -->|否| Verify["阶段 2: 独立验收 (只读工作区 + 断网容器)"]
    Verify --> VState{"验收器是否产出合法判决?"}
    VState -->|崩溃 / 超时 / 无合法 JSON| VErr["标记 verification_error (不判候选失败，不重跑候选)"]
    VState -->|产出 pass 或 fail| Done["归档 record.json / usage.json / verdict.json"]
    Done --> Release["清理容器并归还设备租约"]
    InfraErr --> Release
    VErr --> Release
```

**关键设计细节**：
- **候选与验收共享同一租约**：在多卡/多机模式下，同一轮的候选与验收共用该轮分到的卡，避免验算阶段重新排队；直到容器清理被宿主机确认后，租约才会归还空闲池。
- **把“环境坏了”和“验收脚本写错了”彻底分开**：
  - `infra_error`（如 SSH 断线、容器命名空间异常、上游网关临时故障）会自动按 `infra_retries` 重试，也可事后用 `--retry-infra` 补跑；
  - `verification_error`（如 `verify.py` 抛异常或验收 Agent 未给出有效证据）绝不误伤候选，也不浪费钱重跑候选。

### 3. 多机调度、分卡与分布式训练拓扑

当配置了 `machines: [local, "ssh://worker-a", ...]` 或多节点分布式训练 `multinode` 时，`sandbox` 子包负责把控制端（你运行 `cap-eval` 的机器）与多台执行机串联起来：

```mermaid
flowchart LR
    subgraph Control["控制端 (本机 Linux / WSL / Windows)"]
        Sched["动态调度器 (dynamic.py)"]
        Pool["跨机资源池 (resource_pool.py)"]
        Relay["本地 API 计量代理 (metering.py)"]
        DistCtrl["多机训练控制器 (distributed.py)"]
    end

    subgraph WorkerA["执行机 A (Local 或 SSH Worker)"]
        DockerA["Docker Engine"]
        CandA["候选容器 (只暴露分配的 GPU/NPU)"]
        VerA["独立验收容器 (断网 + 只读工作区)"]
    end

    subgraph WorkerB["执行机 B (SSH Worker / 训练节点)"]
        DockerB["Docker Engine"]
        TrainB["训练容器 (capeval-job 拉起)"]
    end

    Sched --> Pool
    Pool -->|"探测 npu-smi / nvidia-smi 与镜像 ID"| DockerA
    Pool -->|"整组分配卡与租约"| DockerB
    CandA <-->|"独立 SSH 远端端口转发"| Relay
    CandA -->|"交付物只读挂载"| VerA
    CandA -->|"capeval-job run"| DistCtrl
    DistCtrl -->|"注入 MASTER_ADDR / NODE_RANK"| TrainB
```

- **大卡任务优先**：调度器优先满足需要卡数最多的任务，同机一次性拿齐整组卡，避免多卡任务被零散单卡任务“饿死”。
- **断线安全回收**：所有资源租约写入 `resource-leases.json`（分布式作业写入 `distributed-leases/`）。如果中途断网导致清理状态未知，租约会保守保留，防止把仍在跑残留容器的卡分给新任务；恢复连接后用同一 `-o` 目录续跑，框架会核对远端 Docker 宿主机身份并安全回收旧容器。

### 4. 本地 API 代理计量与费用账本

在严格 Docker 评测中，**真实 API Key 永远不进入候选容器**。模型请求经由宿主机上的本地代理转发并记账：

```mermaid
sequenceDiagram
    participant C as 候选容器 / 进程
    participant R as 宿主机本地代理 (metering.py)
    participant U as 上游模型 API (OpenAI / Anthropic / Gemini)
    participant L as 归档账本 (usage.json + pricing.py)

    Note over C,R: 容器仅拿到指向宿主机代理的 Base URL 与临时令牌
    C->>R: 发送模型请求 (HTTP / SSE 流式)
    R->>U: 注入宿主机真实 API Key 并转发请求
    U-->>R: 返回响应与 usage 字段
    R-->>C: 透传响应给候选
    R->>L: 实时追加 model-requests.jsonl (记录耗时 / TTFT / 原始 Token)
    Note over L: 试次结束时汇总为 usage.json，并按锁定价格表计算费用与覆盖度
```

如果使用本机订阅模式或导入外部日志，则由 `native_usage.py` 解析 11 种原生 CLI/SDK 日志格式，统一归一化为 `uncached_input_tokens`、`cache_read_input_tokens`、`cache_write_input_tokens`、`output_tokens` 四个口径，再交由 `pricing.py` 按运行前锁定的价格快照核算费用。

---

## 四、源码目录与模块职责

整个包位于 [`cap_eval/`](../cap_eval/)，核心代码按职责拆分为 **7 个子包**和少量共享基础模块：

| 目录 / 文件 | 核心职责 | 关键文件导览 |
| --- | --- | --- |
| [`cap_eval/cli.py`](../cap_eval/cli.py) | 命令行解析与 12 个子命令入口 | `run`、`auto`、`init`、`check`、`config`、`report`、`analyze-failures`、`compare`、`freeze-prices`、`usage`、`import`、`ui` |
| [`cap_eval/planning/`](../cap_eval/planning/) | 配置解析、Profile 继承、零费用预检与清单冻结 | `profiles.py`（全局 Profile）、`project_config.py`（统一项目结构与旧版兼容）、`quickstart.py`（`preflight` 预检）、`config.py`（计划编译与 `manifest.json` 锁定）、`templates.py`（`init` 模板）、`report_metrics.py` |
| [`cap_eval/execution/`](../cap_eval/execution/) | 试验调度、试次生命周期与独立验收 | `runner.py`（总控入口）、`dynamic.py`（动态多机分卡调度）、`trials.py`（单次 Trial/Attempt 执行）、`harness.py`（原生 CLI 执行封装）、`reviewer.py`（独立验收 Agent）、`progress.py`（终端实时面板）、`external.py`（外部结果导入）、`failure_analysis.py`（批量失败日志分析） |
| [`cap_eval/sandbox/`](../cap_eval/sandbox/) | 本机/容器隔离、SSH 多机、设备池与分布式训练 | `command_sandbox.py`（Docker 容器隔离）、`remote_docker.py` & `ssh_password.py`（SSH 远端 Docker 与密码复用）、`resource_pool.py`（GPU/NPU 探测与租约池）、`distributed.py` / `distributed_ssh.py` / `worker_ssh.py` / `job_client.py`（多机训练与 `capeval-job`）、`sandbox_network.py`（代理网络）、`windows_job.py`（Windows 进程树清理） |
| [`cap_eval/accounting/`](../cap_eval/accounting/) | 模型代理计量、原生日志解析与价格引擎 | `metering.py` & `relay_protocols.py`（OpenAI / Anthropic / Gemini 本地代理）、`native_usage.py` & `usage.py`（11 种 CLI/SDK 日志解析与归一化）、`pricing.py` & `litellm.py`（内置官方/LiteLLM 价目与计费）、`evaluation_credentials.py`（本机保存的评测 Key） |
| [`cap_eval/reporting/`](../cap_eval/reporting/) | 单次报告、AI 报告与跨运行配对对比 | `report.py` / `overview.py` / `decision.py` / `failures.py` / `report_files.py`（标准报告与总表）、`author.py` / `windows_agent.py` / `report_credentials.py` / `script_runner.py`（容器与 Windows AI 报告 Agent）、`crossrun.py` / `conditions.py` / `task_stats.py`（`compare` 可比性核对与统计区间） |
| [`cap_eval/ui/`](../cap_eval/ui/) | 本地 Web 界面、实时日志流与 AI 配置助手 | `server.py`（HTTP 服务与 API）、`live_events.py`（实时运行进度推送）、`config_assistant.py` & `config_evidence.py`（AI 辅助填写配置）、`model_catalog.py`（模型与服务商预设）、`static/`（前端 HTML/JS/CSS） |
| [`cap_eval/adapters/`](../cap_eval/adapters/) | 外部评测后端契约与集成 | `adapter_contract.py`（宿主适配器协议）、`benchflow_backend.py`（BenchFlow 后端接入） |
| 顶层共享模块 | 全链路复用的基础工具 | [`storage.py`](../cap_eval/storage.py)（原子写、文件锁、SHA-256 摘要）、[`native_harness.py`](../cap_eval/native_harness.py)（Codex / Claude Code 的 Skill 注入与触发检测）、[`metrics.py`](../cap_eval/metrics.py) & [`report_columns.py`](../cap_eval/report_columns.py)（指标与报告列校验）、[`diagnostics.py`](../cap_eval/diagnostics.py)、[`yaml_config.py`](../cap_eval/yaml_config.py) |

---

## 五、开发者上手与扩展指南

### 本地开发与测试

1. **安装可编辑开发包**（要求 Python >= 3.11）：
   ```sh
   python -m pip install -e .
   # 如需调试带密码的 SSH 多机功能，额外安装 paramiko：
   python -m pip install -e ".[ssh]"
   ```
2. **运行全量测试**：
   ```sh
   python -m pytest -q
   ```
3. **按模块快速跑单测**（[`tests/`](../tests/) 下按功能拆分了 25 个测试文件）：
   ```sh
   python -m pytest tests/test_unified_config.py tests/test_profiles.py -q   # 配置与 Profile
   python -m pytest tests/test_core.py tests/test_reviewer.py -q             # 核心执行与独立验收
   python -m pytest tests/test_metering.py tests/test_usage_pricing.py -q    # 代理计量与价格核算
   python -m pytest tests/test_resource_pool.py tests/test_distributed.py -q # 分卡资源池与多机训练
   python -m pytest tests/test_ui_server.py -q                               # 本地 Web UI 服务
   ```

> 说明：带 `live` 字样的测试（如 `test_command_docker_live.py`）依赖真实 Linux Docker 环境，本机无 Docker 时会自动跳过。

### 常见扩展点：我想改某个功能该看哪？

| 你想做什么 | 建议阅读与修改的入口 | 对应测试文件 |
| --- | --- | --- |
| 新增一个 CLI 子命令或参数 | [`cap_eval/cli.py`](../cap_eval/cli.py) | `tests/test_core.py`、`tests/test_quickstart.py` |
| 新增 `eval.yaml` 或 Profile 字段 | [`planning/project_config.py`](../cap_eval/planning/project_config.py) → [`planning/profiles.py`](../cap_eval/planning/profiles.py) → [`planning/quickstart.py`](../cap_eval/planning/quickstart.py) → [`planning/config.py`](../cap_eval/planning/config.py) | `tests/test_unified_config.py`、`tests/test_profiles.py` |
| 新增一种原生 CLI/SDK 的 Token 日志解析 | [`accounting/native_usage.py`](../cap_eval/accounting/native_usage.py) 与 [`accounting/usage.py`](../cap_eval/accounting/usage.py)（注册到 `NATIVE_FORMATS`） | `tests/test_usage_pricing.py` |
| 更新内置模型价格表或计费规则 | [`accounting/pricing.py`](../cap_eval/accounting/pricing.py)、`official-prices.json`、`litellm-snapshot.json` | `tests/test_usage_pricing.py` |
| 接入新的报告 Agent CLI 或模型服务商 | [`reporting/windows_agent.py`](../cap_eval/reporting/windows_agent.py)、[`ui/model_catalog.py`](../cap_eval/ui/model_catalog.py)，先阅读 [报告 Agent 设计](design-report-agent.md) | `tests/test_ui_server.py`、`tests/test_report_metrics.py` |
| 修改报告表格、指标统计或跨运行对比逻辑 | [`reporting/report.py`](../cap_eval/reporting/report.py)、[`reporting/overview.py`](../cap_eval/reporting/overview.py)、[`reporting/crossrun.py`](../cap_eval/reporting/crossrun.py) | `tests/test_single_run_decision.py`、`tests/test_comparison_evidence.py` |
| 调整 Docker 隔离、SSH 多机或分卡策略 | [`sandbox/command_sandbox.py`](../cap_eval/sandbox/command_sandbox.py)、[`sandbox/resource_pool.py`](../cap_eval/sandbox/resource_pool.py)、[`sandbox/distributed.py`](../cap_eval/sandbox/distributed.py) | `tests/test_command_sandbox.py`、`tests/test_resource_pool.py`、`tests/test_distributed.py` |
| 接入新的外部评测后端（类似 BenchFlow） | [`adapters/adapter_contract.py`](../cap_eval/adapters/adapter_contract.py) 与 [`adapters/benchflow_backend.py`](../cap_eval/adapters/benchflow_backend.py) | `tests/test_adapter_contract.py`、`tests/test_benchflow.py` |
| 优化 Web UI 界面或交互 | [`cap_eval/ui/server.py`](../cap_eval/ui/server.py) 与 `cap_eval/ui/static/` | `tests/test_ui_server.py` |

### 协作与代码约定

- **所有归档文件读写统一走 `storage.py`**：使用 `write_json` / `write_text` 保证原子落盘，并发访问同一运行目录时必须持有 `run_lock`，避免中断导致半截 JSON 文件损坏归档。
- **任何影响评测结果的配置变动都要进入清单指纹**：如果你新增了会影响候选运行或验收口径的字段，请确认它被纳入 `manifest.json` 和 `reporting/conditions.py` 的可比性检查。
- **保持“账本诚实”与“错误分流”**：不要吞掉异常后把缺失用量写成 `0`；也不要把验收脚本自身的异常记成候选 `fail`。
- **提交前跑完单测并同步文档**：核心参数或行为有变化时，请同步更新 [`docs/parameters.md`](parameters.md) 与对应的专题文档。
