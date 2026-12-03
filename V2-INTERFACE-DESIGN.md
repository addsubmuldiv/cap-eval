# CapEval V2 接口改造方案

本文是 `codex/cap-eval-v2` 的实施方案与验收标准。通用化清理、极简界面、独立验收和动态分卡已通过各自的代码验证。验收记录见本文末尾，实际用法见 [README](README.md)。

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

本机评测一个 Python Workflow 时，只需填写它的名字和入口、题库目录，以及验收脚本：

```yaml
workflows:
  - name: model-onboarding
    path: ./workflows/onboard.py
tasks: ./tasks
verifier: ./verify.py
```

下面是在多台机器上评测两个 Skill、一个 Workflow 和裸基线的配置：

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
image: eval-training:v1
mounts:
  - source: /srv/models
    target: /models

defaults:
  cards: 2
  timeout_seconds: 3600
  verifier_timeout_seconds: 3000
resource_wait_seconds: 300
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
| `resource_wait_seconds` | 一次待执行试验等待合适卡组的上限，默认 300 秒。候选超时和验收超时各自在对应阶段计时。 |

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

Skill 和 Workflow 的展示版本优先取 Git 提交号，工作区有修改时同时显示内容短摘要。无 Git 时使用内容短摘要。实际执行使用的内容仍按完整 SHA-256 核对。

CapEval 用执行环境中的 Python 启动 Workflow 入口。Workflow 从 `CAP_EVAL_PROMPT_FILE` 读取提示，在 `CAP_EVAL_WORKSPACE` 交付结果，可用 `CAP_EVAL_USAGE_FILE` 写用量。CapEval 为原生 Skill 和裸基线生成启动命令与原生日志格式。Claude Code 的 API 模式使用 Anthropic 中继，Codex 的 API 模式使用 OpenAI 中继。Workflow 可沿用全局模型通道，完整配置也可声明离线执行或其他计量方式。可信本机候选可显式启用订阅模式，报告注明用量来自原生日志。

通用安装与执行只依赖 CapEval 的接口和配置。以 FSDP 评测为例，用户提供一份 `eval.yaml` 指向八道题的目录、要比较的 Skill 或 Python Workflow、最终验收入口和运行环境。训练库由执行镜像提供，HCCL 门禁和训练回执由题库的验收入口负责，私有样本通过验收专用输入提供。CapEval 按配置运行候选和验收，记录通用的判决和证据。

## 独立验收

候选交付后，CapEval 用独立会话验收。Workflow 内部的审查、门禁和修复属于候选执行，反馈只在 Workflow 内部流转。CapEval 的最终评分面向所有候选，结果进入评测记录。

- **确定性要求** 由可信工具执行。例如单测、静态检查或短训。`tools` 将检查名映射到 Python 脚本，验收控制器先在独立的离线容器中执行必过检查。失败直接进入判决。通过后，Agent 读取工具回执并继续审查，可在理由里引用 `tool:tests` 等证据。
- **需要判断的要求** 由独立验收 Agent 按题目标准阅读交付代码和 diff。可装审查 Skill，要求结论引用文件位置、代码或检查结果。证据不足时记为 `pending` 等待复核，测试环境或模型通道故障记为 `infra_error`。
- **验收输入和用量** 使用只读交付物、仅验收阶段可见的标准和私有样本。顶层 `verifier.rubric` 是共用标准，每题可在 `prompt.md` 旁放一个私有的 `acceptance.md` 补充标准。通过 `verifier_inputs` 提供私有样本，候选只能读到自己的任务输入。固定验收标准、Skill、检查工具及模型配置。验收 Agent 通过独立的宿主中继访问模型，单独记录耗时、用量和证据。同题的 Workflow、Skill 和裸基线使用同一验收协议，最终结论不会回传给候选继续修复。

只需确定性验收的题库可以用 `verifier: ./verify.py`。八道题可共用这个脚本，由 `CAP_EVAL_TASK_ID` 区分题目。脚本读取 `CAP_EVAL_WORKSPACE`，向 `CAP_EVAL_VERDICT_FILE` 写入判决，例如 `{"verdict":"pass"}`。历史题库继续保留自己的验收入口。候选与验收各自记录执行和用量。 [试验记录](cap_eval/execution/runner.py) · [报告](cap_eval/reporting/report.py)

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
train-02      Ascend  8/8 张卡空闲   镜像 sha256:85ad…
提示          两道 8 卡题各需一台机器同时提供 8 张卡
```

预检诊断示例包括“`train-02` 缺少 `eval-training:v1`，请在该主机构建或拉取”“验收脚本位于候选工作区，请移到该工作区之外”和“OpenAI 中继缺少 `OPENAI_API_KEY`，请在发起端配置”。模型凭证检查只确认是否已配置，实际模型鉴权和设备计算在运行阶段核验。

运行中的终端持续显示试验进度、各阶段、机器与卡号。重试和完成数分开统计，续跑标出复用数。TTY 更新进度，重定向时保留现有 stdout 的报告路径。

```text
已完成 12/32   通过 10   失败 2   最终故障 0   已重试 1
train-02  Ascend 0–7  minicpmv-full / model-onboarding   运行候选  08m42s
local     Ascend 2,3  lfm3-lora / raw-codex              独立验收  01m12s
等待      lfm-moe-full / training-debug                 等待同机 8 张卡
```

## 运行环境与调度

**本机与 SSH。** 默认在发起 CapEval 的机器运行。省略镜像时，可用本机进程模式做快速验证，报告注明隔离条件。极简配置里的私有验收资产、容器只读挂载和动态分卡使用 Docker 路径。远端地址支持 `ssh://主机` 或 `ssh://用户@主机:端口`。优先复用本机 SSH 配置、密钥和 `ssh-agent`。密码机由 SSH 在交互终端提示输入，随后复用已认证连接做探测、传输和执行。密码不进入 YAML、命令行或归档，主机密钥继续校验。非交互调用遇到需要密码的机器时返回明确诊断。

`machines: [local, "ssh://train-02"]` 表示给调度器两台可执行机器。`local` 是发起命令的机器，`train-02` 可以是 SSH 配置中的别名，用户名、端口和跳板可在那里维护。只想使用某台机器时，清单只填该地址。Windows 等客户端需要交互密码且原生 SSH 无法复用连接时，可安装可选依赖 `python -m pip install -e '.[ssh]'`。Windows 的密码登录也要覆盖通过 SSH 跳板的场景。

**镜像和资产。** 准备阶段在实际执行机器上解析 `docker image inspect` 得到的不可变镜像 ID，并写入清单。同一评测只接纳有这个镜像 ID 的机器，续跑继续使用已冻结的 ID。缺镜像时指出在哪台机器准备，由用户拉取或构建。`/srv/models` 挂成容器内 `/models` 后，候选和验收脚本都可直接访问 `/models`。把实际使用的文件路径写进题目或 Workflow 参数，CapEval 负责检查挂载并提供访问，不扫描目录来猜测使用哪份权重。需要核对资产一致性时，调用方提供固定的版本或校验清单。常见模型凭证和代理由宿主的模型通道自动读取，计量继续由中继完成，密钥值不进入清单、命令行或输出。

**探测与租约。** 在执行机器上探测 Ascend 和 NVIDIA 设备，记录稳定标识、型号、设备状态和占用情况。被占用或状态无法确认的卡不进入空闲池。每轮必须在同一台机器上原子地拿齐卡，整批评测可以同时利用多台机器。优先安排大卡数任务，为长时间等待的同机需求保留容量。同等卡数沿用平衡顺序。拿到租约后再次确认占用状态，并在目标镜像里核对设备可见性。容器实际只暴露所分配的设备，再注入 `ASCEND_RT_VISIBLE_DEVICES` 或 `CUDA_VISIBLE_DEVICES`。候选和验收共用本轮分配，清理确认后立即归还。

**故障与可比性。** 只有可信设备探针确认硬件或环境故障落在具体设备上时，才隔离卡。SSH 中断、缺镜像、验收错误按各自原因处理。已开始的尝试按 V2 预算记录，重试重新排队。等待空闲卡有上限，等待不扣重试次数。中断后若无法确认容器退出，继续保留占用记录并核对。清单固定资源需求与调度策略。尝试记录固定实际机器、设备、镜像和运行时。同题各候选优先使用同一台机器和同一组卡。发生换机换卡、验收协议变化或证据不足时，`compare` 仍按实际条件判断是否可以正式比较。

断线恢复需要核对当初持有租约的宿主和 Docker 实例。即使原机器因为缺镜像或挂载临时不可用而退出本次调度，恢复流程也应在验证身份后回收本轮的容器和卡。身份或容器退出状态无法确认时，继续保留租约记录。宿主按租约标识记录取消状态，客户端超时后迟到的申请或容器创建也不能重新占卡。

并发试验的远端模型中继按目的端口转发，关闭一条转发时其余试验继续运行。Ascend 使用容器内探针确认物理卡与逻辑编号的映射，将逻辑编号按升序写入可见设备变量，再用最终环境核对实际分到的设备。测试覆盖非连续卡号和重试换卡。

## 模块与兼容性

| 模块 | 职责 |
| --- | --- |
| 配置编译器 | 识别极简配置，展开 Skill、Workflow、目录与默认值，再调用现有计划校验。错误带字段或文件位置。 |
| CLI 与预检 | 接收 YAML 或快捷参数，收集预检诊断，渲染终端进度。进度来自 runner 的结构化事件。 |
| 计划和执行内核 | 按现有 `Plan`、`manifest.json`、SHA-256 和尝试记账规则冻结并执行。使用结构化回执判断用量来源和验收可信度。 |
| 验收执行 | 复用独立验收阶段，增加 Agent、离线工具及验收专用中继。 |
| 资源池 | 复用 Docker 与 SSH Docker 执行层，提供设备探测、租约、故障隔离和设备映射。远端并发使用各自的中继端口。 |

完整 `eval.yaml` 继续通过现有入口解析，保留静态 `resources`、`--jobs`、`--only`、`--prepare-only`、`--retry-infra`、外部 adapter 和 BenchFlow 行为。新增字段只进入启用相应功能的清单，历史归档继续可以用 `report` 和 `compare` 离线读取。框架验收使用极简配置、普通 Python 候选和独立验收脚本。用具体题库做一次评测时，由使用者填写该题库的配置。 [清单解析](cap_eval/planning/config.py) · [试验调度](cap_eval/execution/runner.py) · [远端执行](cap_eval/sandbox/remote_docker.py) · [对比条件](cap_eval/reporting/conditions.py)

## 分阶段实施和验收

| 阶段 | 交付 | 验收 |
| --- | --- | --- |
| **1 · 极简配置与本机执行** | Skill 自动命名，Workflow 的 `name` / `path`，题库扫描，`auto`、`check`、单题预算、镜像冻结和运行进度。 | 不写 YAML 跑通 Skill 与裸基线。仅安装 CapEval 即可跑通 Python Workflow 与独立脚本验收。覆盖命名冲突、诊断聚合、缺工作区、镜像标签变动后的续跑以及旧配置和归档兼容。 |
| **2 · 独立验收 Agent** | 只读审查、私有标准和 Skill、离线检查工具、独立中继及用量。 | 覆盖代码审查判定、必过检查失败、证据不足待复核、私有材料隔离和验收计量，以及更换验收模型、标准或工具后的对比限制。 |
| **3 · 多机与动态分卡** | SSH 交互认证和连接复用、独立远端中继端口、设备探测、整组租约、故障隔离及重排。 | 覆盖并发抢卡、忙卡过滤、大任务等待、密码会话和转发隔离、断线回收、坏卡重试和镜像不一致。用同一份极简配置启动 Python Workflow、原生 Agent 和 Skill，独立验收三组交付。单独检查真实 Ascend、NVIDIA、跨机调度、归档及报告。 |

每阶段补齐关键单元测试、回归测试和用户文档，运行全量 `python -m pytest -q`。实现后交给独立子代理审查，逐项修复并补测，再请子代理复审。没有未解决的问题后提交一次 Git commit，再进入下一阶段。对需要真实设备或凭证的验收，记录运行环境、实际结果和归档位置，单元测试通过不能充当实机验收结果。分阶段发布时，预检明确提示尚未支持的配置。

| 里程碑 | Git 与状态 |
| --- | --- |
| 通用化清理 | `83682a1` 已提交。 |
| 阶段 1 | `a92fcbb` 已提交。 |
| 阶段 2 | `87d2061` 已提交。 |
| 阶段 3 | 动态分卡通过独立代码复审。同一份 Windows 本机极简 YAML 启动 Python Workflow、裸 Codex 和 Codex Skill，三组均通过独立验收，Skill 组另有专属产物。`auto` 免 YAML 的 Workflow 路径也通过。NVIDIA 和 Ascend 执行机各完成候选与独立验收烟测。另一台 Ascend 执行机在测试镜像中返回初始化错误。 |
