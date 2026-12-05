# 运行环境、多机与动态分卡

CapEval 根据配置自动选择合适的执行模式，从本机快速试跑到多机多卡并行隔离平滑过渡。

## 三种运行模式一览

| 模式 | 触发条件 | 隔离程度 | 适用场景 |
| --- | --- | --- | --- |
| **本机进程** | 未配置 `image`，仅 `local` | 独立工作区与逐轮 `HOME`，仍可访问本机文件系统 | 本地快速调试、轻量 Workflow 试跑 |
| **单机 Docker** | 配置了 `image`，仅 `local` | 候选与验收各起独立容器，只读验收，网络受控 | 正式单机评测、独立验收 Agent、私有验收材料 |
| **多机 / 动态分卡** | 配置了远程 `ssh://` 机器或任务 `cards > 0` | 跨机 Docker 隔离 + 设备级租约 + 独立远端中继端口 | GPU / Ascend NPU 训练与适配任务、多机并发 |

---

## 一、Docker 容器环境准备

### 镜像冻结机制

`image` 可直接写常规标签（如 `eval-training:v1`）或完整镜像 ID。准备阶段 CapEval 在执行机上通过 `docker image inspect` 解析出不可变的 `sha256:...` 镜像 ID 并写入 `manifest.json`。后续续跑或跨机调度均严格核对该 ID。通常在软件 Profile 中设置镜像即可。

### 容器常用参数

在软件 Profile 或项目顶层可配置以下容器参数；需要静态单题覆盖时使用 `tasks.entries.<id>` 中的相同字段。设备探针与任务执行共用实际解析后的设置：

| 参数 | 说明 |
| --- | --- |
| `mounts` | 只读挂载列表，例如 `{source: /path/to/models, target: /models}`。`source` 为执行机路径，`target` 为容器内只读路径 |
| `shm_size` | 共享内存大小（如 `16g`），适合 PyTorch / 分布式训练 |
| `pids_limit` | 容器进程数上限 |
| `tmpfs_exec` | 临时目录是否允许执行权限 |
| `init_shell` | 启动探针或命令前执行的环境初始化脚本，例如 `". /path/to/setup-env.sh"`（请换成镜像中的实际脚本路径；要求镜像含 `/bin/bash`，且脚本退出码为 0） |
| `env` | 注入容器的静态环境变量字典 |

### 网络隔离模式

- `none`：完全离线，适合不调用模型的纯本地脚本任务；验收容器默认关闭网络。
- `relay`：容器内无法直连公网，仅通过受控模型中继通道访问模型网关，并由宿主完成请求级计量（检测到模型计量时自动启用）。

网络模式由实际计量设置推导，不需要手写网络配置。旧归档中的 `codex` 通道继续兼容。

> 在 Linux Docker 宿主上支持本机模型中继；如果发起端是 Windows / macOS，可通过 `ssh://` 连接 Linux Docker 执行机来运行容器与中继。

---

## 二、多机 SSH 与连接认证

在软件 Profile 或项目 YAML 中列出所有参与自动调度的执行机。以下均为示例，请替换为自己的 SSH 别名、用户名和执行机地址；`example.com` 是文档示例域名：

```yaml
machines: [local, "ssh://example-worker", "ssh://example-user@worker.example.com:2222"]
image: eval-training:v1
```

- `local` 代表发起命令的本机；只跑远端机器时可省略 `local`。
- `ssh://example-worker` 会自动读取本机 `~/.ssh/config` 中的别名、用户名、端口与跳板机（ProxyJump）配置。
- 优先使用密钥和 `ssh-agent`。遇到密码登录的机器时，SSH 会在交互终端提示输入密码，并在本次运行中复用已认证连接，密码不会写入 YAML、命令行或归档，且始终校验主机密钥。
- **Windows 客户端提示**：若 Windows 原生 OpenSSH 无法复用连接且需要密码登录（含经跳板机），安装可选 SSH 依赖即可启用内置复用会话：
  ```sh
  python -m pip install -e ".[ssh]"
  ```

---

## 三、动态分卡与调度策略

### 配置示例

```yaml
machines: [local, "ssh://example-worker"]
image: eval-training:v1
defaults:
  cards: 2
  timeout_seconds: 3600
  verifier_timeout_seconds: 3000
resource_wait_seconds: 300
```

单题需要不同卡数时，在该题目录下放 `task.yaml` 覆盖，例如 `cards: 8`。

或直接在项目中写 `tasks.entries.<id>.cards`。若需要固定每题的镜像/机器/静态设备，不使用动态 `machines/cards`，改为在项目顶层或单题条目填写相同的 `image`、`host`、`devices`、`device_groups` 等字段。静态模式每题需要可用 Docker 镜像；不要同时配置动态卡数或多机池。

### 调度与设备隔离规则

1. **预检与探针**：执行前先用 `cap-eval check eval.yaml` 检查各机器的可达性、镜像 ID 一致性及空闲卡数。自动分卡要求 Linux Docker 执行机已安装驱动及 `npu-smi`（Ascend）或 `nvidia-smi`（NVIDIA）。镜像不一致的机器会被自动排除。
2. **一次性整组拿卡**：每轮试验会在同一台机器上一次性拿齐所需卡数，容器内只暴露分到的那几张卡，并自动注入升序排列的 `ASCEND_RT_VISIBLE_DEVICES` 或 `CUDA_VISIBLE_DEVICES`（Ascend 会通过容器内探针核对物理卡与逻辑编号映射）。
3. **大卡任务优先**：调度器优先为需要卡数最多的任务安排或预留同机整组容量；卡数相同的任务沿用 `balanced` 顺序轮换候选。未指定 `--jobs` 时，多机默认并发数等于可用机器数量。
4. **独立远端中继端口**：多机并发试验各自使用独立的远端转发端口，单条连接关闭不会影响其他正在运行的试验。
5. **用完即还**：同一轮试验的候选阶段与验收阶段共用该轮卡租约，等容器彻底清理确认后，卡会立刻归还空闲池。

### 故障处理、等待与断线恢复

- **等卡超时不扣重试**：在 `resource_wait_seconds` 内没等到合适卡组的试验不会消耗重试次数，而是记进运行目录的 `resource-wait.json`，稍后用相同命令和输出目录续跑即可。
- **只隔离真坏卡**：仅当设备探针确认硬件或驱动故障落在具体卡上时才隔离该卡；SSH 断网、缺镜像、验收报错等会按各自类型处理，不会误伤好卡。
- **断线恢复与残留容器清理**：CapEval 会把每笔卡租约对应的机器和容器名记在 `resource-leases.json` 里。万一中途断线导致容器清理状态不明，终端会列出待确认的容器；恢复原 Docker 连接后，用同一配置和 `-o <run-dir>` 续跑，框架会自动核对宿主身份并回收残留容器。在确认容器彻底退出前，框架会保守保留占用状态，防止多任务抢卡冲突。
- **跨运行可比性**：每次尝试都会记下实际执行的机器、卡号、驱动与镜像。如果两次运行换了机器或卡，`cap-eval compare` 会据此核对是否还满足正式对比条件。
