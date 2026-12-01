"""Execute the submitted module inside the offline A2 worker container."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import importlib.util
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch


ALLOWED_TORCH_OPERATIONS = {
    "aten::alias", "aten::as_strided", "aten::detach", "aten::empty", "aten::empty_like",
    "aten::empty_strided", "aten::new_empty", "aten::new_empty_strided", "aten::permute",
    "aten::reshape", "aten::select", "aten::slice", "aten::squeeze", "aten::t",
    "aten::transpose", "aten::unsqueeze", "aten::view", "aten::_unsafe_view",
}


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


def read_input(torch, path, shape):
    raw = bytearray(path.read_bytes())
    return torch.frombuffer(raw, dtype=torch.float16).reshape(shape)


def execute(submission, inputs, outputs, device_index=0):
    if sys.byteorder != "little":
        raise RuntimeError("A2 tensor transfer requires a little-endian runtime")
    runtime = load_runtime(device_index)
    torch = runtime.torch
    specs = json.loads((inputs / "cases.json").read_text(encoding="utf-8"))
    try:
        entry = load_entrypoint(submission)
    except (Exception, SystemExit) as error:
        entry = None
        import_error = describe_error(error)[:1024]
    for index, shape in enumerate(specs):
        stem = f"{index:04d}"
        metadata = {"shape": None, "dtype": None, "device": None, "triton_launches": [], "violations": []}
        violations = metadata["violations"]
        try:
            if entry is None:
                violations.append(violation("submission_import", import_error))
            else:
                tensors = [read_input(torch, inputs / f"{stem}-{name}.f16", dims).to(runtime.device)
                           for name, dims in (("x", shape), ("bias", [shape[1]]))]
                torch.npu.synchronize(runtime.device)
                with torch.no_grad(), record_triton_launches(runtime.jit_type, runtime.compiled_type) as launches:
                    metadata["triton_launches"] = launches
                    with forbid_torch_compute(violations):
                        output = entry(*tensors)
                torch.npu.synchronize(runtime.device)
                if not isinstance(output, torch.Tensor):
                    violations.append(violation("output_type", type(output).__name__))
                else:
                    metadata.update(shape=list(output.shape), dtype=str(output.dtype), device=str(output.device))
                    if list(output.shape) == shape and output.dtype == torch.float16 and output.device == runtime.device:
                        (outputs / f"{stem}.f16").write_bytes(output.detach().cpu().contiguous().numpy().tobytes())
        except (Exception, SystemExit) as error:
            violations.append(violation("submission_execution", describe_error(error)[:1024]))
        (outputs / f"{stem}.json").write_text(json.dumps(metadata, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--submission", type=Path, required=True)
    parser.add_argument("--inputs", type=Path, required=True)
    parser.add_argument("--outputs", type=Path, required=True)
    parser.add_argument("--device", type=int, default=0)
    args = parser.parse_args()
    execute(args.submission, args.inputs, args.outputs, args.device)
