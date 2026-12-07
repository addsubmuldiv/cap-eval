[← 返回首页](../README.md) · [配置指南](configuration.md) · [参数参考](parameters.md) · [运行环境与分卡](runtime-and-scheduling.md)

# 全局环境配置（Profile）

为了避免在每个评测项目里反复填写模型、账号、镜像和机器地址，CapEval 把配置拆成了清晰的两层：

- **全局环境配置（Profile）**：统一管“**在哪里跑、用哪个模型、怎么鉴权**”，一次配好，多个评测项目共用。
- **项目配置（`eval.yaml`）**：只聚焦“**测哪些方案、跑哪些题、怎么验收**”，方便提交到代码仓库与团队共享。

```mermaid
flowchart LR
    subgraph Global["全局环境层 (~/.cap-eval/config.yaml)"]
        P1["Profile: local-codex (本机调试)"]
        P2["Profile: team-linux (远程 Docker / 多机)"]
    end

    subgraph Projects["项目业务层 (随仓库管理)"]
        E1["项目 A: eval.yaml (候选 + 题库 + 验收)"]
        E2["项目 B: eval.yaml (候选 + 题库 + 验收)"]
    end

    P1 -.->|"cap-eval run --profile local-codex"| E1
    P2 -.->|"profile: default"| E1
    P2 -.->|"profile: default"| E2
```

> **新手提示**：如果只是先跑离线示例，或者直接使用本机已登录的 Codex / Claude Code，**完全可以跳过手动配置 Profile**，框架会自动选用内置的 `local-auto` 环境。

## 目录

- [常用命令](#常用命令)
- [内置 Profile 一览](#内置-profile-一览)
- [示例：团队共享配置](#示例团队共享配置)
- [业务项目怎么写](#业务项目怎么写)
- [优先级与覆盖规则](#优先级与覆盖规则)

---

## 常用命令

```sh
cap-eval config init              # 生成一份可编辑的全局配置文件（已有文件不会覆盖）
cap-eval config show              # 查看配置文件路径和所有可用 Profile
cap-eval config show --profile local-codex
cap-eval config use local-codex   # 切换默认 Profile（文件不存在时会自动创建）
cap-eval config check             # 预检 CLI、账号凭证、机器、镜像和验收环境（不调用模型）
```

配置文件默认保存在 `~/.cap-eval/config.yaml`（Windows 在用户主目录下）。团队共享时，可以通过环境变量 `CAP_EVAL_CONFIG` 指定其他路径。你可以直接编辑这个 YAML 文件，修改或新增自己的 Profile。

在 Web 界面点顶栏的「管理 Profile」，可以新建或编辑 Profile。运行环境、CLI、模型、镜像、机器和默认预算都可直接填在表单里，「高级设置」可编辑其它 YAML 字段。保存后，使用该 Profile 的项目会在下次预检或运行时读取新配置。用顶栏的下拉框切换全局默认项。

### 内置 Profile 一览

| Profile | 使用的模型 CLI | 凭证方式 | 运行环境 |
| --- | --- | --- | --- |
| `local-auto` | 自动探测可用 CLI | 优先选配好 API Key 的 CLI，否则复用本机已登录订阅 | 本机进程（仅适合可信开发） |
| `local-codex` | Codex | 本机已登录订阅 | 本机进程（仅适合可信开发） |
| `local-claude` | Claude Code | 本机已登录订阅 | 本机进程（仅适合可信开发） |
| `docker-linux` | Codex | 本地 API 代理 | Linux Docker（示例，需先准备镜像） |
| `local-api` | 自动探测可用 CLI | 本地 API 代理 | 本机进程 |

> **安全与凭证提示**：
> - **可信本机模式不等于安全隔离**：候选和本机共享系统环境，只适合调试自己信任的项目，不能用来跑不可信代码或隐藏测试题。正式评测请用 Linux Docker Profile。
> - **不要把密钥写进项目配置**：启动环境里的 `OPENAI_API_KEY` 优先。也可以在网页「管理 Profile」保存一个备用 Key。CLI 订阅账号由各自的登录命令管理。

凭证默认保存在运行 CapEval 的账号下 `~/.cap-eval/secrets/`，也可以用 `CAP_EVAL_SECRETS_DIR` 指定本地凭证目录。网页保存的评测 Key 对应目录里的 `openai-api-key`。在网页重新填写可以替换它。删除该文件后重启网页服务即可清除保存的 Key，启动环境里独立配置的 Key 仍会生效。报告服务和训练节点使用各自的凭证文件。

---

## 示例：团队共享配置

```yaml
default_profile: team-linux
profiles:
  team-linux:
    harness: codex
    model: auto
    credential_mode: api
    runtime: docker
    machines: [ssh://eval-host]
    image: eval-review:v1
    defaults:
      timeout_seconds: 600
      verifier_timeout_seconds: 600
    reviewer:
      agent: codex
      model: auto
    report_agent:
      runtime: windows
      agent: codex
      model: auto
      credential_mode: subscription
  laptop:
    harness: codex
    model: auto
    runtime: local
    credential_mode: subscription
    reviewer:
      agent: codex
      model: auto
```

在这个例子中，`team-linux` 在 `ssh://eval-host` 的 Docker 容器里跑候选，使用评测凭证。试次结束后，CapEval 在启动端调用 Windows 上已登录 ChatGPT 的 Codex，用归档结果生成报告。启动端需要能调用 Windows PowerShell 和该用户的 Codex CLI。

要在网页配置相同的组合，打开「管理 Profile」，选择远端 Docker Profile，在「报告生成」选「AI 报告 · 本机 Windows」，报告 CLI 选 Codex，凭证选「Windows 上已登录的 ChatGPT」。报告模型填 `auto` 可使用该 CLI 的默认模型，也可指定订阅支持的模型。点「检查报告环境」核对本机环境，再保存 Profile。若选择报告服务 API Key，则需单独填写报告模型、服务地址和报告密钥。评测 Key 与报告 Key 分别管理。

报告运行位置、凭证和回退行为见[报告 Agent 设计](design-report-agent.md)。

Windows 报告 Agent 的超时键为 `timeout_seconds`，范围是 1 到 600 秒，默认 180 秒。API 模式要明确指定模型，并在 `provider` 填写 `id`、`protocol`、`base_url` 和独立报告密钥的 `credential_ref`。Codex 使用 `openai_responses`，Claude Code 使用 `anthropic_messages`。容器报告 Agent 的超时键是 `timeout`。

在「多机训练」里为每个节点填写 SSH 地址。使用已保存的密码时，Profile 的 `ssh_credential_ref` 引用与该地址绑定的本机密码。密码登录和密钥登录都读取启动端 SSH 配置中的主机别名和端口。节点池和题目配置示例见[运行环境与分卡](runtime-and-scheduling.md)。

项目也可以单独配置容器报告 Agent。同一项目只能选择一个报告来源，Profile 已配置 `report_agent` 时，请省略项目 YAML 的同名字段。

使用自定义 Profile 时需要注意：
- **镜像需提前准备好**：`image` 必须已经在目标机器上拉取或构建完成（Dockerfile 可参考 `agent` / `hybrid` 模板）。
- **系统与代理限制**：在 Windows / macOS 上做严格隔离的 Docker 评测，需要通过 WSL 或 `ssh://` 连到 Linux Docker 宿主机。
- **路径基准**：自定义价目文件 `pricing` 的相对路径以全局配置文件所在目录为准；挂载 `mounts` 里的 `source` 是执行机上的绝对路径。
- **支持的其他字段**：Profile 里还可以统一设置 `usage`、`pricing`、`mounts`、`env`、`init_shell`、`shm_size`、`pids_limit`、`tmpfs_exec`、`cache_policy`、`resource_wait_seconds` 以及任务默认预算，具体写法见 [参数参考](parameters.md)。
- **验收 Agent**：可以在 `reviewer` 中单独指定验收用的 `agent`、`model`、`usage`、`credential_mode`，但需与整体运行环境兼容。
- **不改 Workflow 源码**：自定义 Workflow 只要写原本的启动命令即可，Profile 不会改写你的脚本代码；但仍需保证脚本的模型用量能被代理或原生日志统计到。

---

## 业务项目怎么写

有了全局 Profile，项目里的 `eval.yaml` 可以非常精简：

```yaml
profile: default
candidates:
  - kind: skill
    path: ../existing-repo/skills/my-skill/SKILL.md
  - kind: agent
tasks:
  directory: ./tasks
verifier:
  kind: agent
  rubric: ./acceptance.md
```

直接填已有 Skill 或 Workflow 的路径、题目目录和验收标准就行，不用把代码复制到评测目录里。然后运行：

```sh
cap-eval check
cap-eval run
```

想改用 Python 脚本验收时，把 `verifier` 换成 `verifier: {kind: script, path: ./verify.py}` 即可。单题也可以同样覆盖验收方式；结果查看 `report-latest.md`。

---

## 优先级与覆盖规则

当多个地方都配了参数时，按以下规则生效：
1. **命令行最优先**：`cap-eval run --profile NAME`（或 `check --profile NAME`）会覆盖项目里写的 `profile: NAME`。
2. **`default` 的含义**：新建 YAML 与 `auto` 省略 Profile 或写 `profile: default` 都会继承 `default_profile`。全局文件不存在时自动使用内置 `local-auto`，不会自动创建文件。
3. **模型统一从 Profile 读取**。项目的 `defaults`、`usage` 和 `env` 按子字段合并。候选可指定 CLI 和用量统计设置，题目可覆盖预算与验收方式。验收模型在 Profile 的 `reviewer.model` 中单独设置。
4. **关闭继承**：写 `profile: none` 或传 `--profile none` 可以禁用 Profile 继承。
5. **归档可追溯**：每次运行的 `manifest.json` 都会锁定当时用到的 Profile 名称和实际参数。之后你改了全局 Profile，不会影响以前跑过的报告；但如果你用原来的 `-o` 目录续跑时环境已经不兼容，框架会拒绝续跑并提示换一个输出目录。

> **关于 `cap-eval auto`**：与标准 YAML 使用同一默认 Profile；需要覆盖时传 `--profile NAME`，纯离线运行可用 `--profile none`。用 `--write-config` 导出项目配置时，不会把全局 Profile 的默认参数硬编码进去。

## 本机凭证与归档

默认配置是 `~/.cap-eval/config.yaml`，保存的凭证位于 `~/.cap-eval/secrets/`。可以分别用 `CAP_EVAL_CONFIG` 和 `CAP_EVAL_SECRETS_DIR` 指定路径。

| 文件或目录 | 内容 |
| --- | --- |
| `openai-api-key` | 网页保存的评测 OpenAI Key。本机的 `OPENAI_API_KEY` 优先。 |
| `report-agents/` | 按服务和地址保存的独立报告 API Key。 |
| `ssh-workers/` | 网页为训练节点保存的密码，Profile 保存的是引用。 |

这些凭证保存在启动端用户的文件系统中。清理凭证前先停止使用该 Profile 的运行，再清除对应文件。API Key 需要作废时，到服务商的控制台撤销。项目的 `runs/` 目录独立保存清单、日志和结果。

本机 CLI 复用登录的方式适合可信项目。需要隔离候选和私有验收材料时使用 Docker，模型 API 凭证由宿主机代理使用。
