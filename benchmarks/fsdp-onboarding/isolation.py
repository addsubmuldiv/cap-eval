"""Run candidate commands with an allowlisted filesystem and allocated NPU devices."""

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
from uuid import uuid4


DEFAULT_IMAGE = ("swr.ap-southeast-1.myhuaweicloud.com/atlas-release/"
                 "ms-swift:v4.6.1-cann9.2.0-torch_npu2.10.0.post7-910b-openeuler24.03-py3.12")
CANN_ROOT = Path("/usr/local/Ascend")
CANN_INSTALL_INFO = Path("/etc/ascend_install.info")
CANN_ENV = ". /usr/local/Ascend/ascend-toolkit/set_env.sh && exec \"$@\""
FORWARDED_ENV = (
    "HOME", "CODEX_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "USER", "LOGNAME",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "HCCL_CONNECT_TIMEOUT", "CAP_EVAL_MODEL",
)


def npu_devices(devices):
    if not devices or any(type(device) is not int or device < 0 for device in devices) or (
        len(set(devices)) != len(devices)
    ):
        raise ValueError("A2 task requires distinct physical device IDs")
    return [*(f"/dev/davinci{device}" for device in devices),
            "/dev/davinci_manager", "/dev/devmm_svm", "/dev/hisi_hdc"]


def bind(source, destination, readonly=False):
    mount = f"type=bind,source={source},target={destination}"
    return ("--mount", f"{mount},readonly" if readonly else mount)


def docker_command(spec, executable, args, *, use_npu, train_pythonpath=False, review=None, network="host", name=None):
    group = spec["groups"][0] if use_npu else spec["gid"]
    argv = [
        spec["docker"], "run", "--rm", "--interactive", "--network", network, "--read-only",
        "--tmpfs", "/tmp:exec,mode=1777", "--shm-size", "1g",
        "--user", f"{spec['uid']}:{group}", "--workdir", os.getcwd(), "--label", spec["label"],
    ]
    if name is not None:
        argv.extend(("--name", name))
    for source, destination in spec["readonly"]:
        argv.extend(bind(source, destination, readonly=True))
    argv.extend(bind(spec["home"], spec["home"]))
    argv.extend(bind(spec["work"], spec["work"], readonly=review is not None))
    if review is not None:
        argv.extend(bind(review, review))
    for key in FORWARDED_ENV:
        if key in os.environ:
            argv.extend(("--env", key))
    if use_npu:
        for device in spec["device_nodes"]:
            argv.extend(("--device", device))
        for supplemental in spec["groups"][1:]:
            argv.extend(("--group-add", str(supplemental)))
        argv.extend(("--env", f"ASCEND_RT_VISIBLE_DEVICES={spec['visibility']}",
                     "--env", "ASCEND_PROCESS_LOG_PATH=/tmp"))
    argv.extend(("--env", "PYTHONPATH=" + (spec["pythonpath"] if train_pythonpath else "")))
    if use_npu:
        return [*argv, "--entrypoint", "/bin/bash", spec["image"], "-c", CANN_ENV, "npu", executable, *args]
    return [*argv, "--entrypoint", executable, spec["image"], *args]


def sandbox_command(spec, args, *, name=None):
    arguments = list(args)
    review = None
    train = False
    if arguments[:1] == ["exec"]:
        index = arguments.index("--sandbox") + 1
        mode = arguments[index]
        if mode not in ("workspace-write", "read-only"):
            raise ValueError("Unsupported Codex evaluation sandbox mode")
        # The container isolates the filesystem and devices. Codex's nested
        # sandbox cannot initialize Code Mode in some containers.
        arguments[index] = "danger-full-access"
        train = mode == "workspace-write"
        if not train:
            report = Path(arguments[arguments.index("--output-last-message") + 1])
            review = report.parent.resolve(strict=True)
            if review.parent != Path(spec["work"]) / "checks/reviews" or report.is_symlink():
                raise ValueError("Read-only Codex can write only its own review receipt")
    return docker_command(spec, spec["codex"], arguments, use_npu=train,
                          train_pythonpath=train, review=review, name=name)


def training_command(spec, args, *, name=None):
    if not args or not Path(args[0]).is_absolute():
        raise ValueError("Workflow training requires an absolute interpreter path")
    return docker_command(spec, args[0], args[1:], use_npu=True, name=name)


def git_command(spec, args, *, name=None):
    return docker_command(spec, "/usr/bin/git", ["-c", "core.fsmonitor=false", *args],
                          use_npu=False, network="none", name=name)


def check_private_mount(path, private_paths):
    if any(path.is_relative_to(private) or private.is_relative_to(path) for private in private_paths):
        raise ValueError("A candidate mount overlaps private CapEval inputs")


def image_id(docker):
    requested = os.environ.get("FSDP_CANDIDATE_DOCKER_IMAGE", DEFAULT_IMAGE)
    image = subprocess.check_output(
        [docker, "image", "inspect", "--format", "{{.Id}}", requested],
        encoding="utf-8", timeout=15,
    ).strip()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError("The local candidate container image has no immutable ID")
    return image


def device_groups(nodes):
    return list(dict.fromkeys(Path(node).stat().st_gid for node in nodes))


def codex_wrapper(attempt, task_path, task, workflow_source, auth, *, private_paths, physical_devices,
                  public_files=()):
    docker = shutil.which("docker")
    codex = shutil.which("codex")
    if not docker or not codex:
        raise OSError("FSDPTraining evaluation requires Docker and Codex on the A2 host")

    executable = Path(codex).resolve(strict=True)
    python = Path(task["python"])
    home = attempt / "home"
    work = attempt / "candidate"
    wrapper_dir = attempt / "sandbox-bin"
    wrapper_dir.mkdir()
    private = tuple(Path(path).resolve() for path in private_paths)
    readonly = {
        executable.parent, Path(auth), task_path, CANN_ROOT, CANN_INSTALL_INFO,
        python.parent.parent, python.resolve(strict=True).parent.parent,
        Path(task["weights"]), Path(task["data"]).parent, Path(task["turbo"]),
    }
    public = {Path(path) for path in public_files}
    readonly.update(public)
    readonly.update(path for path in (Path("/etc/passwd"), Path("/etc/group")) if path.is_absolute())
    if rg := shutil.which("rg"):
        readonly.add(Path(rg))
    if workflow_source is not None:
        readonly.add(workflow_source)
        runner_python = Path(sys.executable)
        readonly.update((runner_python.parent.parent, runner_python.resolve(strict=True).parent.parent))
    mounts = []
    for path in sorted(readonly):
        if not path.is_absolute():
            raise ValueError(f"Candidate container requires an absolute input path: {path}")
        resolved = path.resolve(strict=True)
        check_private_mount(path, private)
        check_private_mount(resolved, private)
        if path in public and (not resolved.is_file() or path.is_symlink()):
            raise ValueError(f"Candidate public input must be a regular file: {path}")
        mounts.append((str(resolved), str(path)))
    for writable in (home, work):
        check_private_mount(writable.resolve(strict=True), private)

    nodes = npu_devices(physical_devices)
    image = image_id(docker)
    config = wrapper_dir / "mounts.json"
    config.write_text(json.dumps({
        "docker": docker, "image": image, "readonly": mounts, "device_nodes": nodes, "groups": device_groups(nodes),
        "home": str(home), "work": str(work), "codex": str(executable),
        "uid": os.geteuid(), "gid": os.getegid(), "label": f"capeval.fsdp.attempt={uuid4().hex}",
        "visibility": ",".join(map(str, task["devices"])),
        "pythonpath": os.pathsep.join((str(work / "training"), task["turbo"])),
    }), encoding="utf-8")
    (attempt / "sandbox-runtime.json").write_text(json.dumps({
        "engine": "docker", "image": image, "physical_devices": physical_devices, "logical_devices": task["devices"],
    }), encoding="utf-8")
    names = ("codex", "git", "train") if workflow_source is not None else ("codex", "git")
    for name in names:
        wrapper = wrapper_dir / name
        invocation = shlex.join((sys.executable, __file__, str(config), name))
        wrapper.write_text(f'#!/bin/sh\nexec {invocation} "$@"\n', encoding="utf-8")
        wrapper.chmod(0o700)
    return wrapper_dir


def cleanup_containers(wrapper_dir):
    spec = json.loads((wrapper_dir / "mounts.json").read_text(encoding="utf-8"))
    listing = [spec["docker"], "ps", "-aq", "--filter", f"label={spec['label']}"]
    output = subprocess.check_output(listing, encoding="utf-8", timeout=10)
    ids = output.split()
    if ids:
        if any(not re.fullmatch(r"[0-9a-f]{12,64}", item) for item in ids):
            raise ValueError("Unexpected candidate container ID")
        removed = subprocess.run([spec["docker"], "rm", "-f", *ids], check=False, timeout=10,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, encoding="utf-8")
        # Docker may auto-remove an exited container between listing and removal.
        if removed.returncode and subprocess.check_output(listing, encoding="utf-8", timeout=10).strip():
            removed.check_returncode()


def run_container(command, docker, name):
    def stop(signum, _frame):
        raise SystemExit(128 + signum)

    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, stop)
    process = subprocess.Popen(command)
    try:
        result = process.wait()
        # Docker reserves 125 for daemon and container startup failures.
        return 70 if result == 125 else result
    finally:
        if process.poll() is None:
            try:
                subprocess.run([docker, "rm", "-f", name], timeout=10, check=False,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            finally:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


if __name__ == "__main__":
    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    mode, arguments = sys.argv[2], sys.argv[3:]
    name = "capeval-fsdp-" + uuid4().hex
    build = {"train": training_command, "git": git_command, "codex": sandbox_command}[mode]
    sys.exit(run_container(build(config, arguments, name=name), config["docker"], name))
