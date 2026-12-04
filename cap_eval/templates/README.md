# CapEval 项目模板

选一套模板复制到新的评测目录（或者用 `cap-eval init my-eval --template <名称>`）。模板是可运行的示例，不是固定评测内容。

| 模板 | 适用场景 | 需要修改 |
| --- | --- | --- |
| [agent](agent/eval.yaml) | 文档、代码、复杂交付物 | 题目、rubric、候选 |
| [script](script/eval.yaml) | 单元测试、数值正确性、程序输出 | 题目、verify.py、候选 |
| [hybrid](hybrid/eval.yaml) | 既有客观测试又需要语义审查 | 题目、verify.py、rubric、候选 |
| [manual](manual/eval.yaml) | 人工验收 | 题目、候选，运行后人工判定 |

四套模板默认采用原生 Codex，只有一个可运行的 baseline，避免用户未准备好第二个候选就报错或重复消耗模型。取消 improved 的注释，填写真实 Skill 或 Workflow 路径即可做对照。

1. 编辑 `tasks/hello.md` 或新增 `tasks/<id>.md`。替换示例题时也要替换对应验收标准。
2. 编辑 `rubric.md`（如有）：列出必须达到的条件和所需证据；或修改 `verify.py`（如有），用已知正确和错误交付物分别验证。
3. 编辑 `eval.yaml`：选择候选、模型；必要时配置超时、重复次数和环境预设。
4. 执行 `cap-eval check my-eval`，确认题数、候选数和运行预算；再运行 `cap-eval run my-eval -o runs/my-eval`。

复杂任务参考仓库真实案例 [FSDPTraining](../../benchmarks/fsdp-onboarding/README.md)，不要把通用模板中的本地验收等同于隔离容器内的 NPU 独立复跑。
