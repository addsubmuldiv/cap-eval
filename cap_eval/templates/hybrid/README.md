# 混合验收模板（脚本 + Agent）

安装并登录 Codex 或 Claude Code，在项目目录执行 `cap-eval check`、`cap-eval run`。修改 `tasks/`、`eval.yaml`、`verify.py`（确定性检查）和 `acceptance.md`（Agent 验收标准）。框架先运行确定性检查，通过后再进行 Agent 验收。模型和凭证自动继承软件默认 Profile；运行结束后打开 `report-latest.md`。

本机开发模式仅适合可信输入。独立验收会话与工作区副本不构成严格隔离，不适用于不可信候选或隐藏测试。

## 严格 Docker 验收（可选）

在 Linux/WSL 上运行 CapEval，或配置 SSH Linux Docker 执行机。使用明确且已验证兼容的 Codex CLI 版本构建参考镜像（替换 VERSION）：

```sh
docker build --build-arg CODEX_VERSION=VERSION -t eval-review:v1 .
```

尚未创建全局配置时可执行 `cap-eval config init`，添加包含 `harness: codex`、`runtime: docker`、`credential_mode: api`、`image: eval-review:v1` 的 Profile。使用 `cap-eval config use NAME` 选中，或在 check/run 时指定 `--profile NAME`。在发起端宿主环境中设置 `OPENAI_API_KEY`，不要写入镜像或 YAML。远端执行需在目标机器准备镜像，并在 Profile 中配置实际 SSH 机器地址。内置验收预算为 600 秒，复杂任务可调整。运行前再次执行 `cap-eval check`。参考镜像配方需按任务补齐依赖。
