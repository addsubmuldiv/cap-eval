[← 返回首页](../README.md) · [全局 Profile](software-profiles.md) · [参数参考](parameters.md) · [用量与计价](usage-and-pricing.md)

# 运行环境、多机与动态分卡

CapEval 会根据你的配置自动选择合适的运行方式——你可以在笔记本上零依赖快速试跑，也可以无缝切换到单机 Docker 隔离、SSH 多机分卡调度，乃至多节点分布式训练，而**不用改写题库和候选逻辑**。

```mermaid
flowchart LR
    L1["1. 本机进程 (无 image)"] -->|"加 image"| L2["2. 单机 Docker (只读验收 + 代理计量)"]
    L2 -->|"加 machines / cards"| L3["3. SSH 多机自动分卡 (GPU / NPU 资源池)"]
    L3 -->|"加 multinode / distributed"| L4["4. 多机分布式训练 (capeval-job 协同)"]
```

## 目录

- [三种运行模式一览](#三种运行模式一览)
- [一、Docker 容器环境准备](#一docker-容器环境准备)
  - [镜像版本锁定](#镜像版本锁定)
  - [容器常用参数](#容器常用参数)
  - [候选联网与模型代理](#候选联网与模型代理)
- [二、多机 SSH 与连接认证](#二多机-ssh-与连接认证)
- [三、自动分卡与调度策略](#三自动分卡与调度策略)
  - [配置示例](#配置示例)
  - [调度与设备隔离规则](#调度与设备隔离规则)
  - [故障处理、等待与断线恢复](#故障处理等待与断线恢复)
  - [SSH 多机训练](#ssh-多机训练)
  - [单机模拟多节点试次](#单机模拟多节点试次)

---

## 三种运行模式一览

| 模式 | 触发条件 | 隔离程度 | 适用场景 |
| --- | --- | --- | --- |
| **本机进程** | 未配置 `image`，仅 `local` | 独立工作区与临时 `HOME`，仍可访问本机文件系统 | 本地快速调试、轻量 Workflow 试跑 |
| **单机 Docker** | 配置了 `image`，仅 `local` | 候选可联网，验收在独立容器中只读检查 | 正式单机评测、独立验收 Agent、私有验收材料 |
| **多机 / 自动分卡** | 配置了远程 `ssh://` 机器或任务 `cards > 0` | 跨机 Docker 隔离 + 卡组独占分配 + 独立远端代理端口 | GPU / Ascend NPU 训练与适配任务、多机并发 |

---

## 一、Docker 容器环境准备

### 镜像版本锁定

`image` 可直接写常规标签（如 `eval-training:v1`）或完整镜像 ID。准备阶段 CapEval 在执行机上通过 `docker image inspect` 解析出不可变的 `sha256:...` 镜像 ID 并写入 `manifest.json`。后续续跑或跨机调度均严格核对该 ID。通常在全局 Profile 中设置镜像即可。

### 容器常用参数

在全局 Profile 或项目顶层可配置以下容器参数；需要单题覆盖时使用 `tasks.entries.<id>` 中的相同字段：

| 参数 | 说明 |
| --- | --- |
| `mounts` | 只读挂载列表，例如 `{source: /path/to/models, target: /models}`。`source` 为执行机路径，`target` 为容器内只读路径 |
| `shm_size` | 共享内存大小（如 `16g`），适合 PyTorch / 分布式训练 |
| `pids_limit` | 容器进程数上限 |
| `tmpfs_exec` | 临时目录是否允许执行权限 |
| `init_shell` | 启动探针或命令前执行的环境初始化脚本，例如 `". /path/to/setup-env.sh"`（需镜像含 `/bin/bash`，且脚本退出码为 0） |
| `env` | 注入容器的静态环境变量字典 |

### 候选联网与模型代理

本机进程和 Docker 候选都可以联网查资料。Docker 候选使用标准桥接网络，CapEval 也允许候选调用模型提供的搜索工具。具体能访问哪些站点以及能用哪些搜索工具，取决于执行机网络和模型提供方。

配置模型计量时，模型请求仍走宿主机代理，API 凭证保留在宿主机。用量与费用只统计已观察到的模型请求。验收脚本保持断网。

> 在 Linux Docker 宿主机上支持本机 API 代理；如果发起端是 Windows / macOS，可通过 `ssh://` 连接 Linux Docker 执行机来运行容器与代理。

---

## 二、多机 SSH 与连接认证

在全局 Profile 或项目 YAML 中列出所有参与自动调度的执行机（以下为示例地址，请替换为实际机器）：

```yaml
machines: [local, "ssh://example-worker", "ssh://example-user@worker.example.com:2222"]
image: eval-training:v1
```

- `local` 代表发起命令的本机；只跑远端机器时可省略 `local`。
- `ssh://example-worker` 会自动读取本机 `~/.ssh/config` 中的别名、用户名、端口与跳板机（ProxyJump）配置。
- 优先使用密钥和 `ssh-agent`。遇到密码登录的机器时，SSH 会在交互终端提示输入密码，并在本次运行中复用已认证连接，密码不会写入 YAML、命令行或归档，且始终校验主机密钥。
- 网页预检使用已有 SSH 密钥或对相应训练机已保存的密码。需要手动输入 SSH 密码时，用终端运行预检。
- 远端临时目录默认按 SSH 用户的 UID 分开，路径为 `/tmp/cap-eval-remote-<uid>`。静态 SSH 运行可以指定 `remote_root`。转发端口默认按试次分配，手动指定固定 `relay_port` 时，并发试次需要用各自的端口。
- **Windows 客户端提示**：若 Windows 原生 OpenSSH 无法复用连接且需要密码登录（含经跳板机），安装可选 SSH 依赖即可启用内置复用会话：
  ```sh
  python -m pip install -e ".[ssh]"
  ```

---

## 三、自动分卡与调度策略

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

单题需要不同卡数时，在该题目录下放 `task.yaml` 覆盖，例如 `cards: 8`，或直接在项目中写 `tasks.entries.<id>.cards`。

若需要固定每题的镜像、机器或静态设备，请不要配置动态 `machines`/`cards`，改为在项目顶层或单题条目填写 `image`、`host`、`devices`、`device_groups` 等静态字段。

### 调度与设备隔离规则

1. **预检与探针**：执行前先用 `cap-eval check eval.yaml` 检查各机器的可达性、镜像 ID 一致性及空闲卡数。自动分卡要求 Linux Docker 执行机已安装驱动及 `npu-smi`（Ascend）或 `nvidia-smi`（NVIDIA）。镜像不一致的机器会被自动排除。
   原生 Codex 候选默认使用 CapEval 创建的 Docker 容器隔离。预检在同一镜像里按所选模式执行一条测试命令，无需调用模型。Codex 的 shell 全程因命名空间权限错误未能启动时，试次归为环境故障。
2. **一次性整组拿卡**：每轮试验会在同一台机器上一次性拿齐所需卡数，容器内只暴露分到的那几张卡，并自动注入升序排列的 `ASCEND_RT_VISIBLE_DEVICES` 或 `CUDA_VISIBLE_DEVICES`（Ascend 会通过容器内探针核对物理卡与逻辑编号映射）。
3. **大卡任务优先**：调度器优先为需要卡数最多的任务安排同机整组容量；卡数相同的任务沿用 `balanced` 顺序轮换候选。未指定 `--jobs` 时，多机默认并发数等于可用机器数量。
4. **独立远端代理端口**：多机并发试验各自使用独立的远端转发端口，单条连接关闭不会影响其他正在运行的试验。
5. **用完即还**：同一轮试验的候选阶段与验收阶段共用该轮分到的卡，等容器彻底清理确认后，卡会立刻归还空闲池。

### 故障处理、等待与断线恢复

- **等卡超时不扣重试**：在 `resource_wait_seconds` 内没等到合适卡组的试验不会消耗重试次数，而是记进运行目录的 `resource-wait.json`，稍后用相同命令和输出目录续跑即可。
- **只隔离真坏卡**：仅当设备探针确认硬件或驱动故障落在具体卡上时才隔离该卡；SSH 断网、缺镜像、验收报错等会按各自类型处理，不会误伤好卡。
- **租约释放**：设备租约是在宿主机上为当前试次保留一组设备的记录。Docker 明确拒绝创建且没有生成容器时，会释放对应占用。容器创建或清理状态未知时，保留占用以防同一设备分给两轮评测。
- **断线恢复**：恢复 SSH 和 Docker 连接后，用同一配置和 `-o <run-dir>` 续跑。CapEval 读取 `resource-leases.json`，核对 Docker 宿主机身份后回收对应容器和租约。
- **跨运行可比性**：每次尝试都会记下实际执行的机器、卡号、驱动与镜像。如果两次运行换了机器或卡，`cap-eval compare` 会据此核对是否还满足正式对比条件。

### SSH 多机训练

在「管理 Profile」里选择 Docker 和「SSH 多机 Docker」，填写训练镜像和训练机器。每行一台，分别填 SSH 地址和用于训练通信的 IPv4。[Profile](software-profiles.md) 可选择在 Windows 原生启动 Runner 和 Codex，也可通过 SSH 在远端 Docker 中启动评测容器，模型训练容器由 CapEval 在选中的远程执行机启动。各执行机需准备同一镜像及相应的 GPU/NPU 驱动。

每台训练机器可直接填写 SSH 地址、端口、用户名和密码。Profile 保存机器信息和密码引用，CapEval 将密码单独保存在本机凭证目录。使用密码登录时，控制端需要安装 `cap-eval[ssh]`，并预先核对 SSH 主机密钥。可用 `CAP_EVAL_SSH_KNOWN_HOSTS` 指定控制端信任的 `known_hosts` 文件。已有 SSH 配置或密钥的机器可以选择对应的登录方式。

```yaml
runtime: docker
machines: [local]
image: evaluation-agent:v1
resource_wait_seconds: 1800
multinode:
  backend: ssh-docker
  worker_image: ascend-training:v1
  rendezvous_port: 29400
  workers:
    - {ssh: "ssh://train-a", train_address: "10.20.0.11"}
    - {ssh: "ssh://train-b", train_address: "10.20.0.12"}
  mounts:
    - {source: /shared/models, target: /models, readonly: true}
  shm_size: 8g
```

在「编辑配置 → 题库与验收 → 单试次多机训练」选择「SSH 多机训练」，指定节点数、每节点卡数和卡型。等效的题目设置如下。

```yaml
distributed:
  nodes: 2
  devices_per_node: 8
  accelerator: ascend  # NVIDIA GPU 使用 nvidia
```

只需要 CPU 的分布式任务可选择「仅 CPU」，对应 `accelerator: cpu` 和 `devices_per_node: 0`。这种试次仍整组申请远端节点和通信端口，训练容器不挂载加速卡。

配置预检检查宿主机、镜像、设备类型和驱动。CapEval 整组租到卡和通信端口后，核对容器可见的设备并测试节点间的 TCP 双向连通。训练容器使用宿主网络，通信网卡和其他通信端口由集群配置提供。

NVIDIA 多机训练容器通过 GPU UUID 接入已分配的卡。宿主机有 `/dev/infiniband/rdma_cm` 或 `/dev/infiniband/uverbs*` 字符设备时，CapEval 也将这些设备及其访问组传给训练容器，以供 InfiniBand 或 RoCE 使用。镜像需自带训练所需的 RDMA 用户态库。

Workflow、Skill、裸 Agent 和脚本验收使用同一个 `capeval-job` 入口。运行时会提供 `MASTER_ADDR`、`MASTER_PORT`、`NODE_RANK` 以及 `CAP_EVAL_NODES` 和 `CAP_EVAL_DEVICES_PER_NODE`。各节点有独立的临时输出目录 `/output`，作业结束后归档节点日志并清理该目录。节点异常退出时，框架停止同一作业的其余训练容器。SSH 断开导致清理无法确认时，租约继续保留。恢复连接后用同一输出目录续跑，可核验远端 Docker 主机身份并回收旧容器和资源。

训练容器启动时，CapEval 注入下列环境变量。SSH 多机和单机模拟使用同一套变量。

| 变量 | 用途 |
| --- | --- |
| `CAP_EVAL_NODE` / `CAP_EVAL_NODE_INDEX` | 当前节点名称和从 0 开始的索引 |
| `CAP_EVAL_JOB_ID` | 当前训练作业 ID |
| `CAP_EVAL_TRAIN_ADDRESS` / `CAP_EVAL_NODE_ADDRESSES` | 当前节点地址和全体节点地址的 JSON 数组 |
| `CAP_EVAL_NODES` / `CAP_EVAL_DEVICES_PER_NODE` | 节点总数和每节点设备数 |
| `CAP_EVAL_RENDEZVOUS` | 组网使用的主节点地址和端口 |
| `CAP_EVAL_TRAINING_OUTPUT` | 当前训练容器的产物路径 `/output` |

### 单机模拟多节点试次

在同一台 Linux 或 WSL Docker 宿主机上，可以用两个训练容器验证分布式作业的启动、日志和回收。每个逻辑节点有一个独占资源位。进程通过独立的 Docker 内部网络通信，模拟器不分配物理 GPU 或 NPU。

网页上在「管理 Profile」中选择 Docker，打开「本机 Docker 多节点模拟」，填写训练容器镜像和训练节点池。候选 Agent 继续使用现有的 Docker 镜像，运行机使用 `local`。也可以直接写下面的 Profile 字段。镜像需已在本机准备好，使用相同 `workers` 名称的试次会竞争同一 Docker daemon 上的资源位。

```yaml
multinode:
  backend: local-docker
  worker_image: training-cpu:latest
  workers: [sim-a, sim-b]
```

在「编辑配置 → 题库与验收 → 单试次多机训练」选择项目 Profile 和题目，再选择「本机多节点模拟」并填写节点数。界面将修改保存到 `eval.yaml` 的 `tasks.entries`，其中「单节点」会覆盖题目文件中的多机要求，「沿用题目文件」会移除项目中的覆盖。也可以在题目的 `task.yaml` 直接声明需要两个节点和每节点一个逻辑设备。

```yaml
distributed:
  nodes: 2
  devices_per_node: 1
  accelerator: simulated
```

候选 Workflow、Skill、裸 Agent 和脚本验收均可以使用 `capeval-job env` 查看分配，或用 `capeval-job run -- python3 train.py` 提交作业。每个训练容器在 `/workspace` 读取同一份候选快照。入口脚本从 `CAP_EVAL_NODE_INDEX`、`CAP_EVAL_NODES` 和 `CAP_EVAL_RENDEZVOUS` 获取节点序号、规模和集合端点。训练输出按节点写入试次的 `distributed.log`，网页实时日志也会显示该文件。

有节点异常退出时，框架会停止同一作业的其他容器。候选和独立验收结束后归还整组资源位。中断时，原输出目录保留租约日志，续跑先清理原作业。等不到整组节点的试次保留为等待资源，等齐以后可用同一输出目录继续运行。
