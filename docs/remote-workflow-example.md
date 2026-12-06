[← 返回首页](../README.md) · [配置指南](configuration.md) · [运行环境与分卡](runtime-and-scheduling.md) · [CLI 与报告](cli-and-reports.md)

# 进阶：远程 Workflow 对照与自定义 Agent 报告

## 目录

- [在 SSH 执行机上对比 Workflow 和裸 Agent](#在-ssh-执行机上对比-workflow-和裸-agent)
- [在执行机上安装和启动](#在执行机上安装和启动)
- [在本机用 Codex 出自定义报告](#在本机用-codex-出自定义报告)

---

## 在 SSH 执行机上对比 Workflow 和裸 Agent

把每道题的提示词放在 `tasks/<id>/prompt.md`，准备一个独立验收脚本 `verify.py`。下面是通用 Docker 题库的 `eval.yaml` 示例，裸 Codex 和 Workflow 写在同一个 `candidates` 列表里：

```yaml
profile: docker-linux
candidates:
  - id: onboarding
    kind: workflow
    command: ["python", "./workflows/onboard.py"]
    usage: {provider: openai, metering: openai-relay}
  - id: raw-agent
    kind: agent
reference: raw-agent
harness: codex
tasks:
  directory: ./tasks
verifier:
  kind: script
  path: ./verify.py
image: eval-runtime:local
repeats: 1
infra_retries: 0
```

使用前在 `docker-linux` Profile 中设定模型，并把示例中的 `image` 换成实际镜像。镜像需要提前在执行机上准备好，里面预装 Python、Codex CLI 和任务依赖。本例走 OpenAI API 代理，需要在启动 CapEval 的宿主机环境变量里配好 `OPENAI_API_KEY`。Workflow 可以读取框架传入的 `CAP_EVAL_MODEL`。更多细节见 [配置指南](configuration.md) 和 [运行环境、多机与动态分卡](runtime-and-scheduling.md)。

---

## 在执行机上安装和启动

`eval-worker` 是你自己的 SSH 别名。先把 CapEval 源码和题库放到执行机上，安装后到 `eval.yaml` 所在目录启动：

```sh
ssh eval-worker
cd ~/cap-eval
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .

cd ~/eval-suite
cap-eval check eval.yaml &&
  cap-eval run eval.yaml --jobs 1 -o runs/workflow-vs-raw
```

同一道题的所有候选都会经过同一份 `verify.py` 验收，候选执行和独立验收分别计时。跑完后，输出目录里会生成 `report-latest.md` 和 `report.json`。

---

## 在本机用 Codex 出自定义报告

把原始报告拉回本机。下面的命令适用于本机 Linux 或 WSL，需在本机登录 Codex CLI，并准备好 `bwrap`：

```sh
mkdir -p reports/workflow-vs-raw
cd reports/workflow-vs-raw
scp eval-worker:eval-suite/runs/workflow-vs-raw/report.json .
scp eval-worker:eval-suite/runs/workflow-vs-raw/report-latest.md .

cat > report-prompt.txt <<'PROMPT'
只输出可运行的 Python 源码，不加代码围栏。
脚本从 sys.argv[1] 读取 CapEval report.json，用标准库生成 Markdown 到 stdout。
顶层 matrix 是列表。每项含 task_id、repeat 和 results。
results 是以候选 ID 为键的字典。遍历 matrix 中每项的 results.items()，
每个候选写一行，以 candidate.get("verdict", "missing") 作为判定。候选尚未执行时仍保留这行。
列顺序为任务、轮次、候选、判定、候选耗时、独立验收耗时、输入和输出
token、框架重试次数、验收指标、最终失败原因。
timing、usage 或 metrics 缺失时视为空字典。分别读取 timing.candidate_seconds 和 timing.verifier_seconds。输入和输出 token 各自
累加 usage.by_model 的用量，保留覆盖状态。框架重试次数为 max(candidate.get("attempts", 0) - 1, 0)。
验收指标取 metrics，失败原因取该行最终判定的 reason。缺测写 —，零保留 0。
PROMPT

codex exec --skip-git-repo-check --sandbox read-only \
  --output-last-message report-renderer.py - < report-prompt.txt

bwrap --unshare-all --die-with-parent --ro-bind /usr /usr \
  --symlink usr/bin /bin --symlink usr/lib /lib --symlink usr/lib64 /lib64 \
  --dev /dev --proc /proc --tmpfs /tmp --chdir /tmp \
  --ro-bind "$PWD" /input --clearenv --setenv PATH /usr/bin \
  /usr/bin/python3 -I -S /input/report-renderer.py /input/report.json > report-codex.md
```

在 Windows 上已登录 Codex CLI 时，可在同一报告目录用 PowerShell 执行写脚本这一步，再用 WSL 执行上面的离线渲染命令：

```powershell
Get-Content .\report-prompt.txt -Raw -Encoding UTF8 |
  codex exec --skip-git-repo-check --sandbox read-only --output-last-message report-renderer.py -
```

分享 `report-codex.md` 前，对照 `report.json` 核对实际候选行、判定、耗时、用量和重试数。生成失败或数值有出入时，把错误和要修的列交给 Codex 改脚本，再重新执行。保留 `report-latest.md` 和 `report.json` 供复核。
