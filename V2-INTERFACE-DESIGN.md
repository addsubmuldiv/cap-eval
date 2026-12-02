# CapEval V2 接口改造方案

状态为待评审。方案基于 `codex/cap-eval-v2` 的 `83682a1`。本文的极简配置和新命令描述的是目标行为，现有用法见 [README](README.md)。

用户提供候选、题库和验收入口即可开跑。默认使用本机。需要容器、多机或大文件挂载时，再声明运行环境。CapEval 把这些输入展开为 V2 的标准计划和清单，并继续使用现有的输入冻结、隔离、计量、报告和对比机制。

## 使用前后对比

以 2 个 Skill、1 个 Python Workflow、8 道模型适配题为例。六道题需要 2 张卡，两道题需要 8 张卡。加一个裸基线、每组跑 1 轮，一共 32 个试验。

| 操作 | 现有 V2 | 改造后 |
| --- | --- | --- |
| 添加候选 | 分别填写候选 ID、入口、版本和计量方式，裸基线另配 | Skill 填目录，Workflow 填 `name` 和 `path`，加 `baseline: true` |
| 添加题目 | 在清单或 suite 中逐题登记输入路径 | 新建题目目录并放入 `prompt.md`，只给两道 8 卡题写覆盖配置 |
| 准备环境 | 查询 Docker 镜像 ID，逐题声明设备和静态互斥资源 | 填镜像名与机器列表，CapEval 冻结镜像，按卡数申请资源 |
| 开跑和排错 | 可用 `--prepare-only` 生成清单，部分环境错误到执行时才出现 | `check` 一次汇总缺失项，运行时显示当前阶段、机器和卡号 |
| 复盘 | 用 `report` 和 `compare` 查结果 | 继续用原命令，并可追溯每次分配、故障和重试 |

## 极简配置

以下配置展示方案完成后的多机用法。只在本机做普通文件任务时，保留候选、`tasks` 和 `verifier` 即可。

```yaml
skills:
  - ./skills/model-integration
  - ./skills/training-debug

workflows:
  - name: model-onboarding
    path: ./workflows/onboard.py

baseline: true
harness: codex

tasks: ./tasks
verifier:
  agent: codex
  rubric: ./acceptance.md
  skills: [./review-skills/code-review]
  tools:
    tests: ./verify.py

machines: [local, "ssh://train-02"]
image: ascend-fsdp:v2
mounts:
  - source: /srv/models
    target: /models

defaults:
  cards: 2
  timeout_seconds: 3600
  verifier_timeout_seconds: 3000
```

| 字段 | 约定 |
| --- | --- |
| `skills` | 填 Skill 目录列表。CapEval 读取根目录 `SKILL.md` 的 frontmatter，用 `name` 作为候选 ID、默认报表名称和触发名。 |
| `workflows` | 填列表，每项必须有 `name` 和 `path`。`name` 是人工指定的候选 ID，用于报表、`--only` 和跨运行对比。`path` 是 Python 入口。用完整配置指定自定义解释器、Runner 或额外参数。 |
| `baseline`、`harness` | `baseline` 默认为 `false`。启用后，裸基线跟 Skill 组使用相同宿主、模型、计量和隔离设置，省去 Skill 安装和触发提示。`harness` 默认为 `auto`，在实际执行环境中探测 Codex 或 Claude Code，预检显示选择。两者都可用时默认选 Codex。 |
| `tasks` | 扫描直接子目录，目录名为题目 ID。每个含 `prompt.md` 的子目录加入题库。`workspace/` 可省略，CapEval 为每次试验创建独立空工作区。 |
| `verifier` | 可以是 Python 验收脚本路径，也可以是独立验收 Agent 配置。一个验收协议可以覆盖多道题，使用 `CAP_EVAL_TASK_ID` 选择题目逻辑。 |
| `defaults`、`task.yaml` | 默认 `cards: 0`、候选 600 秒、验收 60 秒。单题可以在 `task.yaml` 覆盖这三项。`cards` 是一轮同时需要的卡数，两个超时分别约束候选和交付后的验收。 |
| `machines`、`image`、`mounts` | 机器默认只有 `local`。远程地址用 `ssh://主机`。容器镜像可填常规名称。挂载的 `source` 属于执行机器，`target` 是容器内的只读路径。 |

YAML 路径相对于配置文件，`auto` 的路径相对于调用目录。候选 ID 在整个清单内唯一。测试同名 Skill 的两个版本时，可以为每个版本显式命名。原始 Skill 名仍用于安装和触发，并保留在试验明细里。

```yaml
skills:
  code-review-v1: ./skills/review-v1
  code-review-v2: ./skills/review-v2
```

题库示例里只有两道 8 卡题需要 `task.yaml`，内容均为 `cards: 8`。

```text
tasks/
  minicpm5-full/prompt.md
  minicpm5-lora/prompt.md
  lfm3-full/prompt.md
  lfm3-lora/prompt.md
  minicpmv-full/prompt.md
  minicpmv-full/task.yaml
  minicpmv-lora/prompt.md
  lfm-moe-full/prompt.md
  lfm-moe-full/task.yaml
  lfm-moe-lora/prompt.md
```

编译器填入当前 `schema_version`、`repeats: 1`、`infra_retries: 1`、`schedule: balanced` 和内置 `official` 价格快照。模型默认沿用所选 CLI 的默认值，报告以实际观察到的模型为准。`pinned_files` 默认可省略。编译器自动冻结已知的输入与入口，动态加载的依赖可以通过完整配置声明。

Skill 和 Workflow 的展示版本优先取 Git 提交号，工作区有修改时同时显示内容短摘要。无 Git 时使用内容短摘要。实际执行使用的内容仍按完整 SHA-256 核对。通用 Workflow 只需遵守 CapEval 的提示、工作区和用量接口。MindSpeed、FSDP、A2 的代码、运行库和验收逻辑由各自题库、候选或镜像提供。

候选从 `CAP_EVAL_PROMPT_FILE` 读取提示，在 `CAP_EVAL_WORKSPACE` 交付结果，可用 `CAP_EVAL_USAGE_FILE` 写用量。CapEval 为原生 Skill 和裸基线生成启动命令与原生日志格式。Claude Code 的 API 模式使用 Anthropic 中继，Codex 的 API 模式使用 OpenAI 中继。Workflow 可沿用全局模型通道，完整配置也可声明离线执行或其他计量方式。订阅模式继续使用对应原生日志，并在报告标明计量来源。

## 独立验收

候选交付后，CapEval 用独立会话验收。Workflow 内部的审查、门禁和修复属于候选执行，反馈只在 Workflow 内部流转。CapEval 的最终评分面向所有候选，结果进入评测记录。

- **确定性要求** 由可信工具执行。例如单测、静态检查或短训。`tools` 声明允许的检查入口，必过检查由验收控制器确保执行。失败直接进入判决，Agent 可以补充解释。检查工具在单独的离线环境运行，必要时使用临时工作区。
- **需要判断的要求** 由独立验收 Agent 按题目标准阅读交付代码和 diff。可装审查 Skill，要求结论引用文件位置、代码或检查结果。证据不足时记为 `pending` 等待复核，测试环境或模型通道故障记为 `infra_error`。
- **验收输入和用量** 使用只读交付物、仅验收阶段可见的标准和私有样本。固定验收标准、Skill、检查工具及模型配置。验收 Agent 通过独立的宿主中继访问模型，单独记录耗时、用量和证据。同题的 Workflow、Skill 和裸基线使用同一验收协议。

只需确定性验收的任务可以用 `verifier: ./verify.py`。历史题库继续保留自己的验收入口。现有 V2 已分别记录[候选与验收阶段](cap_eval/runner.py)和[验收用量](cap_eval/report.py)。

## CLI 与预检

```text
cap-eval auto --skill ./skills/a --skill ./skills/b --with-baseline --tasks ./tasks --verifier ./verify.py
cap-eval auto --workflow model-onboarding=./workflows/onboard.py --tasks ./tasks --verifier ./verify.py
cap-eval check eval.yaml
cap-eval check eval.yaml --json
cap-eval run eval.yaml -o runs/model-adapt
cap-eval run eval.yaml --only model-onboarding -o runs/model-adapt
cap-eval run eval.yaml --retry-infra -o runs/model-adapt
cap-eval report runs/model-adapt
```

`auto` 和 `run` 复用编译和执行入口。`check` 汇总候选名称、类型、版本、启动方式和计量方式，逐题显示卡数与两个超时，同时列出可访问机器、镜像和空闲卡。它验证路径、验收文件位置和凭证配置，一次输出可独立发现的问题。它不发起模型请求或自动拉取镜像。缺必要凭证、验收入口不可用或机器容量不足时给出非零状态。卡暂时被占用时显示等待原因。JSON 输出保留同样的诊断字段。

```text
候选          4 个   2 个 Skill / 1 个 Workflow / 1 个裸基线
题目          8 道   6 道需 2 卡 / 2 道需 8 卡
验收          Codex Agent + 代码审查 Skill + 测试脚本
local         Ascend  4/8 张卡空闲   镜像 sha256:85ad…
train-02      SSH 需要交互认证       运行时会提示输入密码
提示          两道 8 卡题各需一台机器同时提供 8 张卡
```

预检诊断示例包括“`train-02` 缺少 `ascend-fsdp:v2`，请在该主机构建或拉取”“验收脚本位于候选工作区，请移到题目输入之外”和“OpenAI 中继缺少 `OPENAI_API_KEY`，请在发起端配置”。凭证检查只确认是否已配置，实际鉴权和设备计算在运行阶段核验。

运行中的终端持续显示试验进度、各阶段、机器与卡号。重试和完成数分开统计，续跑标出复用数。TTY 更新进度，重定向时保留现有 stdout 的报告路径。

```text
已完成 12/32   通过 10   失败 2   最终故障 0   已重试 1
train-02  Ascend 0–7  minicpmv-full / model-onboarding   运行候选  08m42s
local     Ascend 2,3  lfm3-lora / raw-codex              独立验收  01m12s
等待      lfm-moe-full / training-debug                 等待同机 8 张卡
```

## 运行环境与调度

**本机与 SSH。** 默认在发起 CapEval 的机器运行。省略镜像时，可用本机进程模式做快速验证，报告注明隔离条件。极简配置里的私有验收资产、容器只读挂载和动态分卡使用 Docker 路径。远端地址支持 `ssh://主机` 或 `ssh://用户@主机:端口`。优先复用本机 SSH 配置、密钥和 `ssh-agent`。密码机由 SSH 在交互终端提示输入，随后复用已认证连接做探测、传输和执行。密码不进入 YAML、命令行或归档，主机密钥继续校验。非交互调用遇到需要密码的机器时返回明确诊断。

**镜像和资产。** 准备阶段在实际执行机器上解析 `docker image inspect` 得到的不可变镜像 ID，并写入清单。同一评测只接纳有这个镜像 ID 的机器，续跑继续使用已冻结的 ID。缺镜像时指出在哪台机器准备，默认由用户拉取或构建。`/srv/models` 挂成容器内 `/models` 后，候选与验收可以读取该路径，实际使用哪份权重由题目或 Workflow 指定。资产有签名清单或版本指纹时可核验，只有路径和可读性检查时，报告保留资产内容未核实的状态。常见模型凭证和代理由宿主的模型通道自动读取，计量继续由中继完成，密钥值不进入清单、命令行或输出。

**探测与租约。** 在执行机器上探测 Ascend 和 NVIDIA 设备，记录稳定标识、型号、设备状态和占用情况。被占用或状态无法确认的卡不进入空闲池。每轮必须在同一台机器上原子地拿齐卡，整批评测可以同时利用多台机器。优先安排大卡数任务，为长时间等待的同机需求保留容量。同等卡数沿用平衡顺序。拿到租约后再次确认占用状态，并在目标镜像里核对设备可见性。容器实际只暴露所分配的设备，再注入 `ASCEND_RT_VISIBLE_DEVICES` 或 `CUDA_VISIBLE_DEVICES`。候选和验收共用本轮分配，清理确认后立即归还。

**故障与可比性。** 只有可信设备探针确认硬件或环境故障落在具体设备上时，才隔离卡。SSH 中断、缺镜像、验收错误按各自原因处理。已开始的尝试按 V2 预算记录，重试重新排队。等待空闲卡有上限，等待不扣重试次数。中断后若无法确认容器退出，继续保留占用记录并核对。清单固定资源需求与调度策略。尝试记录固定实际机器、设备、镜像和运行时。同题各候选优先使用同一台机器和同一组卡。发生换机换卡、验收协议变化或证据不足时，`compare` 仍按实际条件判断是否可以正式比较。

## 模块与兼容性

| 模块 | 职责 |
| --- | --- |
| 配置编译器 | 识别极简配置，展开 Skill、Workflow、目录与默认值，再调用现有计划校验。错误带字段或文件位置。 |
| CLI 与预检 | 接收 YAML 或快捷参数，收集预检诊断，渲染终端进度。进度来自 runner 的结构化事件。 |
| 计划和执行内核 | 按现有 `Plan`、`manifest.json`、SHA-256 和尝试记账规则冻结并执行。使用结构化回执判断用量来源和验收可信度。 |
| 验收执行 | 复用独立验收阶段，增加 Agent、离线工具及验收专用中继。 |
| 资源池 | 复用 Docker 与 SSH Docker 执行层，提供设备探测、租约、故障隔离和设备映射。远端并发使用各自的中继端口。 |

完整 `eval.yaml` 继续通过现有入口解析，保留静态 `resources`、`--jobs`、`--only`、`--prepare-only`、`--retry-infra`、外部 adapter 和 BenchFlow 行为。新增字段只进入启用相应功能的清单，历史归档继续可以用 `report` 和 `compare` 离线读取。通用回归使用独立安装的 CapEval、普通 Python 候选和验收脚本覆盖，FSDP 与 A2 使用各自题库验证。相关入口见[清单解析](cap_eval/config.py)、[试验调度](cap_eval/runner.py)、[远端执行](cap_eval/remote_docker.py)和[对比条件](cap_eval/conditions.py)。

## 分阶段实施和验收

| 阶段 | 交付 | 验收 |
| --- | --- | --- |
| **1 · 极简配置与本机执行** | Skill 自动命名，Workflow 的 `name` / `path`，题库扫描，`auto`、`check`、单题预算、镜像冻结和运行进度。 | 不写 YAML 跑通 Skill 与裸基线。仅安装 CapEval 即可跑通 Python Workflow 与独立脚本验收。覆盖命名冲突、诊断聚合、缺工作区、镜像标签变动后的续跑以及旧配置和归档兼容。 |
| **2 · 独立验收 Agent** | 只读审查、私有标准和 Skill、离线检查工具、独立中继及用量。 | 覆盖代码审查判定、必过检查失败、证据不足待复核，以及更换验收模型、标准或工具后的对比限制。 |
| **3 · 多机与动态分卡** | SSH 交互认证和连接复用、独立远端中继端口、设备探测、整组租约、故障隔离及重排。 | 覆盖并发抢卡、忙卡过滤、大任务等待、端口冲突、断线回收、坏卡重试和镜像不一致。分别验证真实 Ascend、NVIDIA 与双机环境，再用 8 道 FSDP 题做端到端验收，保留原有 HCCL 门禁、私有样本和训练回执。 |

分阶段发布时，尚未支持的验收模式或资源配置由预检明确提示。每阶段补齐回归测试和用户文档，运行全量 `python -m pytest -q`。真实设备验证记录实际环境与结果。方案获确认后进入实现。
