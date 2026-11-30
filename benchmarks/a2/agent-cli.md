# 在 A2 上直接运行 Agent CLI

A2 适配器从候选的 `entry` 读取可执行文件和参数。CLI 在该次试验的远程工作区启动，从标准输入收到任务提示，输出由 CapEval 归档。任务要求的 `submission.py` 由同一个 A2 验收器检查。

下面的候选配置可以放到以 `benchmarks/a2` 为配置目录的运行清单中。`artifact_ref` 应填写实际受测的版本。使用 Skill 或插件时，可以把固定版本事先放到 A2 的 `sources/` 中，再用 CLI 对应的参数加载。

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

默认使用 A2 上配置好的 CLI 认证。可以在远程启动环境中提供 API 凭据，或让 CLI 读取专用的认证目录。每轮试验都有独立的 `HOME`，凭据通过运行环境提供。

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

Anthropic 兼容中继使用启动端已配置的网关，A2 通过该次试验的临时令牌调用。Claude Code 也可以用默认的远程原生认证。

`{model}` 来自运行清单。`{a2_workspace}`、`{a2_prompt}` 和 `{a2_sources}` 可用于远程命令参数。原有 MindSpeed 和 CANN Bot 流程通过 `candidate --workflow <recipe>` 选择。

部署时，把更新后的 `scripts/a2-host.sh` 放入 A2 的 `payload/scripts/`。适配器会逐次核对本机和 A2 上的脚本摘要。
