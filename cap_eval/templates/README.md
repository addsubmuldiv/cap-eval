[← 返回首页](../../README.md) · [配置指南](../../docs/configuration.md) · [验收机制](../../docs/verification.md)

# 评测项目模板

所有模板都使用同一套 `candidates`、`tasks`、`verifier` YAML 语法。可通过 `cap-eval init my-eval --template NAME` 生成，也可直接复制对应模板目录。

示例中的 `{python}` 表示执行环境的 Python 解释器，由 CapEval 自动替换；本机运行即当前运行 CapEval 的 Python。你也可以直接填写自己的 Workflow 启动命令。

| 模板 | 适用场景 |
| --- | --- |
| `script`（默认） | 两个 Workflow 的离线对比，无需模型或 Docker |
| `skill` | Skill 与同一个裸 Agent 的对比 |
| `agent` | 独立 Agent 根据验收标准判断结果 |
| `hybrid` | 先运行脚本检查，再由 Agent 验收 |
| `manual` | 人工验收，按报告中的 `cap-eval judge` 命令录入 |

进入项目目录执行 `cap-eval check`、`cap-eval run`，然后打开终端提示的 `report-latest.md`。添加题目请新建 `tasks/<id>/prompt.md`，单题扩展使用 `task.yaml` 或 `tasks.entries.<id>`。比较 Skill 时直接填 `kind: skill` 的 `path`，可加 `kind: agent` 作为裸 Agent（默认 ID 为 `raw-agent`）。纯离线模板的 `profile: none` 禁止继承全局环境；引入模型后可删除它或改为 `profile: default`。详见 [配置指南](../../docs/configuration.md) 与 [验收机制](../../docs/verification.md)。

## 在本机进行 Agent 验收

安装并登录 Codex 或 Claude Code 后，运行：

```sh
cap-eval init my-eval --template agent
cd my-eval
cap-eval check
cap-eval run
```

项目默认继承全局环境配置；没有全局配置文件时，内置环境优先使用可用 API Key，否则复用已登录订阅。可选用 `cap-eval config use local-codex` 或 `local-claude` 固定 CLI 与订阅模式。

本机工作区副本和独立进程不提供严格隔离，**仅适合可信候选和题目**，不适合不可信代码或隐藏验收标准。订阅 Token 为客户端观测值，不是供应商确认的计费量。

## 使用严格 Docker 验收

请使用 Linux / WSL 或 SSH Linux Docker 执行机；Windows 上直接运行 CapEval 不支持本机 Docker 模型代理。进入已生成的 `agent` / `hybrid` 项目，选择与评测兼容的 Codex CLI 版本并构建参考镜像：

```sh
docker build --build-arg CODEX_VERSION=<installed-compatible-version> -t eval-review:v1 .
```

将命令中的版本占位符替换为实际版本。在全局配置（`cap-eval config show` 可查看路径）中添加 Profile，设置 `harness: codex`、`runtime: docker`、`credential_mode: api`、`image: eval-review:v1`，通过 `cap-eval config use NAME` 选中。API Key 只放在宿主机环境变量中，不要写入 YAML 或镜像。远端评测需在目标机器上准备好镜像，并在 Profile 中填写实际 SSH 地址。执行前先跑 `cap-eval check`。

## 接入已有 Workflow

直接填写原有启动命令，例如 `command: ["python", "../existing-repo/run.py", "--task", "{prompt}", "--output", "{workspace}"]`，候选不需要读取 CapEval 专用环境变量。如果原 Workflow 接收 stdin、固定文件或环境变量，可分别使用 `stdin: prompt`、`prompt_file: task.md`、`env: {TASK_FILE: "{prompt}"}`；单个 Python 脚本也可使用 `path: ./script.py` 简写。
