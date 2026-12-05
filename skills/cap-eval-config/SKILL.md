---
name: cap-eval-config
description: >-
  为 CapEval V2 的单次业务评测创建、修改、迁移或检查 eval.yaml。
  当用户说“帮我写评测配置”“把现有 Skill、Workflow 和裸 Agent 放在一起评测”
  或提供题库、验收标准并希望生成配置时，使用本 Skill。
  Author and preflight CapEval V2 project YAML for benign evaluation tasks;
  do not start evaluation runs unless separately requested.
---

# CapEval V2 配置生成助手

把用户的业务目标转换成一份可编辑、可预检的 `eval.yaml`。使用 V2 的统一语法：
`candidates`（评测谁）、`tasks`（做哪些题）、`verifier`（怎样算完成）。
其余字段按需增加，不要为新手生成一份展开了所有默认值的配置。

本 Skill 负责**配置与预检**。执行评测、读取归档和解释报告属于后续任务。

## 1. 先确认真实业务输入

先检查现有项目、用户指定的路径和文件，再提问。仅对无法从上下文或文件确定的关键项询问用户：

- **项目路径**：在哪里创建或修改 `eval.yaml`？已有配置时保留未要求修改的字段及候选 ID。
- **候选**：有哪些 Skill、Workflow 或裸 Agent？Skill 应引用实际目录或 `SKILL.md`；Workflow 应知道原本怎样启动、接受什么输入、交付什么结果。不要猜测参数或凭空增加对照候选。
- **题目**：已有哪个题库？每道题的提示词、初始代码或数据在哪里？不要把模板中的示例题目当作用户的真实题库。
- **验收**：已有独立验收脚本、自然语言验收标准，还是明确要求人工验收？如果验收标准缺失，询问怎样才算通过，不要编造参考答案或默认为通过。

如果用户已提供业务提示词和验收标准，可在其选定的项目内创建相应文件；无需为只修改配置的任务搬运 Skill、Workflow 或题库。新项目需要骨架时，可用 `cap-eval init <directory> --template skill`（也有 script、agent、hybrid、manual），随后替换示例配置和题库引用，而不是把示例任务混入本次评测。已有项目不需要再次 init。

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
| 明确要求人工复核 | `kind: manual` |

确定性验收脚本读取 `CAP_EVAL_WORKSPACE`，并将 JSON 对象（例如 `{"verdict": "pass", "reason": "matched expected output"}`，也可附 `metrics`）写到 `CAP_EVAL_VERDICT_FILE`。已有通用测试只返回退出码时，不要假装它已经符合判决协议；经用户同意后可独立包装验收入口，而不是改候选代码。

用户已有验收 Skill 时，可在 Agent 验收配置中增加 `skills: [../review-skills/my-review]`，仍需明确 `rubric`。原生验收 Agent 使用所选软件环境支持的 CLI，不把任意脚本的启动命令塞入 `kind: agent`。

验收器对每个候选应用相同标准。私有参考答案、验收脚本和 rubric 放在候选工作区之外。可信本机模式只适合开发态，不是严格安全隔离；正式评测或私有测试需要维护者提供适当的隔离环境。

### 环境与可选扩展

默认不写模型、凭证、容器、机器、计费或重复字段：新版配置自动继承软件默认 Profile。没有全局配置文件时使用内置 `local-auto`；若需要模型仍必须已有可用凭证或已登录 CLI。只在用户明确要求时选择已有的命名 Profile 或模型等覆盖。纯离线、明确无需模型的 Workflow + 脚本/人工验收可用 `profile: none`，不要为需要模型的候选或验收器关闭其环境继承。

只添加业务需要的扩展，例如 `repeats`、`defaults.timeout_seconds`、单题预算与验收覆盖、`metrics`。加速卡资源或远程隔离环境应与软件 Profile 协调。不写 API Key、订阅 token、SSH 密码；不擅自修改全局配置，也不打开更宽松的执行权限来通过预检。未知模型用量不是零。

## 3. 写文件、预检、交付

1. 先确认输出位置，再创建或小范围编辑 `eval.yaml`。检查所有引用路径、候选 ID、题目和独立验收；不要留下未解释的占位路径，不要覆盖用户已有业务文件。如果关键输入仍缺失，说明缺哪项并把输出标为草稿，而非声称可直接运行。
2. 使用真实的已安装 V2 CLI 执行：

   ```sh
   cap-eval check /actual/project/eval.yaml --json
   ```

   路径含空格时加引号；如果 `cap-eval` 未在 PATH 上，使用同一 V2 Python 环境的 `python -m cap_eval check <path> --json`。预检不执行评测试次、不调用模型，但会检查所选软件环境与凭证就绪情况。不要为仅写配置的请求安装工具、登录账号、构建镜像或启动模型；无法预检就如实报告。
3. 根据预检结果修复真实的 YAML、路径、重复 ID 或题库问题。若阻塞原因是环境或凭证，区分它与业务配置问题，说明应由维护者准备什么；不要改变用户的候选、验收标准或 Profile 语义来强行通过。
4. 给用户简短总结：配置文件位置、候选名单、题库与验收方式、候选 × 题目 × 轮次的计划规模、预检状态，以及仍需处理的问题。只有真正通过预检时才称其已通过。
5. 到此停止。可以告诉用户下一步是 `cap-eval run <path>`；**不要自动执行** `run`、实际试跑的 `auto`、人工判分或生成虚假的评测结果。

## 4. 修改旧配置

已有旧版 YAML 仍可能正常运行，不要仅因为看到旧语法就改动用户归档。用户明确要求迁移时，在同一份新语法中将 `skills`、`workflows`、`baseline` 转为 `candidates`，任务目录/列表转为 `tasks.directory` / `tasks.entries`，脚本或 agent 验收转为明确的 `verifier.kind` 对象。去掉旧内部执行计划字段前确认实际语义，尤其是原有候选 ID、指定模型、环境和验收条件。迁移后的配置要重新预检；改过的配置不能当作未变更的历史运行继续续跑。
