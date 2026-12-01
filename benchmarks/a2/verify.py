#!/usr/bin/env python3
"""Check a BiasReLU submission against the trusted golden on an Ascend device."""

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import importlib.util
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch


GOLDEN = Path(__file__).resolve().parent / "fixture" / "bias_relu.py"
RTOL = ATOL = 1e-3
ALLOWED_TORCH_OPERATIONS = {
    "aten::alias", "aten::as_strided", "aten::detach", "aten::empty", "aten::empty_like",
    "aten::empty_strided", "aten::new_empty", "aten::new_empty_strided", "aten::permute",
    "aten::reshape", "aten::select", "aten::slice", "aten::squeeze", "aten::t",
    "aten::transpose", "aten::unsqueeze", "aten::view", "aten::_unsafe_view",
}
EXIT_CODES = {"pass": 0, "fail": 1, "infra_error": 2}


@dataclass(frozen=True)
class Runtime:
    torch: object
    device: object
    jit_type: type
    compiled_type: type


def load_runtime(device_index):
    import torch
    import torch_npu  # noqa: F401  # Registers PyTorch's NPU backend.
    from triton.compiler.compiler import CompiledKernel
    from triton.runtime import driver
    from triton.runtime.jit import JITFunction

    if os.environ.get("TRITON_INTERPRET") == "1":
        raise RuntimeError("TRITON_INTERPRET must be disabled for hardware verification")
    if not torch.npu.is_available():
        raise RuntimeError("PyTorch cannot access an NPU")
    device = torch.device("npu", device_index)
    torch.npu.set_device(device)
    target = driver.active.get_current_target()
    if target.backend not in {"ascend", "npu"}:
        raise RuntimeError(f"Triton selected unexpected backend {target.backend!r}")
    torch.empty(1, device=device).cpu()
    torch.npu.synchronize(device)
    return Runtime(torch, device, JITFunction, CompiledKernel)


def import_file(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot import {path.name} as Python")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_entrypoint(path):
    module = import_file("_cap_eval_submission", path)
    model_class = getattr(module, "ModelNew", None)
    if callable(model_class):
        entrypoint = model_class()
    else:
        entrypoint = getattr(module, "bias_relu", None)
    if not callable(entrypoint):
        raise TypeError("submission must define callable ModelNew() or bias_relu(x, bias)")
    return entrypoint


@contextmanager
def record_triton_launches(jit_type, compiled_type):
    launches = []
    original_run = jit_type.run

    def audited_run(kernel, *args, grid, warmup, **kwargs):
        resolved_grid = grid

        def resolve_grid(meta):
            nonlocal resolved_grid
            resolved_grid = grid(meta)
            return resolved_grid

        kernel_result = original_run(
            kernel, *args, grid=resolve_grid if callable(grid) else grid, warmup=warmup, **kwargs
        )
        if (
            not warmup
            and isinstance(kernel_result, compiled_type)
            and isinstance(resolved_grid, (list, tuple))
            and resolved_grid
            and all(dimension > 0 for dimension in resolved_grid)
        ):
            launches.append(str(kernel_result.name))
        return kernel_result

    with patch.object(jit_type, "run", audited_run):
        yield launches


def forbid_torch_compute(violations):
    from torch.utils._python_dispatch import TorchDispatchMode

    class AllocationAndMetadataOnly(TorchDispatchMode):
        def __torch_dispatch__(self, func, types, args=(), kwargs=None):
            if func._schema.name not in ALLOWED_TORCH_OPERATIONS:
                violations.append(violation("torch_compute", str(func)))
                raise RuntimeError(f"PyTorch operation {func} cannot compute BiasReLU")
            result = func(*args, **(kwargs or {}))
            if hasattr(result, "device") and result.device.type != "npu":
                violations.append(violation("off_device_torch_operation", str(func)))
                raise RuntimeError(f"PyTorch operation {func} returned a tensor off the NPU")
            return result

    return AllocationAndMetadataOnly()


def violation(code, detail):
    return {"code": code, "detail": detail}


def describe_error(error):
    return f"{type(error).__name__}: {error}"


def compare_tensor(runtime, output, expected, result):
    torch = runtime.torch
    violations = result["violations"]
    if not isinstance(output, torch.Tensor):
        violations.append(violation("output_type", type(output).__name__))
        return
    if output.shape != expected.shape:
        violations.append(violation("output_shape", f"Expected {tuple(expected.shape)}, got {tuple(output.shape)}"))
    if output.dtype != torch.float16:
        violations.append(violation("output_dtype", f"Expected float16, got {output.dtype}"))
    if output.device != runtime.device:
        violations.append(violation("output_device", f"Expected {runtime.device}, got {output.device}"))
    if output.shape != expected.shape:
        return

    actual = output.detach().to(device="cpu", dtype=torch.float32)
    if not torch.isfinite(actual).all().item():
        violations.append(violation("nonfinite_output", "Output contains NaN or Inf"))
        return
    expected = expected.to(dtype=torch.float32)
    errors = (actual - expected).abs()
    close = torch.isclose(actual, expected, rtol=RTOL, atol=ATOL)
    result["max_abs_error"] = errors.max().item()
    result["tail_max_abs_error"] = max(errors[-1, :].max().item(), errors[:, -1].max().item())
    result["mismatched_elements"] = (~close).sum().item()
    if result["mismatched_elements"]:
        violations.append(violation("accuracy", f"{result['mismatched_elements']} values exceed tolerance"))
    if not (close[-1, :].all() and close[:, -1].all()):
        violations.append(violation("tail_accuracy", "Last row or last column exceeds tolerance"))


def check_case(runtime, golden, entrypoint, spec):
    torch = runtime.torch
    case = {
        "id": spec["id"], "shape": spec["shape"], "verdict": "fail",
        "max_abs_error": None, "tail_max_abs_error": None, "mismatched_elements": None,
        "triton_launches": [], "violations": [],
    }
    violations = case["violations"]
    # Use separate deterministic seeds from the public workflow inputs.
    inputs_cpu = golden.make_inputs(*spec["shape"], spec["seed"] + 104729)
    expected = golden.Model()(*inputs_cpu)
    inputs = [tensor.to(runtime.device) for tensor in inputs_cpu]
    torch.npu.synchronize(runtime.device)
    try:
        with record_triton_launches(runtime.jit_type, runtime.compiled_type) as launched:
            case["triton_launches"] = launched
            with forbid_torch_compute(violations):
                output = entrypoint(*inputs)
        torch.npu.synchronize(runtime.device)
        compare_tensor(runtime, output, expected, case)
    except (Exception, SystemExit) as error:
        violations.append(violation("submission_execution", describe_error(error)))
    if not case["triton_launches"]:
        violations.append(violation("triton_launch_missing", "No compiled Triton kernel ran on a nonempty grid"))
    case["verdict"] = "pass" if not violations else "fail"
    return case


def verify_submission(submission, device_index):
    result = {"verdict": "fail", "rtol": RTOL, "atol": ATOL, "cases": [], "violations": []}
    violations = result["violations"]
    if not submission.is_file():
        violations.append(violation("missing_submission", "No submission.py was provided"))
        return result
    try:
        runtime = load_runtime(device_index)
        result["device"] = str(runtime.device)
        golden = import_file("_cap_eval_golden", GOLDEN)
        specs = golden.case_specs()
        if not specs:
            raise ValueError("Golden fixture has no test cases")
        with runtime.torch.no_grad():
            try:
                entrypoint = load_entrypoint(submission)
            except (Exception, SystemExit) as error:
                violations.append(violation("submission_import", describe_error(error)))
                return result
            for spec in specs:
                result["cases"].append(check_case(runtime, golden, entrypoint, spec))
    except Exception as error:
        result["verdict"] = "infra_error"
        violations.append(violation("verifier_error", describe_error(error)))
        return result

    if all(case["verdict"] == "pass" for case in result["cases"]):
        result["verdict"] = "pass"
        result["metrics"] = {"max_abs_error": max(case["max_abs_error"] for case in result["cases"]),
                             "verified_cases": len(result["cases"])}
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--submission", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--device", default=0, type=int, help="Logical NPU index visible to the verifier")
    args = parser.parse_args(argv)
    sys.dont_write_bytecode = True
    result = verify_submission(args.submission.resolve(), args.device)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return EXIT_CODES[result["verdict"]]


if __name__ == "__main__":
    raise SystemExit(main())
