# 可运行示例

## Python Workflow

在仓库根目录运行。两个候选都写出结果，独立验收脚本会判一组通过、一组失败。这个示例使用本机 Python。

```sh
python -m pip install -e .
cap-eval run examples/workflow/eval.yaml -o runs/example-workflow
```

查看 `runs/example-workflow/report.md` 和 `report.json`。

## BenchFlow

在装有 Docker 和 BenchFlow 的 Linux 环境运行。订单汇总题用 `oracle` 和 `nop` 演示 BenchFlow 自带的候选和验收。

```sh
cap-eval run examples/benchflow/eval.yaml -o runs/example-benchflow
```
