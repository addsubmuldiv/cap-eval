"""Measure selected runtime files and exercise the same Ascend/Triton backend as the A2 verifier."""

import hashlib
from importlib import metadata, util
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys


METHOD = "a2-selected-files-v1"
PREFIX = "CAPEVAL_A2_RUNTIME "
CHUNK = 64 * 1024
LIBRARIES = ("libascendcl", "libascend_hal", "libruntime", "libhccl", "libtorch", "libtorch_cpu",
             "libtorch_npu", "libtriton", "libc10", "libpython")
TOOLS = ("python", "node", "codex", "claude", "git")


def fingerprint(path):
    """Small files get a full SHA. Large binaries use at most five 64-KiB reads each."""
    path = Path(path)
    if not path.is_file():
        return None
    resolved = path.resolve(strict=True)
    size = resolved.stat().st_size
    with resolved.open("rb") as stream:
        if size <= 5 * CHUNK:
            field, value = "sha256", hashlib.sha256(stream.read()).hexdigest()
        else:
            hash_ = hashlib.sha256()
            for quarter in range(5):
                offset = (size - CHUNK) * quarter // 4
                stream.seek(offset)
                data = stream.read(CHUNK)
                if len(data) != CHUNK:
                    raise OSError(f"Runtime file changed while sampling: {resolved}")
                hash_.update(offset.to_bytes(8, "big"))
                hash_.update(data)
            field, value = "sample_sha256", hash_.hexdigest()
    return {"path": str(resolved), "size": size, field: value}


def identity_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False,
                                     separators=(",", ":")).encode()).hexdigest()


def identity_file(path):
    try:
        with Path(path).open("rb") as stream:
            value = stream.read(4096).strip()
    except OSError:
        return None
    return hashlib.sha256(value).hexdigest() if value else None


def host_device(device):
    # These belong to the actual host. Container hostnames and /etc/machine-id are image/namespace values.
    host = {"kernel": platform.release(), "architecture": platform.machine(),
            "hostname_sha256": hashlib.sha256(platform.node().encode()).hexdigest(),
            "machine_id_sha256": identity_file("/etc/machine-id"),
            "product_uuid_sha256": identity_file("/sys/class/dmi/id/product_uuid"),
            "boot_id_sha256": identity_file("/proc/sys/kernel/random/boot_id")}
    node = Path(f"/dev/davinci{device}")
    info = node.stat()
    if not stat.S_ISCHR(info.st_mode):
        raise OSError(f"Expected the assigned NPU character device: {node}")
    number = f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}"
    sys_device = Path("/sys/dev/char") / number / "device"
    hardware = {"physical_index": device, "device_number": number,
                "sysfs_path": str(sys_device.resolve()) if sys_device.exists() else None,
                "serial_sha256": identity_file(sys_device / "serial")}
    return host, hardware


def package_identity(name, module):
    spec = util.find_spec(module)
    package = Path(spec.origin) if spec and spec.origin else None
    try:
        dist = metadata.distribution(name)
    except metadata.PackageNotFoundError:
        dist = None
    result = {"version": dist.version if dist else None, "module": fingerprint(package) if package else None}
    if dist:
        # The installation manifest is a declaration; actual module and library bytes are measured separately.
        for entry in dist.files or ():
            path = Path(entry)
            if path.parent.name.endswith(".dist-info") and path.name == "RECORD":
                result["record"] = fingerprint(dist.locate_file(entry))
                break
    return result


def loaded_libraries():
    paths = set()
    with Path("/proc/self/maps").open(encoding="utf-8", errors="replace") as maps:
        for line in maps:
            fields = line.rstrip().split(None, 5)
            if len(fields) != 6 or not fields[5].startswith("/"):
                continue
            path = Path(fields[5])
            stem = path.name.split(".so", 1)[0]
            if ".so" in path.name and (stem in LIBRARIES or stem.startswith("libpython3.")):
                paths.add(path)
    return [fingerprint(path) for path in sorted(paths) if path.is_file()]


def tool_identity(name):
    command = shutil.which(name)
    if not command:
        return None
    entry = Path(command).resolve(strict=True)
    result = {"entry": fingerprint(entry)}
    if name in ("git", "node", "claude", "codex"):
        try:
            check = subprocess.run([command, "--version"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, text=True, errors="replace", timeout=4)
            result["version_exit"] = check.returncode
            version = re.search(r"(?<![\d.])\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?", check.stdout)
            if not check.returncode and version:
                result["reported_version"] = version[0]
        except (OSError, subprocess.TimeoutExpired) as error:
            result["version_exit"] = type(error).__name__
    if name not in {"codex", "claude"}:
        return result
    # npm may route through a JavaScript entry and a separately packaged native binary.
    for parent in (entry.parent, entry.parent.parent):
        manifest = parent / "package.json"
        if manifest.is_file():
            data = json.loads(manifest.read_text(encoding="utf-8"))
            result.update(package=data.get("name"), version=data.get("version"), manifest=fingerprint(manifest))
            if data.get("name") == "@openai/codex":
                arm = platform.machine() in {"arm64", "aarch64"}
                native = "codex-linux-" + ("arm64" if arm else "x64")
                triple = ("aarch64" if arm else "x86_64") + "-unknown-linux-musl"
                for base in (parent / "node_modules/@openai" / native, parent.parent / native, parent):
                    for subdir in ("bin", "codex"):
                        binary = base / "vendor" / triple / subdir / "codex"
                        if binary.is_file():
                            result["native_binary"] = fingerprint(binary)
                            return result
            break
    return result


def probe(launcher=None):
    controller = Path(__file__).with_name("verify.py")
    spec = util.spec_from_file_location("capeval_a2_gold_verifier", controller)
    verifier = util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    runtime = verifier.load_runtime(0)
    torch = runtime.torch
    result = (torch.ones(1, device=runtime.device, dtype=torch.int32) + 1).cpu().item()
    torch.npu.synchronize(runtime.device)
    if result != 2:
        raise RuntimeError(f"The assigned NPU returned {result} for the small tensor check")
    from triton.runtime import driver

    target = driver.active.get_current_target()
    versions = ("driver/version.info", "cann/set_env.sh", "cann/version.cfg", "ascend-toolkit/set_env.sh",
                "ascend-toolkit/latest/version.cfg")
    cann = [Path("/etc/ascend_install.info"), *(Path("/usr/local/Ascend") / name for name in versions)]
    for install in ("cann", "ascend-toolkit/latest"):
        cann.extend(sorted((Path("/usr/local/Ascend") / install).glob("*-linux/ascend_toolkit_install.info")))
    tools = {name: tool_identity(name) for name in TOOLS}
    details = {"python": {"version": platform.python_version(), "binary": fingerprint(sys.executable),
                       "prefix": sys.prefix, "base_prefix": sys.base_prefix},
            "packages": {name: package_identity(name, module) for name, module in (
                ("torch", "torch"), ("torch-npu", "torch_npu"), ("triton", "triton"), ("triton-ascend", "triton"))},
            "device_name": torch.npu.get_device_name(0), "triton_backend": str(target.backend),
            "triton_arch": str(target.arch), "tensor_check": "pass", "loaded_libraries": loaded_libraries(),
            "cann_files": [fingerprint(path) for path in cann if path.is_file()],
            "tools": tools}
    if launcher:
        actual = tools.get(launcher) if launcher in tools else tool_identity(launcher)
        if not actual:
            raise RuntimeError(f"The configured A2 agent executable is unavailable: {launcher}")
        if actual.get("version_exit", 0) != 0:
            raise RuntimeError(f"The staged A2 agent failed its version check: {launcher} ({actual['version_exit']})")
        if launcher not in tools:
            details["configured_command"] = {"command": launcher, "tool": actual}
    return details


if __name__ == "__main__":
    print(PREFIX + json.dumps(probe(sys.argv[1] if len(sys.argv) > 1 else None), sort_keys=True, allow_nan=False),
          flush=True)
