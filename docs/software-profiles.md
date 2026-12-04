# 软件配置与评测项目分离

软件配置描述「在哪里、用什么模型和运行环境执行」，项目 `eval.yaml` 描述「评测什么、怎么验收」。同一个软件 Profile 可用于多个独立项目。

## 初始化和修改

```sh
cap-eval config init             # 可选：只创建文件，不覆盖已有配置
cap-eval config show             # 显示文件路径和现有 Profile
cap-eval config show --profile local-codex
cap-eval config use local-codex   # 修改默认 Profile；文件不存在时自动创建
cap-eval config check            # 检查 CLI、凭证、机器、镜像和验收环境，不调用模型
```

配置文件默认位于 `~/.cap-eval/config.yaml`，Windows 对应用户主目录。团队可通过环境变量 `CAP_EVAL_CONFIG` 指向另一份配置。直接编辑此 YAML，新增 Profile 或修改已有 Profile。内置 Profile：

| Profile | 模型 CLI | 凭证 | 运行环境 |
| --- | --- | --- | --- |
| local-auto | 自动选择可用 CLI | 优先 API，否则已登录订阅 | 可信本机 |
| local-codex | Codex | 已登录订阅 | 可信本机 |
| local-claude | Claude Code | 已登录订阅 | 可信本机 |
| docker-linux | Codex | 宿主 API | Linux Docker（示例，先准备镜像） |
| local-api | 自动选择可用 CLI | 宿主 API | 本机 |

可信本机模式不是安全隔离，不适合不可信候选或隐藏题目。初始化软件配置或使用内置默认模板会启用可信本机模式；严格隔离使用 Linux Docker Profile。API 密钥仅在宿主环境设置，CLI 订阅凭证仅由 CLI 登录管理，不应写入配置文件。

## 示例：团队配置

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

`image` 必须在目标机器上预先构建或拉取，参考 agent/hybrid 模板的 Dockerfile。机器配置、网络中继和 GPU/NPU 调度仍遵循现有运行限制。Windows/macOS 的严格模型中继需要 Linux/WSL 或 SSH Docker。自定义价格文件 `pricing` 的相对路径以软件配置文件所在目录为准；镜像挂载的 `source` 是执行主机上的绝对路径。Profile 还支持 `usage`、`pricing`、`mounts`、`env`、`init_shell`、`shm_size`、`pids_limit`、`tmpfs_exec`、`cache_policy`、`resource_wait_seconds` 和任务默认资源/超时；见 [参数参考](parameters.md)。验收 Agent 可单独指定 agent/model/usage/credential_mode，需要与运行环境兼容。自定义 Workflow 可通过原始 command 启动，输入由评测配置适配，无需修改源代码。模型用量仍须有可观测的中继或原生日志，Profile 不会重写其代码。

## 业务项目

```yaml
profile: default
skills: [../existing-repo/skills/my-skill/SKILL.md]
baseline: true
tasks: ./tasks
verifier:
  rubric: ./acceptance.md
```

用户只需填写已有 Skill 或 Workflow 的路径、题目和验收标准，不需要复制候选到项目目录。然后：

```sh
cap-eval check
cap-eval run
```

用 `verifier: ./verify.py` 切换到脚本验收。在单次评测内，所有候选共享相同题目和基础运行条件，结果在 `report-latest.md`。

## 选择和覆盖规则

1. CLI `--profile NAME` 优先于项目的 `profile: NAME`。
2. 未指定或指定 `default` 时使用配置文件的默认 Profile；没有软件配置文件时，显式 `profile: default` 使用内置默认，未指定 Profile 的旧项目保持原行为。
3. 项目的显式基础设施字段覆盖 Profile 默认值；defaults、usage、env 和 verifier 配置按字段合并。
4. `profile: none` 或 `--profile none` 禁用继承；完整 V2 YAML 原本就显式定义环境，不自动继承 Profile。
5. 运行清单记录 Profile 名称和解析后的执行条件，旧运行的报告不受 Profile 修改影响；如果变更导致运行条件不兼容，续跑会拒绝并要求另选输出目录。

`cap-eval auto` 同样支持 `--profile`：未创建软件配置时，可信本机任务可显式使用 `--profile default`；省略 Profile 保留旧的凭证行为，不会自动复用订阅。`--write-config` 导出的项目配置不复制软件默认参数。若需要一次性覆盖模型运行条件，可继续使用项目级旧字段。
