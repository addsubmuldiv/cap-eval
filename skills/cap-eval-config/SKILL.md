---
name: cap-eval-config
description: >-
  把一句话的评测目标转换成 CapEval V2 配置，从项目里找候选、题库和验收。
  也用于修改、迁移或预检 eval.yaml。执行完整评测使用 cap-eval。
---

# CapEval V2 配置生成助手

把用户的业务目标转换成一份可编辑、可预检的 `eval.yaml`。使用 V2 的统一语法：
`candidates`（评测谁）、`tasks`（做哪些题）、`verifier`（怎样算完成）。
其余字段按需增加，不要为新手生成一份展开了所有默认值的配置。

本 Skill 负责**配置与预检**。执行评测、读取归档和解释报告属于后续任务。

## 1. 从意图和项目证据补齐配置

1. **读出评测目标。** “拿 X 跟裸 Codex 比一下”已经指定了两个候选。将 X 对应到现有产物，将裸 Codex 对应到 `kind: agent`。已有配置时保留无关字段和原有 ID。其余选项沿用现有配置或默认值。
2. **找出可核实的入口。** 先看当前配置和项目文件。有文件访问权限时，读入口及其调用说明。网页提供 `project_paths` 和 `python_contracts`，用这些静态证据完成同一步。
   - **候选。** 匹配用户说的名称和真实文件。Python 入口读取 `CAP_EVAL_PROMPT_FILE` 时可直接用 `path`，框架会提供提示文件。读 `CAP_EVAL_ARTIFACT` 时，`artifact_directories` 给出与资源引用吻合的目录。只有一个匹配项时直接用作 `artifact`。
   - **题库。** 用用户指定的题库，或唯一包含题目 `prompt.md` 的现有题库。仅有默认目录名时，继续确认其中有题。
   - **验收。** 优先复用已有独立验收。`python_contracts` 同时显示脚本读取 `CAP_EVAL_WORKSPACE` 且 `writes_verdict_json` 为真时，可用这个脚本作 `kind: script`。
3. **生成能确定的字段。** 每个候选都有可用入口、题库有题目、验收有依据时，直接生成草稿。遇到多个合理候选或缺少关键入口时，先给出已确定的部分，只问一个能区分剩余选项或补齐入口的问题。网页在 `questions` 里用中文提问。

如果用户已提供业务提示词和验收标准，可在其选定的项目内创建相应文件；无需为只修改配置的任务搬运 Skill、Workflow 或题库。新项目需要骨架时，可用 `cap-eval init <directory> --template skill`（也有 script、agent、hybrid），随后替换示例配置和题库引用，而不是把示例任务混入本次评测。已有项目不需要再次 init。

如能访问 CapEval V2 仓库，优先查阅同版本的 `README.md`、`docs/configuration.md`、`docs/parameters.md` 和 `docs/verification.md`。本 Skill 自带的 [配置示例](references/recipes.md) 可用于常见场景；不要将 V1 或旧版字段混入新版配置。

## 2. 生成最小的统一 YAML

以下是一个混合候选的示例，假设这些路径真实存在，且原 Workflow 的启动命令确实接受 `--task` 和 `--output`。根据用户的实际文件及接口替换，不要照抄不存在的路径和参数。

```yaml
candidates:
  - id: my-skill
    kind: skill
    path: ../existing-tools/my-skill
  - id: my-workflow
    kind: workflow
    command: ["{python}", "../existing-tools/workflow.py", "--task", "{prompt}", "--output", "{workspace}"]
  - kind: agent
reference: raw-agent
tasks:
  directory: ./tasks
verifier:
  kind: agent
  rubric: ./acceptance.md
```

### 候选：直接引用用户已有产物

- `kind: skill`：`path` 指向包含 `SKILL.md` 的目录或该文件。检查实际的 Skill name；同一 Skill 多版本比较时赋予不同候选 ID，不改原始 Skill。
- `kind: workflow`：提供唯一 `id` 和原始 `command` 参数数组，或用 `path` 简写单文件 Python 脚本，两者二选一。**不要要求原 Workflow 改代码来适配框架。** 读取原入口或用户给定的命令，按真实输入契约选择合适的传参方式：
  - 已接受文件或文本参数：使用 `{prompt}`（提示文件路径）、`{prompt_text}`（整段提示词）或 `{workspace}`（本次工作区路径）。
  - 已经读 stdin：添加 `stdin: prompt`。
  - 已经读固定提示文件：添加 `prompt_file: task.md`（文件名按原契约填写，不能覆盖初始工作区里的同名文件）。
  - 已经读某个环境变量：仅映射它本来支持的业务变量，例如 `env: {TASK_FILE: "{prompt}"}`。
  - 不接受提示词：保持原命令，把业务输入放在题目的 `workspace/`；候选默认就在本次工作区运行。
  - Python 可用 `"{python}"` 选择当前执行环境的解释器。路径参数拆成独立 argv 项；不把整个 shell 命令拼成一个字符串。依赖其他模块时保留真实运行环境或由维护者准备依赖。
- `kind: agent`：表示没有额外 Skill 的原生 Agent；省略 ID 时为 `raw-agent`。有多个裸 Agent 时显式赋不同 ID。
- 候选 ID 应唯一，首字符为 ASCII 字母或数字，其余可含 ASCII 字母、数字、`-`、`_`、`.`，不使用保留名。仅在用户需要比较方向时设置 `reference` 为实际存在的候选 ID；它不是胜出者。

### 题目：使用已有题库或明确引用文件

- `tasks: {directory: ./tasks}` 自动扫描每个直接子目录，目录名即题目 ID；每题必须有 `prompt.md`，可选 `workspace/` 初始文件和 `task.yaml`。
- 如需单题不同验收器、超时或目录之外的任务，使用 `tasks.entries.<id>`。新增显式题目必须提供 `prompt`；`workspace` 可选。
- 大型题库也可用 `tasks: {file: ./taskset.yaml}`，该文件使用同样的 `directory` / `entries` 结构。不要同时写 `file` 和其他两项。
- 所有相对路径统一以主 `eval.yaml` 所在目录为基准（包括单题覆盖）。可用绝对路径，Windows 建议使用 `D:/code/...`。核实每个文件和目录是否存在。

### 验收：由业务规则决定

| 用户已有材料 | 应生成的 verifier |
| --- | --- |
| 独立的确定性验收脚本 | `kind: script`，`path: ./verify.py` 或原有 `command`，二选一 |
| 自然语言标准 | `kind: agent`，`rubric: ./acceptance.md` |
| 必过测试 + Agent 审查 | `kind: agent`，`rubric` 加上 `tools: {tests: ./verify.py}`（也可引用审查 Skills） |

确定性验收脚本读取 `CAP_EVAL_WORKSPACE`，并将 JSON 对象（例如 `{"verdict": "pass", "reason": "matched expected output"}`，也可附 `metrics`）写到 `CAP_EVAL_VERDICT_FILE`。已有通用测试只返回退出码时，不要假装它已经符合判决协议；经用户同意后可独立包装验收入口，而不是改候选代码。

用户已有验收 Skill 时，可在 Agent 验收配置中增加 `skills: [../review-skills/my-review]`，仍需明确 `rubric`。原生验收 Agent 使用所选软件环境支持的 CLI，不把任意脚本的启动命令塞入 `kind: agent`。

验收器对每个候选应用相同标准。私有参考答案、验收脚本和 rubric 放在候选工作区之外。可信本机模式只适合开发态，不是严格安全隔离；正式评测或私有测试需要维护者提供适当的隔离环境。

### 环境与可选扩展

评测模型和凭证统一在 Profile 中配置。项目默认继承全局 Profile，用户指定时可引用已有的命名 Profile。没有全局配置时使用内置的 `local-auto`。完全离线且无需模型的 Workflow 和脚本验收可以使用 `profile: none`。重复次数按用户要求填写。

只添加业务需要的扩展，例如 `repeats`、`defaults.timeout_seconds`、单题预算与验收覆盖、`metrics`。加速卡资源或远程隔离环境应与软件 Profile 协调。不写 API Key、订阅 token、SSH 密码；不擅自修改全局配置，也不打开更宽松的执行权限来通过预检。未知模型用量不是零。

## 3. 写文件、预检、交付

1. 网页只提交草稿字段，由 CapEval 负责预览和预检。CLI 侧在已确定的项目目录小范围编辑 `eval.yaml`。如果关键入口仍有歧义，交付已确认部分并标明待确认项。
2. 使用真实的已安装 V2 CLI 执行：

   ```sh
   cap-eval check /actual/project/eval.yaml --json
   ```

   路径含空格时加引号；如果 `cap-eval` 未在 PATH 上，使用同一 V2 Python 环境的 `python -m cap_eval check <path> --json`。预检不执行评测试次、不调用模型，但会检查所选软件环境与凭证就绪情况。不要为仅写配置的请求安装工具、登录账号、构建镜像或启动模型；无法预检就如实报告。
3. 根据预检结果修复真实的 YAML、路径、重复 ID 或题库问题。若阻塞原因是环境或凭证，区分它与业务配置问题，说明应由维护者准备什么；不要改变用户的候选、验收标准或 Profile 语义来强行通过。
4. 给用户简短总结：配置文件位置、候选名单、题库与验收方式、候选 × 题目 × 轮次的计划规模、预检状态，以及仍需处理的问题。只有真正通过预检时才称其已通过。
5. 配置任务在预检结束后交付。实际评测由用户通过网页或 `cap-eval run <path>` 启动。

## 4. 修改旧配置

已有旧版 YAML 仍可能正常运行，不要仅因为看到旧语法就改动用户归档。用户明确要求迁移时，在同一份新语法中将 `skills`、`workflows`、`baseline` 转为 `candidates`，任务目录/列表转为 `tasks.directory` / `tasks.entries`，脚本或 agent 验收转为明确的 `verifier.kind` 对象。去掉旧内部执行计划字段前确认实际语义，尤其是原有候选 ID、指定模型、环境和验收条件。迁移后的配置要重新预检；改过的配置不能当作未变更的历史运行继续续跑。
