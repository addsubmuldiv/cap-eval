#!/usr/bin/env python3
"""Prepare private answers and grade numeric results without importing submitted code."""

import argparse
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from types import SimpleNamespace


GOLDEN = Path(__file__).resolve().parent / "fixture" / "bias_relu.py"
RTOL = ATOL = 1e-3
EXIT_CODES = {"pass": 0, "fail": 1, "infra_error": 2}


def violation(code, detail):
    return {"code": code, "detail": detail}


def failed(code, detail, *, infrastructure=False):
    return {"verdict": "infra_error" if infrastructure else "fail", "rtol": RTOL, "atol": ATOL,
            "cases": [], "violations": [violation(code, detail)]}


def load_runtime(device_index):
    import torch
    import torch_npu  # noqa: F401
    from triton.runtime import driver
    from triton.compiler.compiler import CompiledKernel  # noqa: F401
    from triton.runtime.jit import JITFunction  # noqa: F401

    if os.environ.get("TRITON_INTERPRET") == "1":
        raise RuntimeError("Hardware verification requires a compiled Triton kernel")
    if sys.byteorder != "little":
        raise RuntimeError("A2 tensor transfer requires a little-endian runtime")
    device = torch.device("npu", device_index)
    # A busy device can appear unavailable. Let the driver report the reason to the controller.
    torch.npu.set_device(device)
    if driver.active.get_current_target().backend not in {"ascend", "npu"}:
        raise RuntimeError("Triton did not select the Ascend backend")
    torch.empty(1, device=device).cpu()
    torch.npu.synchronize(device)
    return SimpleNamespace(torch=torch, device=device)


def prepare_inputs(inputs, expected, device_index):
    runtime = load_runtime(device_index)
    spec = importlib.util.spec_from_file_location("_capeval_a2_golden", GOLDEN)
    golden = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(golden)
    specs = golden.case_specs()
    if not specs:
        raise ValueError("Golden fixture has no test cases")
    with runtime.torch.no_grad():
        for index, case in enumerate(specs):
            tensors = golden.make_inputs(*case["shape"], case["seed"] + 104729)
            for name, tensor in zip(("x", "bias"), tensors, strict=True):
                (inputs / f"{index:04d}-{name}.f16").write_bytes(tensor.contiguous().numpy().tobytes())
            answer = golden.Model()(*tensors)
            (expected / f"{index:04d}.f16").write_bytes(answer.contiguous().numpy().tobytes())
    (inputs / "cases.json").write_text(json.dumps([case["shape"] for case in specs]), encoding="utf-8")
    (expected / "cases.json").write_text(json.dumps({"device": str(runtime.device), "cases": specs}), encoding="utf-8")


def bounded_file(path, limit, *, exact=False):
    # A worker controls directory entries, including links and named pipes. Worker containers are gone at read time.
    mode = path.lstat().st_mode
    if not stat.S_ISREG(mode) or path.is_symlink():
        raise ValueError(f"{path.name} must be a regular file")
    info = path.stat()
    if info.st_size > limit or (exact and info.st_size != limit):
        raise ValueError(f"{path.name} has an invalid byte length")
    with path.open("rb") as source:
        data = source.read(limit + 1)
    if len(data) != info.st_size:
        raise ValueError(f"{path.name} changed during verification")
    return data


def compare_tensor(runtime, output, expected, result):
    torch = runtime.torch
    errors = (output.float() - expected.float()).abs()
    if not torch.isfinite(output).all().item():
        result["violations"].append(violation("nonfinite_output", "Output contains NaN or Inf"))
        return
    close = torch.isclose(output.float(), expected.float(), rtol=RTOL, atol=ATOL)
    result["max_abs_error"] = errors.max().item()
    result["tail_max_abs_error"] = max(errors[-1, :].max().item(), errors[:, -1].max().item())
    result["mismatched_elements"] = (~close).sum().item()
    if result["mismatched_elements"]:
        result["violations"].append(violation("accuracy", f"{result['mismatched_elements']} values exceed tolerance"))
    if not (close[-1, :].all() and close[:, -1].all()):
        result["violations"].append(violation("tail_accuracy", "Last row or last column exceeds tolerance"))


def score_case(torch, case, device, stem, expected, outputs):
    shape = case["shape"]
    result = {"id": case["id"], "shape": shape, "verdict": "fail", "max_abs_error": None,
              "tail_max_abs_error": None, "mismatched_elements": None, "triton_launches": [], "violations": []}
    violations = result["violations"]
    try:
        metadata = json.loads(bounded_file(outputs / f"{stem}.json", 32768))
        if not isinstance(metadata, dict):
            raise ValueError("Worker metadata must be an object")
        issues = metadata.get("violations")
        if not isinstance(issues, list) or len(issues) > 64 or any(
            not isinstance(issue, dict) or any(not isinstance(issue.get(k), str) or len(issue[k]) > 2048
                                               for k in ("code", "detail")) for issue in issues
        ):
            raise ValueError("Malformed execution diagnostics")
        violations.extend(violation(issue["code"], issue["detail"]) for issue in issues)
        launches = metadata.get("triton_launches")
        if not isinstance(launches, list) or len(launches) > 256 or any(
                not isinstance(name, str) or not name or len(name) > 512 for name in launches):
            raise ValueError("Malformed Triton launch observations")
        result["triton_launches"] = launches
        if not launches:
            violations.append(violation("triton_launch_missing", "No compiled Triton launch was observed"))
        dims = metadata.get("shape")
        if not isinstance(dims, list) or any(type(n) is not int for n in dims) or dims != shape:
            violations.append(violation("output_shape", f"Expected shape {shape}"))
        if metadata.get("dtype") != "torch.float16":
            violations.append(violation("output_dtype", "Expected float16"))
        if metadata.get("device") != device:
            violations.append(violation("output_device", f"Expected {device}"))
        count = shape[0] * shape[1] * 2
        actual = bounded_file(outputs / f"{stem}.f16", count, exact=True)
    except (ValueError, OSError, RecursionError) as exc:
        violations.append(violation("invalid_worker_output", str(exc)[:1024]))
        return result
    answer = bounded_file(expected / f"{stem}.f16", count, exact=True)
    tensors = [torch.frombuffer(bytearray(raw), dtype=torch.float16).reshape(shape) for raw in (actual, answer)]
    compare_tensor(SimpleNamespace(torch=torch), *tensors, result)
    if not violations:
        result["verdict"] = "pass"
    return result


def grade(expected, outputs, worker_code):
    import torch
    config = json.loads((expected / "cases.json").read_text(encoding="utf-8"))
    cases = [score_case(torch, spec, config["device"], f"{i:04d}", expected, outputs)
             for i, spec in enumerate(config["cases"])]
    issues = [violation("submission_exit", f"Submission worker exited with code {worker_code}")] if worker_code else []
    result = {"verdict": "fail", "device": config["device"], "rtol": RTOL, "atol": ATOL,
              "evidence_trust": "mixed", "numeric_evidence_source": "independent_grader",
              "launch_evidence_source": "submission_worker", "device_dtype_evidence_source": "submission_worker",
              "cases": cases, "violations": issues}
    if cases and not issues and all(case["verdict"] == "pass" for case in cases):
        result.update(verdict="pass", metrics={"max_abs_error": max(case["max_abs_error"] for case in cases),
                                               "verified_cases": len(cases)})
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--prepare", action="store_true")
    mode.add_argument("--grade", action="store_true")
    mode.add_argument("--submission", type=Path)
    parser.add_argument("--inputs", type=Path)
    parser.add_argument("--expected", type=Path)
    parser.add_argument("--outputs", type=Path)
    parser.add_argument("--worker-code", type=int, default=0)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--image", default=os.environ.get("CAP_EVAL_A2_IMAGE"))
    parser.add_argument("--root", type=Path, default=os.environ.get("CAP_EVAL_A2_ROOT"))
    args = parser.parse_args(argv)
    try:
        if args.prepare:
            prepare_inputs(args.inputs, args.expected, args.device)
            return 0
        if args.grade:
            result = grade(args.expected, args.outputs, args.worker_code)
        elif args.image and args.root:
            script = Path(__file__).resolve().parents[2] / "scripts/a2_container.py"
            args.output.parent.mkdir(parents=True, exist_ok=True)
            run = subprocess.run([sys.executable, "-I", script, "standalone-verify", args.root, str(args.device),
                                  args.image, args.submission.absolute(), args.output.absolute()], check=False)
            if run.returncode in EXIT_CODES.values() and args.output.is_file():
                return run.returncode
            result = failed("verifier_error", f"The isolated A2 verifier exited with code {run.returncode}",
                            infrastructure=True)
        elif args.submission.is_symlink() or not args.submission.is_file():
            result = failed("missing_submission", "No regular submission.py was provided")
        else:
            result = failed("verifier_error", "Set CAP_EVAL_A2_ROOT and CAP_EVAL_A2_IMAGE for isolated verification",
                            infrastructure=True)
    except Exception as exc:
        result = failed("verifier_error", f"{type(exc).__name__}: {exc}", infrastructure=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return EXIT_CODES[result["verdict"]]


if __name__ == "__main__":
    raise SystemExit(main())
