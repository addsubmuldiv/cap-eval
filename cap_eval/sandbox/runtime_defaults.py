"""Shared Docker policy. Resolve auto sizes on the selected host, never on the UI client."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
from uuid import uuid4

from ..storage import EvalError

GROUPS = ("resources", "permissions", "cache", "preflight")
LEGACY = {"shm_size": "resources", "pids_limit": "resources", "tmpfs_exec": "permissions"}
SIZES = {"min_shm", "shm_size", "tmp_size", "memory_limit", "min_free_disk", "cache_size"}
FIELDS = {
    "resources": SIZES | {"pids_limit", "nofile_limit"},
    "permissions": {"tmpfs_exec", "writable_home", "writable_cache"},
    "cache": {"root", "backend", "cleanup"},
    "preflight": {"enabled", "filesystem", "accelerator", "distributed"},
}
GIB = 1 << 30
CACHE_PATHS = {
    "HF_HOME": "hf", "HF_DATASETS_CACHE": "hf/datasets", "HF_HUB_CACHE": "hf/hub",
    "MODELSCOPE_CACHE": "modelscope", "TRITON_CACHE_DIR": "triton", "TORCH_HOME": "torch",
    "TORCH_EXTENSIONS_DIR": "extensions", "TORCHINDUCTOR_CACHE_DIR": "inductor",
    "CUDA_CACHE_PATH": "cuda", "ASCEND_PROCESS_LOG_PATH": "ascend", "XDG_CACHE_HOME": "xdg",
}


def size_bytes(value):
    if value == "auto":
        return 0
    if not isinstance(value, str) or not re.fullmatch(r"[1-9]\d{0,17}[bkmgBKMG]?", value):
        raise EvalError("Expected auto or a positive Docker size such as 128g")
    unit = value[-1].lower()
    n = int(value[:-1]) * 1024 ** "bkmg".index(unit) if unit in "bkmg" else int(value)
    if n >= 1 << 63:
        raise EvalError("Docker size exceeds 63 bits")
    return n


def validate(policy):
    if not isinstance(policy, dict) or policy.keys() - FIELDS.keys():
        raise EvalError("container accepts resources, permissions, cache and preflight")
    for section, options in policy.items():
        if not isinstance(options, dict) or options.keys() - FIELDS[section]:
            raise EvalError(f"Invalid container.{section} fields. Allowed: {sorted(FIELDS[section])}")
        for key, value in options.items():
            if key in SIZES:
                size_bytes(value)
            elif key in ("nofile_limit", "pids_limit"):
                maximum = 65536 if key == "pids_limit" else 1048576
                if type(value) is not int or not 64 <= value <= maximum:
                    raise EvalError(f"{key} must be an integer from 64 to {maximum}")
            elif key == "root":
                if value != "auto" and (not isinstance(value, str) or not re.fullmatch(r"/(?:cache|tmp|var/cache)(?:/[\w-]+)*", value)
                                        or value in ("/tmp", "/var/cache")):
                    raise EvalError("cache.root must be auto, /cache or a subdirectory under /cache, /tmp or /var/cache")
            elif key == "backend":
                if value not in ("disk", "tmpfs"):
                    raise EvalError("cache.backend must be disk or tmpfs")
            elif type(value) is not bool:
                raise EvalError(f"{section}.{key} must be boolean")
    cache = policy.get("cache", {})
    if cache.get("backend") == "tmpfs" and not cache.get("cleanup", True):
        raise EvalError("cache.cleanup=false requires disk")
    return policy


def merge(lower, upper):
    validate(lower)
    validate(upper)
    return validate({k: {**lower.get(k, {}), **upper.get(k, {})}
                     for k in GROUPS if k in lower or k in upper})


def options(source, *, profile=False):
    policy = validate({k: source[k] for k in GROUPS if k in source} if profile else source.get("container", {}))
    legacy = {}
    for key, section in LEGACY.items():
        if key in source:
            legacy.setdefault(section, {})[key] = source[key]
    return merge(legacy, policy)


def resolve(sandbox, memory_bytes, *, training=False):
    policy = options(sandbox)
    r = policy.get("resources", {})
    perms = policy.get("permissions", {})
    cache = policy.get("cache", {})
    memory = size_bytes(r.get("memory_limit", "auto"))
    available = min(memory or memory_bytes, memory_bytes) if memory_bytes else memory or 4 * GIB
    shm = size_bytes(r.get("shm_size", "auto")) or min(128 * GIB, available // 4)
    minimum = size_bytes(r.get("min_shm", "auto"))
    if shm < minimum:
        raise EvalError(f"/dev/shm: configured {shm} bytes, need {minimum}. Increase resources.shm_size "
                        "or use a larger host.")
    if memory and shm > memory:
        raise EvalError("shm_size exceeds memory_limit")
    if memory_bytes and minimum > memory_bytes:
        raise EvalError("min_shm exceeds host memory")
    root = cache.get("root", "auto")
    root = "/cache" if root == "auto" else root
    for item in sandbox.get("mounts", ()):
        target = item["target"]
        if perms.get("writable_cache", True) and (target == root or target.startswith(root + "/") or root.startswith(target + "/")):
            raise EvalError(f"Cache root {root} conflicts with a read-only mount. Set cache.root to another path.")
    result = dict(shm_size=f"{shm // GIB}g" if shm % GIB == 0 else str(shm),
                  pids_limit=r.get("pids_limit", 8192), nofile_limit=r.get("nofile_limit", 1048576),
                  tmpfs_exec=perms.get("tmpfs_exec", training), memory_limit=memory,
                  tmp_size=size_bytes(r.get("tmp_size", "auto")) or min(64 * GIB, available // 4),
                  min_free_disk=size_bytes(r.get("min_free_disk", "auto")),
                  cache_root=root, cache_backend=cache.get("backend", "disk"),
                  cache_size=size_bytes(r.get("cache_size", "auto")), cleanup=cache.get("cleanup", True),
                  writable_home=perms.get("writable_home", True), writable_cache=perms.get("writable_cache", True))
    if result["cache_backend"] == "tmpfs" and not result["cache_size"]:
        result["cache_size"] = min(32 * GIB, available // 8)
    return result


def enabled(sandbox):
    return bool("container" in sandbox or sandbox.get("devices") or sandbox.get("_gpus")
                or sandbox.get("_card_keys") or sandbox.get("_training")) and not sandbox.get("_memory_limit")


def prepare(sandbox, remote=None, *, training=False):
    if "_limits" in sandbox or not (training or enabled(sandbox)):
        return sandbox
    from .command_sandbox import docker_host
    host = docker_host(remote) or {}
    training = training or bool(sandbox.get("_training") or sandbox.get("_card_keys") or sandbox.get("devices") or sandbox.get("_gpus"))
    limits = resolve(sandbox, host.get("memory_bytes"), training=training)
    if remote is None and os.name == "posix":
        import resource
        hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
        if hard > 0:
            limits["nofile_limit"] = min(limits["nofile_limit"], hard)
    return {**sandbox, "_limits": limits}


def cache_env(sandbox):
    limits = sandbox.get("_limits", {})
    if not limits.get("writable_cache"):
        return {}
    return {key: limits["cache_root"] + "/" + name for key, name in CACHE_PATHS.items()}


def cache_mount(stack, sandbox, uid, gid, *, remote=None, remote_dir=None, scratch=None, probe=False):
    from .command_sandbox import bind
    limits = sandbox.get("_limits", {})
    if not limits.get("writable_cache"):
        return []
    root = limits["cache_root"]
    if limits["cache_backend"] == "tmpfs":
        mode = "exec" if limits["tmpfs_exec"] else "noexec"
        return ["--tmpfs", f"{root}:rw,{mode},nosuid,nodev,mode=0700,uid={uid},gid={gid},size={limits['cache_size']}"]
    cleanup = probe or limits["cleanup"]
    if remote:
        base = remote_dir if cleanup else remote.work_directory(create=True)
        if base is None:
            base = stack.enter_context(remote.phase_dir("capeval-probe-" + uuid4().hex))
        path = base.rstrip("/") + "/cache-" + uuid4().hex
        remote.run(["mkdir", "-m", "700", "--", path], timeout=20)
    else:
        kwargs = dict(prefix="capeval-cache-", dir=scratch)
        path = stack.enter_context(tempfile.TemporaryDirectory(**kwargs)) if cleanup else tempfile.mkdtemp(**kwargs)
    if not cleanup:
        sandbox["_retained_cache"] = str(path)
    return bind(path, root, writable=True)


# Runs before the candidate, without model credentials or access to submitted code.
PROBE = r"""
import json, os, pwd, shutil, subprocess, sys, tempfile
cfg = json.loads(sys.argv[1])
result = {}
try:
    try:
        pwd.getpwuid(os.getuid())
    except KeyError:
        result["missing_uid"] = True
        try:
            with open("/etc/passwd", encoding="utf-8") as users:
                result["image_users"] = users.read(65537)
        except FileNotFoundError:
            result["image_users"] = ""
        if len(result["image_users"]) > 65536:
            raise RuntimeError("Image /etc/passwd exceeds 64 KiB")
    if cfg["filesystem"]:
        for name in cfg["paths"]:
            path = os.environ.get(name)
            if not path or not os.path.isabs(path):
                raise RuntimeError(name + " must resolve to an absolute path")
            os.makedirs(path, exist_ok=True)
            with tempfile.TemporaryFile(dir=path) as f:
                f.write(b"ok")
        if cfg["tmpfs_exec"]:
            for location in {"/tmp", os.environ.get("TRITON_CACHE_DIR", "/tmp")}:
                if location != "/tmp" and not cfg["writable_cache"]:
                    continue
                with tempfile.TemporaryDirectory(dir=location) as d:
                    exe = shutil.copy("/bin/sh", d + "/test-sh")
                    subprocess.run([exe, "-c", "exit 0"], check=True, timeout=8)
        for key, path, need in cfg["capacity"]:
            free = shutil.disk_usage(path).free
            result[key] = free
            if free < need:
                raise RuntimeError(f"{path}: {free} bytes free, need {need}")
    # Some HCCL runtimes require getpwuid() even when the device is accessible.
    if cfg["accelerator"] and not result.get("missing_uid"):
        with tempfile.NamedTemporaryFile(suffix=".py") as f:
            f.write(sys.argv[2].encode())
            f.flush()
            test = subprocess.run([sys.executable, f.name, cfg["vendor"], str(cfg["count"])],
                                  stderr=subprocess.PIPE, text=True, errors="replace", timeout=115)
            if test.returncode:
                raise RuntimeError("Device test failed: " + test.stderr.strip()[-405:])
        result["devices_tested"] = cfg["count"]
    result["ok"] = True
except Exception as exc:
    result.update(ok=False, error=str(exc)[:450])
print("CAPEVAL_RUNTIME=" + json.dumps(result))
"""

DEVICE_TEST = r"""
import datetime, sys, tempfile
import torch
import torch.distributed as dist
import torch.multiprocessing as mp

def work(rank, vendor, count, store):
    if vendor == "ascend":
        import torch_npu
        device, backend = "npu", "hccl"
    else:
        device, backend = "cuda", "nccl"
    getattr(torch, device).set_device(rank)
    t = torch.ones((8, 8), device=f"{device}:{rank}", dtype=torch.bfloat16)
    if (t @ t)[0, 0].item() != 8:
        raise RuntimeError("BF16 matmul mismatch")
    if count > 1:
        dist.init_process_group(backend, rank=rank, world_size=count, init_method=store,
                                timeout=datetime.timedelta(seconds=60))
        try:
            x = t.float()
            dist.all_reduce(x)
            if x[0, 0].item() != count:
                raise RuntimeError("AllReduce mismatch")
        finally:
            dist.destroy_process_group()
    getattr(torch, device).synchronize()

if __name__ == "__main__":
    vendor, count = sys.argv[1], int(sys.argv[2])
    with tempfile.TemporaryDirectory() as path:
        mp.spawn(work, args=(vendor, count, "file://" + path + "/store"), nprocs=count, join=True)
"""


def home_flags(sandbox, uid, gid):
    from .command_sandbox import HOME
    if not sandbox.get("_limits", {}).get("writable_home", True):
        return []
    return ["--tmpfs", f"{HOME}:rw,nosuid,nodev,mode=0700,uid={uid},gid={gid}"]


def passwd_flags(stack, sandbox, uid, gid, remote=None, remote_dir=None):
    from .command_sandbox import bind, HOME
    if not sandbox.get("_missing_uid"):
        return []
    users = sandbox.get("_image_users", "").rstrip("\n")
    name = f"capeval-{uid}" if any(row.startswith("capeval:") for row in users.splitlines()) else "capeval"
    text = (users + "\n" if users else "") + f"{name}:x:{uid}:{gid}:CapEval:{HOME}:/bin/sh\n"
    if remote:
        path = remote_dir + "/capeval-passwd"
        remote.write_text(path, text, mode="644")
    else:
        path = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "passwd"
        path.write_text(text, encoding="utf-8")
    return bind(path, "/etc/passwd")


def inspect_runtime(sandbox, *, scratch=None, include_devices=True):
    from contextlib import ExitStack
    from .command_sandbox import apply_init_shell, bind, container_limit_flags, resolve_device_gids, HOME
    from .resource_pool import Host, device_flags
    from .remote_docker import parse_remote_host

    address = sandbox.get("host", "local")
    remote = sandbox.get("_host")
    if remote is None and address != "local":
        remote = parse_remote_host(address, remote_root=sandbox.get("remote_root"), relay_port=sandbox.get("relay_port"))
    sandbox = prepare(sandbox, remote)
    limits = sandbox.get("_limits")
    checks = options(sandbox).get("preflight", {})
    if not limits or not checks.get("enabled", True):
        return sandbox, {"skipped": True, "limits": limits}
    lease = sandbox.get("_lease")
    host = lease.host if lease else Host(address, remote)
    if remote is None and not hasattr(os, "getuid"):
        raise EvalError("Docker runtime checks require a Linux host or SSH machine")
    uid, gid = remote.remote_ids() if remote else (os.getuid(), os.getgid())
    devices = sandbox.get("devices", [])
    cards = lease.cards if lease else ()
    count = len(cards) or sum(bool(re.fullmatch(r"/dev/(davinci|nvidia)\d+", d)) for d in devices)
    vendor = cards[0].vendor if cards else "ascend" if any("/davinci" in d for d in devices) else "nvidia"
    accelerator = bool(include_devices and count and (checks.get("accelerator") or checks.get("distributed")))
    paths = ["TMPDIR", "CAP_EVAL_OUTPUT_PROBE"]
    if limits["writable_home"]:
        paths.append("HOME")
    if limits["writable_cache"]:
        paths.extend(CACHE_PATHS)
    env = {"HOME": HOME, "TMPDIR": "/tmp", "CAP_EVAL_OUTPUT_PROBE": "/output",
           **cache_env(sandbox), **sandbox.get("env", {})}
    capacity = [["shm_free", "/dev/shm", size_bytes(limits["shm_size"])]]
    if limits["writable_cache"]:
        capacity.append(["cache_free", limits["cache_root"], limits["cache_size"]])
    capacity.append(["disk_free", "/output", limits["min_free_disk"]])
    cfg = {**limits, "filesystem": checks.get("filesystem", True), "accelerator": accelerator,
           "count": count if checks.get("distributed", False) else 1, "vendor": vendor,
           "paths": paths, "capacity": capacity}
    with ExitStack() as stack:
        flags = ["--user", f"{uid}:{gid}", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                 *container_limit_flags(sandbox), *home_flags(sandbox, uid, gid)]
        if remote:
            output = stack.enter_context(remote.phase_dir("capeval-fs-" + uuid4().hex))
        else:
            output = stack.enter_context(tempfile.TemporaryDirectory(dir=scratch))
        flags += bind(output, "/output", writable=True)
        flags += cache_mount(stack, sandbox, uid, gid, remote=remote, scratch=scratch, probe=True)
        if include_devices:
            flags += device_flags(sandbox)
            for group in resolve_device_gids(devices, sandbox.get("device_groups", "none"), remote):
                if group != gid:
                    flags += ["--group-add", str(group)]
        for m in sandbox.get("mounts", []):
            flags += bind(m["source"], m["target"])
        for k, v in env.items():
            flags.extend(["--env", f"{k}={v}"])
        entry, *args = apply_init_shell(["python3", "-I", "-c", PROBE, json.dumps(cfg), DEVICE_TEST],
                                        sandbox.get("init_shell"))

        def probe():
            out = host.probe_container(sandbox["image"], flags, entry, args,
                                       timeout=135 if accelerator else 25, lease=lease)
            lines = [line.split("=", 1)[1] for line in out.splitlines() if line.startswith("CAPEVAL_RUNTIME=")]
            if len(lines) != 1:
                raise EvalError("Missing Docker runtime preflight result")
            data = json.loads(lines[0])
            if not data.get("ok"):
                raise EvalError(f"Docker preflight: {data.get('error', 'failed')}")
            return data

        data = probe()
        if data.get("missing_uid"):
            sandbox = {**sandbox, "_missing_uid": True, "_image_users": data.pop("image_users", "")}
            if accelerator:
                flags += passwd_flags(stack, sandbox, uid, gid, remote, output)
                data = probe()
                if data.get("missing_uid"):
                    raise EvalError("Docker preflight: temporary UID mapping was not resolved")
                data["missing_uid"] = True
                data["uid_mapped"] = True
        if accelerator and data.get("devices_tested") != cfg["count"]:
            raise EvalError("Docker preflight: missing accelerator test result")
    return sandbox, {"limits": limits, **data}
