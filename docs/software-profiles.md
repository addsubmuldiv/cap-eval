# 全局环境配置（Profile）与项目分离

为了不用在每个评测项目里重复写模型、账号和机器参数，CapEval 把配置拆成了两层：
- **全局环境配置（Profile）**：管“**在哪里跑、用哪个模型、怎么鉴权**”。同一份 Profile 可以给多个评测项目共用。
- **项目配置（`eval.yaml`）**：只管“**测什么候选、跑哪些题、怎么验收**”。

## 常用命令

```sh
cap-eval config init              # 生成一份可编辑的全局配置文件（已有文件不会覆盖）
cap-eval config show              # 查看配置文件路径和所有可用 Profile
cap-eval config show --profile local-codex
cap-eval config use local-codex   # 切换默认 Profile（文件不存在时会自动创建）
cap-eval config check             # 预检 CLI、凭证、机器、镜像和验收环境（不调用模型）
```

配置文件默认保存在 `~/.cap-eval/config.yaml`（Windows 在用户主目录下）。团队共享时，可以通过环境变量 `CAP_EVAL_CONFIG` 指定其它路径。你可以直接编辑这个 YAML 文件，修改或新增自己的 Profile。

### 内置 Profile 一览

| Profile | 使用的模型 CLI | 凭证方式 | 运行环境 |
| --- | --- | --- | --- |
| `local-auto` | 自动探测可用 CLI | 在兼容 CLI 中优先选择可用 API 路由，否则复用已登录订阅 | 本机进程（可信开发） |
| `local-codex` | Codex | 本机已登录订阅 | 本机进程（可信开发） |
| `local-claude` | Claude Code | 本机已登录订阅 | 本机进程（可信开发） |
| `docker-linux` | Codex | 宿主 API Key 中继 | Linux Docker（示例，需先准备镜像） |
| `local-api` | 自动探测可用 CLI | 宿主 API Key 中继 | 本机进程 |

> **安全与凭证提示**：
> - **可信本机模式不等于安全隔离**：候选和本机共享系统环境，只适合调试自己信任的项目，不能用来跑不可信代码或隐藏测试题。正式评测请用 Linux Docker Profile。
> - **不要把密钥写进配置文件**：API Key 请留在宿主机的环境变量里，CLI 订阅凭证由各自的登录命令管理。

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
  laptop:
    harness: codex
    model: auto
    runtime: local
    credential_mode: subscription
    reviewer:
      agent: codex
      model: auto
```

使用自定义 Profile 时需要注意：
- **镜像需提前准备好**：`image` 必须已经在目标机器上拉取或构建完成（Dockerfile 可参考 `agent` / `hybrid` 模板）。
- **系统与中继限制**：在 Windows/macOS 上做严格隔离的 Docker 评测，需要通过 WSL 或 `ssh://` 连到 Linux Docker 宿主机。
- **路径基准**：自定义价目文件 `pricing` 的相对路径相对于全局配置文件所在目录；挂载 `mounts` 里的 `source` 是执行机上的绝对路径。
- **支持的其他字段**：Profile 里还可以统一设置 `usage`、`pricing`、`mounts`、`env`、`init_shell`、`shm_size`、`pids_limit`、`tmpfs_exec`、`cache_policy`、`resource_wait_seconds` 以及任务默认预算，具体写法见 [参数参考](parameters.md)。
- **验收 Agent**：可以在 `reviewer` 中单独指定验收用的 `agent`、`model`、`usage`、`credential_mode`，但需与整体运行环境兼容。
- **不改 Workflow 源码**：自定义 Workflow 只要写原本的启动命令即可，Profile 不会改写你的脚本代码；但仍需保证脚本的模型用量能被中继或原生日志采集到。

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

直接填写你已有 Skill 或 Workflow 的路径、题目目录和验收标准就行，不用把代码复制到评测目录里。然后直接运行：

```sh
cap-eval check
cap-eval run
```

想改用 Python 脚本验收时，把 `verifier` 换成 `verifier: {kind: script, path: ./verify.py}` 即可。单题也可以同样覆盖验收方式；结果查看 `report-latest.md`。

## 优先级与覆盖规则

当多个地方都配了参数时，按以下规则生效：
1. **命令行最优先**：`cap-eval run --profile NAME`（或 `check --profile NAME`）会覆盖项目里写的 `profile: NAME`。
2. **`default` 的含义**：新版 YAML 与 `auto` 省略 Profile 或写 `profile: default` 都会继承 `default_profile`。全局文件尚不存在时自动使用内置 `local-auto`，不会创建文件。只有旧版目录简写保留无全局文件时省略 Profile 的历史行为。
3. **项目与单项覆盖**：项目的 `defaults`、`usage` 和 `env` 按子字段合并；候选还可单独指定模型、CLI 或计量设置，题目可覆盖预算与验收方式。Agent 验收的基础设施默认值同样应用于单题验收对象。
4. **关闭继承**：写 `profile: none` 或传 `--profile none` 可以禁用 Profile 继承。旧版显式执行计划仍保持原有行为，迁移后的项目统一使用上述规则。
5. **归档可追溯**：每次运行的 `manifest.json` 都会锁死当时用到的 Profile 名称和实际参数。之后你改了全局 Profile，不会影响以前跑过的报告；但如果你用原来的 `-o` 目录续跑时环境已经不兼容，框架会拒绝续跑，提示你换一个新的输出目录。

> **关于 `cap-eval auto`**：与新版 YAML 使用同一默认 Profile；需要覆盖时才传 `--profile NAME`，纯离线运行可使用 `--profile none`。用 `--write-config` 导出项目配置时，不会把全局 Profile 的默认参数硬编码进去。
