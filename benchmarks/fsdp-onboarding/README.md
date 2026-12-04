# FSDPTraining 开箱评测

## 作为 CapEval 真实案例如何阅读和复用

这是已经在昇腾 A2 上执行过的真实评测项目，不是演示用的 hello 示例。普通新项目优先从 [四种通用模板](../../cap_eval/templates/README.md) 开始；需要硬件、定制运行器和独立验收时，可以参考本项目的高级结构。

本案例比较 **原生 Codex、FSDPTraining 接入 Skill、MindSpeed-Agent Workflow** 三种能力。MiniCPM5、LFM3、MiniCPM-V 和 LFM MoE 各有全参与 LoRA 任务，总计 8 道题、3 个候选，完整一轮计划 24 次候选执行。

| 评测项目组件 | 本案例如何实现 | 复用时如何修改 |
| --- | --- | --- |
| 题目 | [prompt.md](prompt.md)、[eval.yaml](eval.yaml) 的 tasks | 改任务要求与任务 ID |
| 初始输入 | [fixture](fixture/README.md)、外部冻结案例及官方权重 | 准备一致的源码、数据、权重 |
| 候选 | [run_trial.py](run_trial.py) 的 raw、skill、workflow | 替换能力入口和固定版本 |
| 验收 | [verify.py](verify.py)、独立复跑入口 | 改可客观验证的通过条件及证据 |
| 任务配方 | [recipes/matrix.yaml](recipes/matrix.yaml) | 调整模型、训练方式与固定配方 |
| 环境与冻结 | [isolation.py](isolation.py)、[prepare_cases.py](prepare_cases.py)、[freeze.py](freeze.py) | 适配本地设备并生成冻结清单 |
| 报告 | [report.py](report.py)、[trace_report.py](trace_report.py) | 通用报告之外的训练领域指标 |

对照通用模板，本案例的 `prompt.md` 相当于题目目录中的题干，`verify.py` 相当于脚本验收器，`eval.yaml` 声明候选和任务组合。领域特有的 NPU 隔离、权重准备和独立复跑仍由定制执行器负责。因此保留原有高级 YAML，而非将其强行改成通用 Agent 验收。

建议新用户先阅读 [eval.yaml](eval.yaml) 中的注释及 [prompt.md](prompt.md)，在任意普通开发环境执行以下静态检查：

```bash
cap-eval check benchmarks/fsdp-onboarding --offline
```

预期显示 8 tasks × 3 candidates × 1 repeat = 24 trials。**这不代表 NPU 环境已经就绪。** 真实运行必须按下文准备硬件及资产，并通过 freeze.py 生成 eval.local.yaml。需要新增模型或模式时，同时更新任务 ID、配方、准备及验收逻辑，不能只改题目名称。

### 已完成实跑的结果示例

以下是 2026-12-03 V2 框架实跑中 MiniCPM5-2B-Base 全参任务的独立验收摘录。三份已交付补丁在修复验收环境后用相同配方复跑，均完成双卡各 20 步。

| 候选 | 每 rank 完训步数 | 固定样本 loss（训练前 → 后） | 独立验收 |
| --- | ---: | --- | --- |
| Skill | 20 / 20 | 2.6165 → 2.4779 | 通过 |
| 原生 Agent | 20 / 20 | 2.6165 → 2.4779 | 通过 |
| Workflow 1.23 | 20 / 20 | 2.6165 → 2.4779 | 通过 |

来源：本地历史运行 `runs/fsdp-onboarding-a2/v2-framework-20261203/framework-report.md`。这是单题验收复跑的历史摘录，并非全 8 题结果，也不代表本次模板修改重新运行了 NPU 或可据此比较三个方案的总体优劣。原始运行目录和权重不随模板分发。

## 真实运行流程

本任务集在 A2 本机运行 CapEval。每个模型都拆成全参和 LoRA 两题。三组使用同一份只读开发任务、公开训练数据和官方权重，可在各自的容器里运行原生 NPU 训练并查看日志。原生 Agent 直接运行 Codex，Skill 组使用原始接入 Skill。

CapEval 在交付后才评分。最终复跑在干净的固定版本上应用补丁，用预留样本核对训练前后的 loss。最终任务文件、预留样本和评分回执留在 CapEval 侧。

官方权重随附聊天模板时，验收器额外核对训练和预留样本中第一个受监督回答 token 之前的实际输入。它先用官方 tokenizer 渲染完整 SFT 对话，再核对实际批次的文本 token。图像占位区允许随预处理展开，区间两侧的文本必须对齐。回答标签另行检查。模板前缀不符记为 `official_chat_template` 失败，官方模板无法加载或渲染记为评测环境故障。

## 固定训练配方

发布任务时，为每个模型和训练方式准备一份完整的 FSDPTraining 配置。配置随任务冻结，包含图像和序列预算、预处理、精度、优化器、分片以及适配代码要实现的注册名。`recipes/matrix.yaml` 从文本或图文配方生成八道全参与 LoRA 任务。每道题也可使用单独的 `<模型>-<训练方式>.yaml`。

CapEval 在三个候选的工作副本中预置同一份 `onboarding.yaml`，并提供同一个只读 `native_launch.py` 和可执行命令。三组把配置引用的接口接到原生训练链路上。文件可调整注释和排版，配置字段、类型和值需要与任务一致。评分时用任务保存的配方生成生效配置，只绑定固定的权重、数据和本次运行目录。最终复跑复用公共脚本的分布式拉起函数，同时在原生 Trainer 上采集验收证据。

报告保留各自训练的 loss。只有配方摘要、实际各卡批次及拓扑匹配的通过结果才并列比较 loss 和单步耗时。首步时间单列，后续步取中位数。历史的共享自检结果和候选自选配置结果各自归档。

Workflow 先由开发 Agent 写补丁，再由独立 reviewer 只读审查。审查通过后，插件自带的门禁使用公开数据做开发短训。Runner 将内部失败回执交回原开发会话。CapEval 根据 Runner 记录确认成功交付确实启动过开发 Agent。

在 A2 上准备独立运行目录。`$FSDP_EVAL_ROOT/sources/FSDPTraining.git` 是含有 `4215798d` 和 `09a55c60` 的本地 Git 仓。将 FSDPTurbo `118e5829` 展开到只读路径。`FSDP_MINDSPEED_SOURCE` 指向本轮已冻结的 MindSpeed-Agent 源码。CapEval 和 Runner 使用带 PyYAML 的独立解释器，训练使用带 PyTorch NPU 和 FSDPTraining 依赖的解释器。使用 A2 的 Codex 登录，从每轮隔离的用户目录加载候选能力。

将 `FSDP_EVAL_PYTHON` 和 `FSDP_TRAIN_PYTHON` 分别设为这两个 Python 解释器的绝对路径。三个小模型默认使用两张卡，MoE 默认使用八张卡。权重直接下载到 A2，三个小模型使用 ModelScope，MoE 使用 Hugging Face 上的官方版本。

使用本机支持昇腾设备的 Docker 镜像。将 `FSDP_CANDIDATE_DOCKER_IMAGE` 设为已安装的镜像 ID，冻结清单会记录该 ID。候选在容器内使用分配设备的逻辑编号，CapEval 在宿主侧保留实际卡号。reviewer 的训练工作区只读，且没有设备访问。

```bash
source /usr/local/Ascend/ascend-toolkit/set_env.sh
export HCCL_CONNECT_TIMEOUT=120
python benchmarks/fsdp-onboarding/weights.py --root "$FSDP_EVAL_ROOT/assets/weights" \
  minicpm5 lfm3 minicpmv lfm-moe
python benchmarks/fsdp-onboarding/prepare_cases.py --root "$FSDP_EVAL_ROOT/assets" \
  --python "$FSDP_TRAIN_PYTHON" --turbo "$FSDP_EVAL_ROOT/turbo" \
  --recipe-dir benchmarks/fsdp-onboarding/recipes --mode full minicpmv
```

先用参考补丁校准卡数、步数和固定样本的最小相对下降，再冻结输入。冻结命令计算实际部署的工作流源码摘要。MoE 两题单独冻结，传入 `--moe-timeout`。

```bash
"$FSDP_EVAL_PYTHON" benchmarks/fsdp-onboarding/freeze.py --assets "$FSDP_EVAL_ROOT/assets" \
  --workflow-source "$FSDP_MINDSPEED_SOURCE" minicpmv-full
"$FSDP_EVAL_PYTHON" -m cap_eval run benchmarks/fsdp-onboarding/eval.local.yaml -o runs/fsdp-onboarding
```

每道题归档 `submission.patch`、原生训练日志和验证记录。工作流还归档 `state_transitions.jsonl`、每轮验证、Codex 原始事件和 Runner 用量。按题先核对通过结果，再比较共同通过的候选耗时。候选耗时包含自检和返修，独立复跑耗时和 token 用量另有记录。

将单次或多次评测汇总成逐题交付报告。用不同的版本标签区分 Workflow，沿用的 Skill 和原生 Agent 只传入一次。

```bash
python benchmarks/fsdp-onboarding/report.py \
  --source "1.16" runs/fsdp-onboarding/report.json \
  --output runs/fsdp-onboarding/delivery-report.md
```

Workflow 的开发用量按隔离 Codex 目录中的原生请求去重。审核用量从每次 reviewer 的原生输出采集。验证打回和直接通过记录 Workflow 的内部门禁，候选自行运行的训练可以在各自 trace 里查阅。成绩表用两列记录独立复跑的首末步训练 loss 和固定样本训练前后 loss。逐步数据可在验收回执中查阅。

分析交付耗时和 token 时，运行 `python benchmarks/fsdp-onboarding/trace_report.py <运行目录>`。输出包含开发和审查用量、命令输出大小、可定位到原 trace 的行号，以及开发门禁和最终验收的故障代码。候选自己运行的探针包含在开发耗时内。

`developer_startup` 记录各开发会话从首个 turn 开始到首笔模型用量事件的时间，以及 CLI 观察到的工作区路由超时重连次数。这段时间包含首个模型响应，成绩表仍按完整交付耗时统计。

`developer_training_commands` 用 Codex 会话的命令开始和结束事件统计单步探针和固定配方拉起，包含输出写进临时目录的命令。单步探针另外记录 `probe_verdicts` 和 `failed_probes_with_zero_exit`，用来区分探针判定和外层命令退出码。回执缺失或同一命令的回执互相冲突时记为 `unreported`。`observed_native_training_window_seconds` 按已归档的训练配置和日志估算覆盖时长。同一次探针可能出现在两项中。

保留原始 trace 时，运行 `python benchmarks/fsdp-onboarding/archive_traces.py <报告根目录> <独立归档目录>`。它按试次归档 CLI 事件、存在的 Codex rollout、工具调用输出、Runner 状态、复跑日志和评分回执，并保存文件清单和 SHA-256。Codex 实际输出的推理摘要随原始事件保留。归档使用独立的受限目录，并仅选取会话日志等需要的文件。

已经用于分析 trace 和改进工作流的模型用于回归。评估泛化能力时，先冻结工作流，再使用未参与这些改进的模型进行独立对照。

同题的 Skill 和原生 Agent 已有同口径记录时，可以用 `freeze.py --candidate mindspeed-workflow` 只冻结新 Workflow。复用基线前需要核对任务和评测源码摘要、设备及运行环境。
