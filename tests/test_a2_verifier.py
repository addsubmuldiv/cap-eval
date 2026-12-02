import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from benchmarks.a2 import submission_worker, verify


class VerifierTests(unittest.TestCase):
    def test_missing_submission_is_a_failure_without_device_setup(self):
        with tempfile.TemporaryDirectory() as directory:
            submission = Path(directory) / "submission.py"
            output = Path(directory) / "verdict.json"
            with patch.object(verify, "load_runtime") as load_runtime:
                code = verify.main(["--submission", str(submission), "--output", str(output)])
            load_runtime.assert_not_called()
            self.assertEqual(code, 1)
            result = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(result["verdict"], "fail")
            self.assertEqual(result["violations"][0]["code"], "missing_submission")

    def test_device_setup_failure_has_a_machine_readable_verdict(self):
        with tempfile.TemporaryDirectory() as directory:
            submission = Path(directory) / "submission.py"
            submission.write_text("", encoding="utf-8")
            output = Path(directory) / "verdict.json"
            with patch.object(verify, "load_runtime", side_effect=RuntimeError("device unavailable")):
                code = verify.main(["--prepare", "--inputs", directory, "--expected", directory, "--output", str(output)])
            self.assertEqual(code, 2)
            result = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(result["verdict"], "infra_error")
            self.assertIn("device unavailable", result["violations"][0]["detail"])

    def test_launch_audit_requires_compiled_launch_on_nonempty_grid(self):
        class CompiledKernel:
            name = "test_kernel"

        class JITFunction:
            def run(self, *args, grid, warmup):
                if callable(grid):
                    grid({"BLOCK": 32})
                return CompiledKernel()

        kernel = JITFunction()
        original_run = JITFunction.run
        with submission_worker.record_triton_launches(JITFunction, CompiledKernel) as launches:
            kernel.run(grid=(1,), warmup=True)
            kernel.run(grid=(0,), warmup=False)
            kernel.run(grid=lambda meta: (meta["BLOCK"] // 32,), warmup=False)
            self.assertEqual(launches, ["test_kernel"])
        self.assertIs(JITFunction.run, original_run)

    @unittest.skipUnless(importlib.util.find_spec("torch"), "PyTorch is unavailable")
    def test_tensor_comparison_records_numeric_and_tail_errors(self):
        import torch

        runtime = SimpleNamespace(torch=torch, device=torch.device("cpu"))
        expected = torch.tensor([[1.0, 2.0], [3.0, 4.0]], dtype=torch.float16)
        actual = expected.clone()
        actual[-1, -1] = 0
        result = {"violations": []}
        verify.compare_tensor(runtime, actual, expected, result)
        self.assertEqual(result["max_abs_error"], 4.0)
        self.assertEqual(result["tail_max_abs_error"], 4.0)
        self.assertEqual(result["mismatched_elements"], 1)
        self.assertEqual([item["code"] for item in result["violations"]], ["accuracy", "tail_accuracy"])

    @unittest.skipUnless(importlib.util.find_spec("torch"), "PyTorch is unavailable")
    def test_torch_compute_is_rejected_even_if_it_gives_the_correct_result(self):
        import torch

        x = torch.tensor([[-1.0, 2.0]], dtype=torch.float16)
        bias = torch.tensor([0.5, 0.5], dtype=torch.float16)
        violations = []
        with self.assertRaisesRegex(RuntimeError, "cannot compute BiasReLU"):
            with submission_worker.forbid_torch_compute(violations):
                torch.relu(x + bias)
        self.assertEqual(violations, [{"code": "torch_compute", "detail": "aten.add.Tensor"}])

    @unittest.skipUnless(importlib.util.find_spec("torch"), "PyTorch is unavailable")
    def test_grader_uses_private_answers_and_validates_fixed_width_output(self):
        import torch
        with tempfile.TemporaryDirectory() as directory:
            expected, outputs = Path(directory) / "expected", Path(directory) / "outputs"
            expected.mkdir()
            outputs.mkdir()
            (expected / "cases.json").write_text(json.dumps({"device": "npu:0", "cases": [{"id": "tail", "shape": [1, 2]}]}))
            answer = torch.tensor([[1.0, 2.0]], dtype=torch.float16).numpy().tobytes()
            (expected / "0000.f16").write_bytes(answer)
            (outputs / "0000.f16").write_bytes(answer)
            metadata = {"shape": [1, 2], "dtype": "torch.float16", "device": "npu:0",
                        "triton_launches": ["compiled_kernel"], "violations": [], "verdict": "pass"}
            (outputs / "0000.json").write_text(json.dumps(metadata))
            result = verify.grade(expected, outputs, 0)
            self.assertEqual(result["verdict"], "pass")
            self.assertEqual(result["evidence_trust"], "mixed")
            self.assertEqual(verify.grade(expected, outputs, 9)["verdict"], "fail")
            (outputs / "verdict.json").write_text('{"verdict":"pass"}')
            for payload, code in ((b"\x00" * 4, "accuracy"), (b"x", "invalid_worker_output"),
                                  (answer + b"x", "invalid_worker_output"), (b"\x00\x7e" * 2, "nonfinite_output")):
                (outputs / "0000.f16").write_bytes(payload)
                result = verify.grade(expected, outputs, 0)
                self.assertEqual(result["verdict"], "fail")
                self.assertIn(code, [v["code"] for v in result["cases"][0]["violations"]])
            (outputs / "0000.f16").write_bytes(answer)
            for key, value in (("shape", [True, 2]), ("dtype", "float32"), ("device", "cpu"), ("triton_launches", [])):
                (outputs / "0000.json").write_text(json.dumps({**metadata, key: value}))
                self.assertEqual(verify.grade(expected, outputs, 0)["verdict"], "fail")


if __name__ == "__main__":
    unittest.main()
