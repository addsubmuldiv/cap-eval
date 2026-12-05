[← 返回首页](../README.md) · [配置指南](../docs/configuration.md) · [模板指南](../cap_eval/templates/README.md)

# 可运行示例

本目录提供开箱即用的示例，帮助你快速验证 CapEval 的基本流程，并附带真实硬件评测参考案例。

## 1. Python Workflow 示例（本机直接运行）

无需 Docker 或模型 API Key，仅需本机 Python。示例包含两个候选：
- `workflow`：统计 `sample.txt` 的词数并写入 `result.txt`（验收通过）
- `baseline`：统计行数并写入 `result.txt`（验收失败）

在仓库根目录执行：

```sh
python -m pip install -e .
cap-eval run examples/workflow/eval.yaml -o runs/example-workflow
```

运行结束后查看生成的报告：
- `runs/example-workflow/report-latest.md`
- `runs/example-workflow/report.json`

相关文件：[eval.yaml](workflow/eval.yaml) · [workflow.py](workflow/workflow.py) · [verify.py](workflow/verify.py)

还可以对照 [基础示例](workflow/parameters/eval.minimal.yaml) 和 [增加参数的扩展示例](workflow/parameters/eval.extended.yaml)：二者使用完全相同的项目配置结构。

---

## 2. BenchFlow 文件任务示例（Linux + Docker）

在已安装 Docker 和 BenchFlow（例如 `0.9.3`）的 Linux 环境中运行。示例以订单汇总题 `order-totals` 演示 BenchFlow 内置的 `oracle`（标准解，通过）和 `nop`（空操作，失败）候选与原生验收器：

```sh
bench --version
cap-eval run examples/benchflow/eval.yaml -o runs/example-benchflow
```

如 `bench` 不在默认 `PATH` 中，可通过环境变量 `CAP_EVAL_BENCHFLOW_BIN` 指定其可执行路径。BenchFlow 任务包使用其自身的验收时限；普通命令任务使用 CapEval 配置中的 `verifier_timeout_seconds`。

相关文件：[eval.yaml](benchflow/eval.yaml) · [order-totals/task.md](benchflow/order-totals/task.md)

---

## 3. FSDPTraining 历史真实评测案例

[Ascend NPU 真实评测参考](fsdp-onboarding/README.md)：记录了在昇腾 A2 卡上的任务设计、历史源码提交以及回放验证结果（该历史宿主适配器需移植后才可直接运行）。
