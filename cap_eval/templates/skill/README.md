# Skill 与裸 Agent 对比

先安装并登录 Codex 或 Claude Code，然后在项目目录执行：

```sh
cap-eval check
cap-eval run
```

本例比较词数统计 Skill 与不带 Skill 的同一原生 Agent（默认 ID 为 `raw-agent`）。将 `eval.yaml` 中 Skill 候选的 `path` 改为你已有的 Skill 目录或 SKILL.md（支持绝对路径、相对路径和用户主目录路径），不需要复制文件。根据业务修改 `tasks/` 和 `verify.py`；也可以加入 `kind: workflow` 的候选，填写原有启动命令。

模型、凭证和运行环境自动继承软件默认 Profile；如需固定本机 CLI 和订阅，可选择 `cap-eval config use local-codex` 或 `local-claude`。若终端找不到 `cap-eval`，在已安装的 Python 环境使用 `python -m cap_eval`。

本机模式仅用于可信项目，不是容器级隔离。严格评测请选择 Linux Docker 和宿主 API 中继。示例使用确定性脚本验收，也可改用 Agent 验收。运行结束后打开 `report-latest.md`，查看通过题数、Token 与候选耗时；未知用量不会当作零。
