# CapEval V2 常用配置示例

只有在对应文件和目录存在、原命令的输入契约一致时，这些配置才可直接预检。把它们当作语法示例，不要凭空假设用户的路径、参数或验收规则。
以下全部使用同一套 `candidates` / `tasks` / `verifier` 语法。

## 1. 两个已有 Skill 与裸 Agent，用业务标准验收

用户说：“我有两个版本的 Skill，题库在 tasks，按 acceptance.md 验收，顺便和裸 Agent 对比。”

```yaml
candidates:
  - id: skill-v1
    kind: skill
    path: ../skills/skill-v1
  - id: skill-v2
    kind: skill
    path: ../skills/skill-v2/SKILL.md
  - kind: agent
reference: raw-agent
tasks:
  directory: ./tasks
verifier:
  kind: agent
  rubric: ./acceptance.md
```

模型和验收 Agent 默认继承软件 Profile。不要把两个 Skill 安装到同一个候选，或者把它们的内部 name 修改成候选 ID。题目通过条件不随候选改变。

## 2. 纯离线 Workflow，不接受提示词或框架环境变量

用户说：“两个已有 Python 脚本直接读当前目录的 input.txt，写 result.txt，不使用模型。现成 verify.py 验收。”

```yaml
profile: none
candidates:
  - id: workflow-a
    kind: workflow
    command: ["{python}", "../workflows/a.py"]
  - id: workflow-b
    kind: workflow
    path: ../workflows/b.py
tasks:
  directory: ./tasks
verifier:
  kind: script
  path: ./verify.py
```

把 input.txt 放入每道题的 `workspace/`；原 Workflow 不需要改参数，也不需要读取 CapEval 环境变量。只有明确不需要模型的评测才使用上述 `profile: none`。

## 3. 原始 Workflow 接受 stdin、固定文件或自有环境变量

先确认真实输入方式，再使用对应字段，**这些是替代方式，不是必须全部配置**。

| 原始 Workflow 接口 | 配置方法 |
| --- | --- |
| `python run.py --task input.md --output outputs/` | `command: ["{python}", "./run.py", "--task", "{prompt}", "--output", "{workspace}"]` |
| `python run.py --prompt "提示内容"` | `command: ["{python}", "./run.py", "--prompt", "{prompt_text}"]` |
| 通过 stdin 读取提示 | 原命令 + `stdin: prompt` |
| 固定读取 `request.md` | 原命令 + `prompt_file: request.md`，不覆盖初始同名文件 |
| 读取原有 `TASK_FILE`、`OUTPUT_DIR` | 原命令 + `env: {TASK_FILE: "{prompt}", OUTPUT_DIR: "{workspace}"}` |

下面是固定读取 request.md 的 Workflow；普通题用共享脚本，特殊题改用自己的脚本，另有一道目录外的题等待人工验收。各路径依然相对于主 eval.yaml。

```yaml
profile: none
candidates:
  - id: file-workflow
    kind: workflow
    command: ["{python}", "../workflows/read_fixed_file.py"]
    prompt_file: request.md
tasks:
  directory: ./tasks
  entries:
    edge:
      timeout_seconds: 300
      verifier:
        kind: script
        path: ./verify-edge.py
    external:
      prompt: ../dataset/external.md
      workspace: ../dataset/input
      verifier:
        kind: manual
verifier:
  kind: script
  path: ./verify.py
repeats: 2
```

如果需要加载额外 tasks 文件，可把上述 `directory` / `entries` 放入 taskset.yaml，再将主配置的 tasks 部分替换成 `tasks: {file: ./taskset.yaml}`。

## 4. 先运行现有独立检查脚本，再由 Agent 审查

用户说：“有 Workflow，先跑 verify.py 的确定性测试，满足后按 acceptance.md 审查。”

```yaml
candidates:
  - id: workflow
    kind: workflow
    command: ["{python}", "../workflows/a.py"]
tasks:
  directory: ./tasks
verifier:
  kind: agent
  rubric: ./acceptance.md
  tools:
    tests: ./verify.py
```

必过检查脚本必须符合 CapEval 判决文件协议。不要把候选自己的内部评审当作独立验收或把两个验收类型放到同一个 verifier 对象。

## 5. 最常见的迁移关系

| 旧字段 | 新字段 |
| --- | --- |
| `skills` | `candidates` 下 `kind: skill` + `path` |
| `workflows` 的 name/path/command | `candidates` 下 `kind: workflow` + `id` + path 或 command |
| `baseline: true` | 添加 `kind: agent`；新的默认 ID 是 raw-agent |
| `tasks: ./tasks` | `tasks: {directory: ./tasks}` |
| 脚本路径形式的 `verifier` | `verifier: {kind: script, path: ./verify.py}` |
| rubric 形式的验收 | `verifier: {kind: agent, rubric: ./acceptance.md}` |

不要自动改用户已经运行的旧配置；迁移后需要检查旧 ID、凭证规则和归档兼容性。复杂的显式旧执行计划应先核实同版本的配置文档，再逐字段迁移，不能机械删除旧字段。
