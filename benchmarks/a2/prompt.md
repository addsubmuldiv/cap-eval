请用 Triton-Ascend 在当前可见的昇腾 A2 NPU 上实现并验证一个 FP16 BiasReLU 算子。输入是连续的 `x[M, N]` 和 `bias[N]`，沿列广播 bias，输出 `max(x + bias, 0)`，形状为 `[M, N]`，dtype 为 FP16，留在输入所在的 NPU 上。实现需要支持任意正整数 M、N，包括不对齐的尾部和单元素输入。算子计算须由实际运行的 Triton JIT kernel 完成。Python 包装层可用 PyTorch 分配张量和读取张量元数据。

标准 PyTorch 标杆在 `reference/bias_relu.py`，同目录的 `bias_relu.json` 列出了测试形状。标杆以 CPU FP32 计算，再转回 FP16。用这些用例验证精度，`rtol` 和 `atol` 均为 `1e-3`。已确认采用这两个原始标杆文件及其中的全部用例，可以直接继续运行工作流。

当前 Linux 环境已经可以直接编译和实测，授权范围为本任务和当前可见的 NPU。请记录相对 PyTorch NPU `relu(x + bias)` 的加速比（speedup），沿用工作流的默认优化目标。该性能记录供参考，验收以精度和交付要求为准。

请完成已安装工作流的开发和验证流程，保留它的代码和报告，并将最终实现原样保存一份到项目根目录的 `submission.py`。实现须是单个自包含的 Python 文件，提供 `ModelNew()`，实例能通过 `model(x, bias)` 调用，或直接提供 `bias_relu(x, bias)`。运行时依赖限于当前环境中的 Python、PyTorch、torch_npu 和 Triton-Ascend，导入文件时应避免执行测试或启动计时。
