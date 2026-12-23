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

### Windows 本地开发，SSH 容器执行训练和检查

仅对可信的 Workflow 使用本地模式。候选代码以本机用户身份启动，不能把它当成隔离不可信代码的容器。Windows 需要 Python、Git、SSH 和已登录的 Codex CLI，无需 WSL 或 Docker。镜像均在远端，训练镜像需要 Python 3、Git 和训练依赖，无需 Codex、Node.js 或模型服务凭据。

```yaml
default_profile: windows-ssh
profiles:
  windows-ssh:
    runtime: docker
    runner_location: local
    credential_mode: subscription
    usage: {metering: codex-host-subscription}
    harness: codex
    model: gpt-6-sol
    machines: ["ssh://train-a"]
    image: evaluation:local
    multinode:
      backend: ssh-docker
      worker_image: training:local
      workers:
        - {ssh: "ssh://train-a", train_address: 10.0.0.1}
      mounts:
        - {source: /data/models/demo, target: /model, readonly: true}
```

将机器、镜像和挂载替换为实际值。独立验收用 image 指定的干净容器。Runner 和 Codex CLI 在本地运行。首次命令前上传初始工作区，之后在首节点 /workspace 读写代码、执行 Gate。阶段报告写在本地供 Runner 校验，Gate 执行前同步本地改动，执行后回收仓库外的结构化报告。普通远端命令不触发代码回传。多机启动时按首节点内容更新其余节点，节点私有日志请写到 /output。任务结束后回收首节点文件变化与删除，再进行独立验收。权重保留在远端。同步冲突会中止本次执行，工作区不支持符号链接。

Agent 用 `capeval-job env` 查看拓扑，用 `capeval-job exec -- COMMAND` 在首节点执行，用 `capeval-job run -- COMMAND` 在所有租用节点执行。用 `capeval-job logs` 查看最近输出，用 `capeval-job pull RELATIVE_PATH` 把首节点 /output 下的文件复制到远端 /workspace。多行编辑可以把 UTF-8 脚本通过管道交给 `capeval-job exec --stdin -- python3 -`。工具由 CapEval 绑定本次容器，不接受宿主机或容器名参数。

### 容器模式下使用 Codex 订阅

默认值为 `runner_location: container`。API 模式可在容器内运行 Codex CLI。以下说明适用于订阅模式。

在运行 Docker 的 Linux 机器上启动 CapEval。先在该宿主安装 Codex CLI 并登录 ChatGPT，容器镜像内也要安装支持 `codex exec-server --listen stdio` 的 Codex CLI。选择明确的模型 ID。

```yaml
default_profile: container-codex-subscription
profiles:
  container-codex-subscription:
    runtime: docker
    credential_mode: subscription
    harness: codex
    model: gpt-6-luna
    image: your-eval-runtime:local
    usage:
      metering: codex-host-subscription
```

宿主 Codex 持有登录凭证，工具调用由该试次容器内的 exec-server 执行。CapEval 在容器中提供 `codex exec` 和 `codex exec resume` 入口，Workflow 可以从 `PATH` 调用它。容器的模型入口仅接受该次试验的提示、固定模型和会话，验收脚本仍由单独的断网容器运行。用量来自宿主 Codex 的原生日志。也可以在 Windows 上启动 CapEval，通过 machines 指定 SSH Docker 宿主机。

## Docker 容量、目录与预检

训练任务按机器和试次分配资源。Web UI 的 Docker Profile 可以设置资源与容量、权限与缓存、环境预检。保存后点击「测试已保存的运行环境」，或运行 `cap-eval config check --profile qwen4-a2-auto`。单机四卡配置见 [Qwen4 示例](../examples/profiles/qwen4-a2.yaml)。使用示例前请核对镜像、模型与数据挂载。示例的订阅模式需要在已登录 Codex 的 Linux Docker 主机上运行。

```yaml
profiles:
  training:
    runtime: docker
    image: my-training:latest
    defaults: {cards: 4}
    resources:
      shm_size: auto
      min_shm: 32g
      memory_limit: auto
      tmp_size: auto
      min_free_disk: 20g
      cache_size: auto
      pids_limit: 8192
      nofile_limit: 1048576
    permissions:
      writable_home: true
      writable_cache: true
      tmpfs_exec: true
    cache: {backend: disk, root: auto, cleanup: true}
    preflight: {enabled: true, filesystem: true, accelerator: true, distributed: true}
```

- 分配加速卡的容器自动启用资源默认值。普通 Docker 任务可以通过上述任一配置组启用。普通本地进程不使用这些选项。
- 容量接受正整数形式的 Docker 大小字符串（如 `128g`、`512m`）或 `auto`。自动共享内存上限取 Docker 主机总内存与显式内存上限中较小值的 1/4，最多 128 GiB。临时目录同理，最多 64 GiB。无法取得主机总内存时，以显式内存上限或 4 GiB 为估算基础。自动内存上限不额外限制 Docker。上限不预留物理内存，并发任务仍会竞争内存。
- `min_shm` 和 `min_free_disk` 是准入要求，默认无额外最低值。前者检查共享内存上限及容器内可用量，后者检查输出盘。对特定模型有已知要求时应显式填写。Qwen4 示例采用此前复验通过的 128 GiB 共享内存配置，并将最低输出盘空间设为 50 GiB。
- 每个阶段有独立的 HOME 和缓存。默认 `/cache` 位于宿主机临时目录或运行目录下的独立磁盘目录。可通过 `cache.root` 更改容器路径。显式设置的缓存环境变量优先。磁盘模式的 `cache_size` 是最低可用容量，Docker bind mount 不提供单目录硬配额。使用 `backend: tmpfs` 时它是硬上限，自动取内存的 1/8，最多 32 GiB。`cleanup: false` 只允许配合 disk，保留独立目录，后续试次不会复用。只读模型挂载和验收区限制保持不变。
- `writable_home` 和 `writable_cache` 关闭后停用相应的专用可写挂载。训练任务默认允许在临时目录运行编译产物。开启预检时，如果镜像缺少当前 UID，CapEval 会复制镜像内的 `/etc/passwd` 并补充当前用户，保留原 UID 和 GID。设备预检、开发和独立验收容器都只读挂载这份临时映射，宿主机和镜像不受影响。部分昇腾环境在缺少用户映射时能识别设备，但 HCCL 初始化会报 `ra init failed,return[19]`。
- 文件系统探测检查写入、容量以及训练所需的临时文件执行权限。运行时在分配设备后再次探测。PyTorch 硬件检查需显式开启，`accelerator` 运行单卡 BF16 矩阵乘法，`distributed` 还在每台主机的多张卡上执行 AllReduce。跨主机网络连通性由多机后端另行检查。探测失败时不启动候选，运行记录标为 `infra_error`。成功试次的 `runtime-preflight.json` 记录实测容量，执行记录中的 `isolation.limits` 记录实际设置。
- 对按卡数调度的任务，开启硬件检查后，`cap-eval check`、`cap-eval config check`、网页的「检查草稿」和「测试已保存的运行环境」会临时申请空闲卡，检查结束后释放。若暂时无法取得租约，结果会标明设备测试推迟到运行时。自动加载和保存配置不会占卡。正式执行仍会对实际分配的卡重新检查。预检失败时可查看试次目录的 `runtime-preflight.json` 和 `runner-error.log`，修复环境后用原输出目录续跑。
- 可在 `eval.yaml` 或 `task.yaml` 的 `container` 下覆盖相同分组的单个字段。例如 `container: {resources: {shm_size: 160g}}`。优先级从高到低为任务、项目、Profile、内置默认值。原顶层 `shm_size`、`tmpfs_exec`、`pids_limit` 仍可用，同层优先采用分组字段。任务原有的 `resources` 列表仍表示互斥资源。多机 Worker 继承容器策略，独立配置的 Worker 共享内存优先。
