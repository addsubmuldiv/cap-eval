# 在 A2 上直接运行 Agent CLI

A2 适配器从候选的 `entry` 读取可执行文件和参数。CLI 在该次试验的远程工作区启动，从标准输入收到任务提示，输出由 CapEval 归档。任务要求的 `submission.py` 由同一个 A2 验收器检查。

下面的候选配置可以放到以 `benchmarks/a2` 为配置目录的运行清单中。`artifact_ref` 填实际受测的版本。适配器默认启动 Docker 容器。将 A2 主机上已准备好的镜像完整 ID 写入启动端的 `CAP_EVAL_A2_IMAGE`。原生 CLI 在镜像或已部署的工具目录中运行，两个内置工作流按清单中的 Git 提交提取各自所需的源码。

## Codex

```yaml
- id: codex-proposal-v2
  artifact_ref: your-codex-or-skill-version
  entry:
    - '{python}'
    - '{root}/../../scripts/a2_adapter.py'
    - candidate
    - '--'
    - codex
    - exec
    - --json
    - --skip-git-repo-check
    - --sandbox
    - workspace-write
    - --model
    - '{model}'
    - '-'
  usage:
    format: codex
```

在启动端用 `CAP_EVAL_A2_CODEX_AUTH` 指定 A2 上该次评测使用的 Codex 认证文件。适配器把文件只读挂载到候选自己的 `HOME`。Codex 的网络通道只允许连接配置的 OpenAI 域名。固定的 `codex exec` 启动参数将 `web_search` 设为 `disabled`。

## Claude Code

```yaml
- id: claude-proposal-v2
  artifact_ref: your-claude-or-skill-version
  entry:
    - '{python}'
    - '{root}/../../scripts/a2_adapter.py'
    - candidate
    - --gateway
    - anthropic-relay
    - '--'
    - claude
    - -p
    - --output-format
    - stream-json
    - --verbose
    - --permission-mode
    - acceptEdits
    - --model
    - '{model}'
  usage:
    format: claude-code
```

Anthropic 兼容中继使用启动端已配置的网关，A2 通过该次试验的临时令牌调用。适配器对原生 Claude Code 和两个 Claude 工作流关闭 `WebSearch` 和 `WebFetch`。自定义可执行文件内部如何调用模型，在隔离记录中标为未核实。

`{model}` 来自运行清单。远程命令可通过 `{a2_workspace}` 和 `{a2_prompt}` 引用本轮工作区和任务提示。MindSpeed 和 CANN Bot 使用 `candidate --workflow <recipe>`。只有显式指定 `--sandbox host` 才会在 A2 宿主运行候选，宿主诊断模式下的 `{a2_sources}` 指向已部署的源码目录。

部署时，按仓库目录结构将 `scripts/a2-host.sh`、`scripts/a2_container.py`、`scripts/a2_runtime.py`、`cap_eval/__init__.py`、`cap_eval/sandbox/__init__.py`、`cap_eval/sandbox/sandbox_network.py` 和 `benchmarks/a2/` 同步到 A2 的 `payload/`。适配器逐次核对需要运行的文件摘要。

验收使用该次记录的镜像。准备容器生成输入和独立保存的参考答案，提交只在持有输入的离线工作容器内运行。评分容器校验每组 FP16 原始字节的长度、数值和尾部误差，并写出最终判决。启动 Triton 和使用 NPU 的观测来自工作容器的审计。宿主诊断模式的候选也需要固定镜像才能验收。

每轮的 `candidate-timing.json` 记录准备、候选执行和清理三段耗时。Docker 模式下，远程控制进程计时的范围是启动 Agent 的 `docker exec` 调用，工作流安装和容器清理分别记入另外两段。
