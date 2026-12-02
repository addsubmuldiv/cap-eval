"""Check the untouched trainer's observation imports, mounted dependencies and assigned NPUs."""

from datetime import timedelta
import hashlib
from importlib import metadata, util
import json
import os
from pathlib import Path
import platform
import subprocess
import sys

from weights import digest


RECEIPT_PREFIX = "CAPEVAL_FSDP_PREFLIGHT "
PACKAGES = {"torch": "torch", "torch-npu": "torch_npu", "transformers": "transformers",
            "safetensors": "safetensors", "PyYAML": "yaml", "numpy": "numpy"}
OPTIONAL_PACKAGES = {"peft": "peft", "datasets": "datasets", "accelerate": "accelerate"}


def tree_digest(root):
    """Hash the actual mounted bytes, including local edits to installed libraries."""
    if root.is_file():
        return digest(root)
    if not root.is_dir():
        raise OSError(f"Missing runtime directory: {root}")
    checksum = hashlib.sha256()
    count = 0
    physical_root = root.resolve(strict=True)

    def visit(directory, ancestors):
        nonlocal count
        for path in sorted(directory.iterdir()):
            if path.name in {".git", "__pycache__", ".pytest_cache"} or path.suffix in {".pyc", ".pyo"}:
                continue
            if path.is_dir():
                physical = path.resolve(strict=True)
                if physical in ancestors or not physical.is_relative_to(physical_root):
                    raise OSError(f"Runtime directory link leaves its tree or forms a cycle: {path}")
                visit(path, ancestors | {physical})
                continue
            if not path.is_file():
                raise OSError(f"Missing runtime file: {path}")
            checksum.update(path.relative_to(root).as_posix().encode() + b"\0")
            checksum.update(bytes([bool(path.stat().st_mode & 0o111)]))
            checksum.update(bytes.fromhex(digest(path)))
            count += 1
    visit(root, {physical_root})
    if not count:
        raise OSError(f"Empty runtime directory: {root}")
    return checksum.hexdigest()


def training_identity(turbo):
    packages = dict(PACKAGES)
    packages.update((name, module) for name, module in OPTIONAL_PACKAGES.items() if util.find_spec(module))
    measured = {}
    for name, module in packages.items():
        spec = util.find_spec(module)
        if spec is None or not spec.origin:
            raise ImportError(f"Cannot locate the training dependency {name}")
        entry = Path(spec.origin)
        target = entry.parent if spec.submodule_search_locations is not None else entry
        measured[name] = {"version": metadata.version(name), "sha256": tree_digest(target)}
        wheel_libs = target.with_name(module + ".libs")
        if wheel_libs.is_dir():
            measured[name]["shared_libraries_sha256"] = tree_digest(wheel_libs)
    return {"training_python_version": platform.python_version(), "training_python_sha256": digest(Path(sys.executable)),
            "training_dependencies": measured, "fsdp_turbo_sha256": tree_digest(turbo)}


def main():
    # Import the very same observer used for delivery, with an unmodified FSDPTraining checkout.
    import observe
    import torch_npu  # Registers the NPU backend.

    observe.load_runtime()
    torch = observe.torch
    rank = int(os.environ["LOCAL_RANK"])
    world_size = int(os.environ["WORLD_SIZE"])
    if not torch.npu.is_available() or torch.npu.device_count() != world_size:
        raise RuntimeError(f"Expected {world_size} visible NPU devices")
    torch.npu.set_device(rank)
    torch.distributed.init_process_group("hccl", timeout=timedelta(seconds=120))
    try:
        value = torch.ones(1, device=f"npu:{rank}")
        torch.distributed.all_reduce(value)
        torch.npu.synchronize()
        if value.item() != world_size:
            raise RuntimeError("Allocated NPUs did not complete the HCCL readiness check")
    finally:
        torch.distributed.destroy_process_group()
    if rank == 0:
        identity = training_identity(Path(sys.argv[1]))
        codex = Path(sys.argv[2])
        identity["codex_version"] = subprocess.check_output([str(codex), "--version"], text=True, timeout=30).strip()
        subprocess.run([str(codex), "-c", 'web_search="disabled"', "features", "list"],
                       check=True, stdout=subprocess.DEVNULL, timeout=30)
        identity["codex_sha256"] = digest(codex)
        identity["codex_runtime_sha256"] = tree_digest(Path(sys.argv[3]))
        identity["cann_install_info_sha256"] = digest(Path("/etc/ascend_install.info"))
        identity["npu_models"] = [torch.npu.get_device_name(i) for i in range(world_size)]
        print(RECEIPT_PREFIX + json.dumps(identity, allow_nan=False), flush=True)


if __name__ == "__main__":
    main()
