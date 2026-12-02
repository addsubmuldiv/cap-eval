# FSDPTraining 开箱评测

本任务集在 A2 本机运行 CapEval。每个模型都拆成全参和 LoRA 两题。三组使用同一份只读开发任务、公开训练数据和官方权重，可在各自的容器里运行原生 NPU 训练并查看日志。原生 Agent 直接运行 Codex，Skill 组使用原始接入 Skill。

比较两个 Skill 版本时，分别在候选的 `artifact_ref` 填写 `Ascend/FSDPTraining@<完整提交 SHA>`。适配器从各自提交提取 Skill。也可以为 `kind: skill`、`harness: codex` 的候选指定本地 `artifact` 目录。每轮将实际安装的文件只读挂入 Codex 的技能目录，记录文件摘要，容器安装完成与 Skill 实际触发分别取证。

CapEval 在交付后才评分。最终复跑在干净的固定版本上应用补丁，用预留样本核对训练前后的 loss。训练容器以只读方式访问生效的训练配置和预留样本，只能将观测文件写入专用的 rank 目录。容器退出后，宿主根据实际退出码检查各 rank 的 JSON，把合规文件封存为只读副本，计算结果并写入最终回执。观测器与提交的训练代码共享解释器，因此回执使用 `evidence_trust=cooperative`。旧批次的自检记录沿用当时的采集口径。

官方权重随附聊天模板时，验收器额外核对训练和预留样本中第一个受监督回答 token 之前的实际输入。它先用官方 tokenizer 渲染完整 SFT 对话，再核对实际批次的文本 token。图像占位区允许随预处理展开，区间两侧的文本必须对齐。回答标签另行检查。模板前缀不符记为 `official_chat_template` 失败，官方模板无法加载或渲染记为评测环境故障。

## 固定训练配方

发布任务时，为每个模型和训练方式准备一份完整的 FSDPTraining 配置。配置随任务冻结，包含图像和序列预算、预处理、精度、优化器、分片以及适配代码要实现的注册名。`recipes/matrix.yaml` 从文本或图文配方生成八道全参与 LoRA 任务，每道题也可使用单独的 `<模型>-<训练方式>.yaml`。

CapEval 在三个候选的工作副本中预置同一份 `onboarding.yaml`，并提供同一个只读 `native_launch.py` 和可执行命令。三组把配置引用的接口接到原生训练链路上。文件可调整注释和排版，但配置字段、类型和值必须与冻结任务一致。评分时从任务保存的冻结配方生成生效配置，只绑定固定的权重、数据和本次运行目录；历史自选配方的任务仍可通过 `--allow-legacy-recipe` 复评与读取。

独立复跑会记录每个训练步与保留样本探针的批次指纹和原生单步耗时。其中训练步批次指纹精确覆盖文本 token（`input_ids`、`labels`、`attention_mask`）和紧凑整数元数据，对多模态浮点图像张量仅覆盖形状和数据类型，**不能据此判断图像像素内容相同**；保留样本探针批次则覆盖完整张量内容。逐题诊断报告中，只有独立验收通过、配方摘要、模型分片拓扑以及各 rank 批次指纹一致的复跑才并列展示单步耗时（首步单列，后续步取中位数）。

## 隔离、预检与工作流

Workflow 先由开发 Agent 写补丁，再由独立 reviewer 只读审查。审查通过后，插件自带的门禁使用公开数据做开发短训。Runner 将内部失败回执交回原开发会话。CapEval 根据 Runner 记录确认成功交付确实启动过开发 Agent。

每轮只复制这个 Workflow 所需的 Runner 模块、门禁、开发 Agent 和 Skill 文件，摘要覆盖实际部署的内容和本地修改。Codex 从这份本地包安装插件。开发 Codex 可以使用分配的 NPU，reviewer 只有可读工作区和自己的会话目录，内部门禁使用公开数据。候选的 Codex 通过本轮 Unix socket 访问允许的模型域名。所有开发、续接和审查会话都显式关闭 Web 搜索。宿主机需经代理访问时，可设置 `CAP_EVAL_HTTPS_PROXY=http://HOST:PORT`。

在 A2 上准备独立运行目录。`$FSDP_EVAL_ROOT/sources/FSDPTraining.git` 是含有 `4215798d` 和 `09a55c60` 的本地 Git 仓。将 FSDPTurbo `118e5829` 展开到只读路径。`FSDP_MINDSPEED_SOURCE` 指向本轮已冻结的 MindSpeed-Agent 源码。CapEval 和 Runner 使用带 PyYAML 的独立解释器，训练使用带 PyTorch NPU 和 FSDPTraining 依赖的解释器。使用 A2 的 Codex 登录，从每轮隔离的用户目录加载候选能力。

将 `FSDP_EVAL_PYTHON` 和 `FSDP_TRAIN_PYTHON` 分别设为这两个 Python 解释器的绝对路径。三个小模型默认使用两张卡，MoE 默认使用八张卡。权重直接下载到 A2，三个小模型使用 ModelScope，MoE 使用 Hugging Face 上的官方版本。

使用本机支持昇腾设备的 Docker 镜像。将 `FSDP_CANDIDATE_DOCKER_IMAGE` 设为已安装的完整 `sha256` 镜像 ID。冻结清单记录镜像和每道题的物理卡号，调度器据此协调并发任务。候选在容器内使用逻辑卡号，reviewer 没有设备访问权限。

启动 Agent 前，CapEval 在该镜像中用任务指定的 Python 导入原始 FSDPTraining 和最终观测器，并在分配的卡上执行一次 HCCL 集合通信。预检还核对权重清单中的每个文件，记录实际 Codex、训练解释器、主要 Python 包和 FSDPTurbo 的内容摘要。最终复跑会在应用补丁前再次核对。预检失败或同一轮依赖发生变化会记作环境故障。实际指纹存放在 `sandbox-runtime.json` 的 `host_dependencies` 中。

```bash
source /usr/local/Ascend/ascend-toolkit/set_env.sh
export HCCL_CONNECT_TIMEOUT=120
python benchmarks/fsdp-onboarding/weights.py --root "$FSDP_EVAL_ROOT/assets/weights" \
  minicpm5 lfm3 minicpmv lfm-moe
python benchmarks/fsdp-onboarding/prepare_cases.py --root "$FSDP_EVAL_ROOT/assets" \
  --python "$FSDP_TRAIN_PYTHON" --turbo "$FSDP_EVAL_ROOT/turbo" \
  --recipe-dir benchmarks/fsdp-onboarding/recipes \
  minicpm5 lfm3 minicpmv lfm-moe
```

先用参考补丁校准卡数、步数和固定样本的最小相对下降，再冻结输入。冻结命令计算实际部署的工作流源码摘要，并为每道题保存独立的任务文件快照。候选适配器和最终验收都读取本次运行的快照。MoE 两题单独冻结，传入 `--moe-timeout`。

```bash
"$FSDP_EVAL_PYTHON" benchmarks/fsdp-onboarding/freeze.py --assets "$FSDP_EVAL_ROOT/assets" \
  --workflow-source "$FSDP_MINDSPEED_SOURCE" \
  minicpm5-full minicpm5-lora lfm3-full lfm3-lora minicpmv-full minicpmv-lora
"$FSDP_EVAL_PYTHON" benchmarks/fsdp-onboarding/freeze.py --assets "$FSDP_EVAL_ROOT/assets" \
  --workflow-source "$FSDP_MINDSPEED_SOURCE" --moe-timeout 3600 \
  --output-name eval.local.moe.yaml lfm-moe-full lfm-moe-lora
"$FSDP_EVAL_PYTHON" -m cap_eval run benchmarks/fsdp-onboarding/eval.local.yaml -o runs/fsdp-onboarding
"$FSDP_EVAL_PYTHON" -m cap_eval run benchmarks/fsdp-onboarding/eval.local.moe.yaml -o runs/fsdp-onboarding-moe
```

如只需补跑指定候选或题目，直接使用 V2 的 `cap-eval run --only <candidate_id>`。

## 逐题诊断、跨轮次比较与 Trace 归档

每道题归档 `submission.patch`、原生训练日志和验证记录。工作流还归档 `state_transitions.jsonl`、每轮验证、Codex 原始事件和 Runner 用量。`candidate-timing.json` 由宿主适配器写入。比较候选耗时时使用 `agent_wall_seconds`，其中包含开发、自检和返修。哈希校验、环境预检及安装计入 `setup_seconds`，清理、用量归集和补丁导出计入 `teardown_seconds`。最终复跑另行计时。

将单次或多次评测汇总成逐题诊断报告（展示交付耗时、独立复跑耗时、Workflow NPU 门禁打回次数、训练首末步 loss、固定样本训练前后 loss，并可追溯到每个试次证据）：

```bash
python benchmarks/fsdp-onboarding/report.py \
  --source "1.24" runs/fsdp-onboarding/report.json \
  --output runs/fsdp-onboarding/delivery-report.md
```

跨轮次候选比较、实验条件一致性核验以及重试用量统计，继续使用 V2 统一的 `cap-eval compare`：

```bash
"$FSDP_EVAL_PYTHON" -m cap_eval compare \
  --arm "baseline=runs/fsdp-baseline:raw-codex" \
  --arm "workflow-v1.24=runs/fsdp-v1.24:mindspeed-workflow" \
  -o runs/compare-v1.24
```

分析交付耗时和 token 时，运行 `python benchmarks/fsdp-onboarding/trace_report.py <运行目录>`。输出包含开发和审查用量、命令输出大小、可定位到原 trace 的行号，以及开发门禁和最终验收的故障代码。候选自己运行的探针包含在开发耗时内。

`developer_startup` 记录各开发会话从首个 turn 开始到首笔模型用量事件的时间，以及 CLI 观察到的工作区路由超时重连次数。这段时间包含首个模型响应，成绩表仍按完整交付耗时统计。

`developer_training_commands` 用 Codex 会话的命令开始和结束事件统计单步探针和固定配方拉起，包含输出写进临时目录的命令。单步探针另外记录 `probe_verdicts` 和 `failed_probes_with_zero_exit`，用来区分探针判定和外层命令退出码。回执缺失或同一命令的回执互相冲突时记为 `unreported`。`observed_native_training_window_seconds` 按已归档的训练配置和日志估算覆盖时长。同一次探针可能出现在两项中。

保留原始 trace 时，运行 `python benchmarks/fsdp-onboarding/archive_traces.py <报告根目录> <独立归档目录>`。它按试次归档 CLI 事件、存在的 Codex rollout、工具调用输出、Runner 状态、复跑日志、封存的 rank 回执和评分回执，排除 `auth.json`、`resolved-probe.json` 和 `template-reference.json`，并保存文件清单与 SHA-256。原始 trace、本地配置和 `runs/` 产物均保留在运行归档目录，不提交到代码仓。

已经用于分析 trace 和改进工作流的模型用于回归。评估泛化能力时，先冻结工作流，再使用未参与这些改进的模型进行独立对照。
