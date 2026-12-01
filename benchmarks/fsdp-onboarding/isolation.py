"""Run candidate commands with an allowlisted filesystem and allocated NPU devices."""

from contextlib import contextmanager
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

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from cap_eval import sandbox_network
from workflow_tools import TOOL_DIR, tool_service


DEFAULT_IMAGE = ("swr.ap-southeast-1.myhuaweicloud.com/atlas-release/"
                 "ms-swift:v4.6.1-cann9.2.0-torch_npu2.10.0.post7-910b-openeuler24.03-py3.12")
CANN_ROOT = Path("/usr/local/Ascend")
CANN_INSTALL_INFO = Path("/etc/ascend_install.info")
CANN_ENV = ". /usr/local/Ascend/ascend-toolkit/set_env.sh && exec \"$@\""
FORWARDED_ENV = ("HCCL_CONNECT_TIMEOUT", "CAP_EVAL_MODEL")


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


def python_prefixes(executable):
    system = {Path("/"), Path("/usr"), Path("/usr/local"), Path("/opt"), Path("/home")}
    return {p.parent.parent for p in (executable, executable.resolve(strict=True)) if p.parent.parent not in system}


def docker_command(spec, executable, args, *, use_npu, train_pythonpath=False, review=None, name=None,
                   mounts=(), extra_env=None, model_access=False):
    group = spec["groups"][0] if use_npu else spec["gid"]
    argv = [
        spec["docker"], "run", "--pull=never", "--rm", "--init", "--interactive", "--network", "none", "--read-only",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "4096",
        "--tmpfs", "/tmp:exec,mode=1777", "--shm-size", "1g",
        "--user", f"{spec['uid']}:{group}", "--workdir", spec.get("cwd", os.getcwd()), "--label", spec["label"],
    ]
    if name is not None:
        argv.extend(("--name", name))
    for source, destination in spec["readonly"]:
        argv.extend(bind(source, destination, readonly=True))
    argv.extend(bind(spec["home"], spec["home"]))
    argv.extend(bind(spec["work"], spec["work"], readonly=review is not None))
    if review is not None:
        argv.extend(bind(review, review))
    for source, dest, readonly in mounts:
        argv.extend(bind(source, dest, readonly))
    home = Path(spec["home"])
    env = {"HOME": str(home), "CODEX_HOME": str(home / ".codex"), "XDG_CONFIG_HOME": str(home / ".config"),
           "XDG_CACHE_HOME": str(home / ".cache"), **(extra_env or {})}
    for key, value in env.items():
        argv.extend(("--env", f"{key}={value}"))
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
    if model_access:
        argv.extend(bind(spec["model_socket"], sandbox_network.SOCKET, True))
        argv.extend(bind(sandbox_network.__file__, sandbox_network.SCRIPT, True))
        executable, args = "/usr/bin/python3", [sandbox_network.SCRIPT, "codex", executable, *args]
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
    mounts = []
    if review is not None:
        home = Path(spec["review_homes"]) / review.name
        (home / ".codex").mkdir(parents=True, exist_ok=True, mode=0o700)
        spec = {**spec, "home": str(home)}
        if "--ephemeral" in arguments:
            arguments.remove("--ephemeral")
    needs_model = arguments[:1] == ["exec"]
    if needs_model:
        mounts.append((spec["auth"], Path(spec["home"]) / ".codex/auth.json", True))
    return docker_command(spec, spec["codex"], arguments, use_npu=train, mounts=mounts,
                          train_pythonpath=train, review=review, name=name, model_access=needs_model)


def training_command(spec, args, *, name=None):
    if not args or not Path(args[0]).is_absolute():
        raise ValueError("Workflow training requires an absolute interpreter path")
    return docker_command(spec, args[0], args[1:], use_npu=True, name=name)


def git_command(spec, args, *, name=None):
    return docker_command(spec, "/usr/bin/git", ["-c", "core.fsmonitor=false", *args],
                          use_npu=False, name=name)


@contextmanager
def candidate_runtime(wrapper, attempt, workflow):
    config = wrapper / "mounts.json"
    spec = json.loads(config.read_text(encoding="utf-8"))
    with sandbox_network.model_socket() as model:
        spec["model_socket"] = str(model)
        config.write_text(json.dumps(spec), encoding="utf-8")
        if not workflow:
            yield None
            return
        with tool_service(spec, {"codex": sandbox_command, "train": training_command}) as tools:
            trace = attempt / "codex-trace"
            trace.mkdir(exist_ok=True)

            def wrap(command, cwd, *, installing=False):
                override = {**spec, "cwd": str(cwd)}
                mounts = [(tools, TOOL_DIR, True), (trace, trace, False)]
                if installing:
                    source = spec["workflow_source"]
                    override["readonly"] = [(src, dst) for src, dst in spec["readonly"] if dst != source]
                    mounts.append((source, source, False))
                return docker_command(
                    override, command[0], command[1:], use_npu=False, name="capeval-fsdp-" + uuid4().hex,
                    mounts=mounts, extra_env={"PATH": TOOL_DIR + ":/usr/local/bin:/usr/bin:/bin",
                                             "FSDP_WORKFLOW_TRAIN_SANDBOX": TOOL_DIR + "/train",
                                             "FSDP_EVAL_REQUIRE_TRAIN_SANDBOX": "1"})
            yield wrap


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


def codex_wrapper(attempt, task_path, task, workflow_source, auth, *, private_paths, physical_devices):
    docker = shutil.which("docker")
    codex = shutil.which("codex")
    if not docker or not codex:
        raise OSError("FSDPTraining evaluation requires Docker and Codex on the A2 host")
    if not Path(auth).is_file():
        raise OSError("A Codex authentication file is required on the A2 host")

    executable = Path(codex).resolve(strict=True)
    python = Path(task["python"])
    home = attempt / "home"
    work = attempt / "candidate"
    wrapper_dir = attempt / "sandbox-bin"
    wrapper_dir.mkdir()
    private = tuple(Path(path).resolve() for path in private_paths)
    readonly = {
        executable.parent, task_path, CANN_ROOT, CANN_INSTALL_INFO,
        *python_prefixes(python),
        Path(task["weights"]), Path(task["data"]).parent, Path(task["turbo"]),
    }
    readonly.update(path for path in (Path("/etc/passwd"), Path("/etc/group")) if path.is_absolute())
    if rg := shutil.which("rg"):
        readonly.add(Path(rg))
    if workflow_source is not None:
        readonly.add(workflow_source)
        runner_python = Path(sys.executable)
        readonly.update(python_prefixes(runner_python))
    mounts = []
    for path in sorted(readonly):
        if not path.is_absolute():
            raise ValueError(f"Candidate container requires an absolute input path: {path}")
        resolved = path.resolve(strict=True)
        check_private_mount(path, private)
        check_private_mount(resolved, private)
        mounts.append((str(resolved), str(path)))
    for writable in (home, work):
        check_private_mount(writable.resolve(strict=True), private)

    nodes = npu_devices(physical_devices)
    image = image_id(docker)
    config = wrapper_dir / "mounts.json"
    config.write_text(json.dumps({
        "docker": docker, "image": image, "readonly": mounts, "device_nodes": nodes, "groups": device_groups(nodes),
        "auth": str(auth), "review_homes": str(attempt / "review-homes"),
        "workflow_source": str(workflow_source) if workflow_source else None,
        "home": str(home), "work": str(work), "codex": str(executable),
        "uid": os.geteuid(), "gid": os.getegid(), "label": f"capeval.fsdp.attempt={uuid4().hex}",
        "visibility": ",".join(map(str, task["devices"])),
        "pythonpath": os.pathsep.join((str(work / "training"), task["turbo"])),
    }), encoding="utf-8")
    (attempt / "sandbox-runtime.json").write_text(json.dumps({
        "engine": "docker", "image": image, "physical_devices": physical_devices, "logical_devices": task["devices"],
        "network": "codex-connect-allowlist", "model_hosts": list(sandbox_network.CODEX_HOSTS),
        "verifier": "separate-container",
    }), encoding="utf-8")
    names = ("codex", "git", "train") if workflow_source is not None else ("codex", "git")
    for name in names:
        wrapper = wrapper_dir / name
        invocation = shlex.join((sys.executable, __file__, str(config), name))
        wrapper.write_text(f'#!/bin/sh\nexec {invocation} "$@"\n', encoding="utf-8")
        wrapper.chmod(0o700)
    return wrapper_dir


def verifier_command(command, task_path, attempt, out):
    task = json.loads(task_path.read_text(encoding="utf-8"))
    image = json.loads((attempt / "sandbox-runtime.json").read_text(encoding="utf-8"))["image"]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise OSError("No immutable verifier image in the runtime receipt")
    docker = shutil.which("docker")
    if not docker:
        raise OSError("The FSDP verifier requires Docker")
    repo = attempt / "independent-training"
    here = Path(__file__).resolve().parent
    nodes = npu_devices(task["devices"])
    groups = device_groups(nodes)
    name = "capeval-fsdp-verify-" + uuid4().hex
    argv = [docker, "run", "--pull=never", "--rm", "--init", "--name", name, "--network", "none",
            "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "4096",
            "--tmpfs", "/tmp:exec,mode=1777", "--shm-size", "1g", "--workdir", str(repo),
            "--user", f"{os.geteuid()}:{groups[0]}", "--env", "HOME=/tmp", "--env", "HF_HOME=/tmp/hf",
            "--env", "CAP_EVAL_NPU_RENUMBERED=1", "--env", "PYTHONDONTWRITEBYTECODE=1"]
    readonly = {repo, task_path, Path(task["weights"]), Path(task["data"]).parent, Path(task["probe"]).parent,
                Path(task["turbo"]), CANN_ROOT, CANN_INSTALL_INFO, here / "verify.py", here / "observe.py",
                here / "weights.py"}
    for executable in (Path(sys.executable), Path(task["python"])):
        readonly.update(python_prefixes(executable))
    for path in sorted(readonly):
        # No broad staging/runtime directory may also expose peer trials or the orchestration state.
        if path != repo and attempt.is_relative_to(path.resolve(strict=True)):
            raise ValueError(f"Verifier mount contains the attempt: {path}")
        argv.extend(bind(path.resolve(strict=True), path, True))
    for node in nodes:
        argv.extend(("--device", node))
    for group in groups[1:]:
        argv.extend(("--group-add", str(group)))
    argv.extend(bind(out, out))
    argv += ["--entrypoint", "/bin/bash", image, "-c", CANN_ENV, "verify", *command]
    return docker, name, argv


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
