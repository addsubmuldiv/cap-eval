"""Run each command phase in a fresh, network-disabled Docker container (local or over SSH)."""

from __future__ import annotations

from contextlib import ExitStack
import csv
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
from uuid import uuid4

from . import sandbox_network, runtime_defaults as policy
from .distributed import TrainingBrokerError
from ..native_harness import skill_installation
from ..accounting.metering import local_metering
from .remote_docker import RemoteHost, parse_remote_host
from ..diagnostics import MAX_DIAGNOSTICS, read_candidate_diagnostics
from ..metrics import checked_verdict_metrics
from ..storage import EvalError, checked_mode, copy_pinned, read_json, write_json
from ..accounting.usage import HOST_CODEX_SUBSCRIPTION, validate_usage


ROOT = "/opt/capeval/entry"
WORK = "/workspace"
OUTPUT = "/output"
HOME = "/home/capeval"
IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
MAX_RECEIPT = 8 * 1024 * 1024
RELAY_ENV = {
    "anthropic-relay": ("ANTHROPIC_BASE_URL", ("ANTHROPIC_AUTH_TOKEN",)),
    "openai-relay": ("OPENAI_BASE_URL", ("OPENAI_API_KEY",)),
    "gemini-relay": ("GOOGLE_GEMINI_BASE_URL", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
}
UPSTREAM_ENV = {
    "anthropic-relay": ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"),
    "openai-relay": ("OPENAI_BASE_URL", "OPENAI_API_KEY"),
    "gemini-relay": ("GOOGLE_GEMINI_BASE_URL", "GEMINI_BASE_URL", "GOOGLE_API_KEY", "GEMINI_API_KEY"),
}


def bind(source: Path | str, destination: str, *, writable: bool = False) -> list[str]:
    # Docker uses CSV for --mount. Quoting the complete field preserves commas in paths.
    src = source if isinstance(source, str) else str(source.absolute())
    fields = ["type=bind", "src=" + src, "dst=" + destination]
    if not writable:
        fields.append("readonly")
    value = io.StringIO()
    csv.writer(value, lineterminator="\n").writerow(fields)
    return ["--mount", value.getvalue().rstrip("\n")]


def probe_options(sandbox):
    options = ["--cap-drop=ALL", "--security-opt=no-new-privileges", *container_limit_flags(sandbox)]
    for mount in sandbox.get("mounts", ()):
        options.extend(bind(mount["source"], mount["target"]))
    for key, value in {"HOME": "/tmp", **sandbox.get("env", {})}.items():
        options.extend(("--env", f"{key}={value}"))
    return options


def probe_codex_command(sandbox, executable, mode, *, remote=None):
    """Check shell startup with the candidate's isolation policy, without a model call."""
    uid, gid = (remote.remote_ids() if remote is not None else
                (os.getuid(), os.getgid()) if hasattr(os, "getuid") else (65534, 65534))
    marker = "capeval-command-probe-ok"
    check = f'test "$PWD" = "{WORK}"'
    if mode != "read-only":
        check += ' && : > .capeval-probe && rm .capeval-probe'
    check += f" && printf '%s\\n' {marker}"
    if mode == "danger-full-access":
        argv = ["/bin/sh", "-c", '"$1" --version >/dev/null && ' + check, "capeval", executable]
    else:
        argv = [executable, "-c", f"sandbox_mode={json.dumps(mode)}", "sandbox", "linux", "--",
                "/bin/sh", "-c", check]
    entry, *arguments = apply_init_shell(argv, sandbox.get("init_shell"))
    probe = remote.docker if remote is not None else checked_docker
    output = probe(["run", "--rm", "--pull=never", "--network", "none", "--read-only",
                    *probe_options(sandbox), "--user", f"{uid}:{gid}", "--env", f"HOME={HOME}",
                    "--tmpfs", f"{HOME}:rw,nosuid,nodev,mode=0700,uid={uid},gid={gid}",
                    "--tmpfs", f"{WORK}:rw,nosuid,nodev,mode=0700,uid={uid},gid={gid}", "--workdir", WORK,
                    "--entrypoint", entry, sandbox["image"], *arguments], timeout=20)
    if marker not in output.splitlines():
        raise EvalError("The command did not complete the container shell probe.")


def phase_target(host, config_dir):
    if host.is_relative_to(config_dir):
        return f"{ROOT}/{host.relative_to(config_dir).as_posix()}"
    group = hashlib.sha256(str(host.parent).encode()).hexdigest()[:24]
    return f"/opt/capeval/external/{group}/{host.name}"


def phase_files(files: list[dict], config_dir: Path, staging: Path) -> dict[Path, tuple[Path, str]]:
    locations = {}
    for index, pinned in enumerate(files):
        host = (config_dir / pinned["path"]).resolve(strict=True)
        if not stat.S_ISREG(checked_mode(host)):
            raise EvalError(f"Expected a regular pinned phase file: {host}")
        copy = staging / str(index) / host.name
        copy_pinned(host, copy, pinned["sha256"])
        target = pinned.get("mount_path") or phase_target(host, config_dir)
        locations[host] = (copy, target)
    return locations


def command_args(argv, context, phase, locations, artifact):
    markers = {
        "{workspace}": WORK, "{attempt_dir}": OUTPUT,
        "{usage}": f"{OUTPUT}/usage.json", "{verdict}": f"{OUTPUT}/verdict.json",
        "{root}": ROOT, "{config_dir}": ROOT,
    }
    if phase in ("candidate", "reviewer"):
        markers["{prompt}"] = "/prompt/" + context.prompt.name
        if artifact is not None:
            markers["{artifact}"] = "/artifact"
    args = []
    for arg in argv:
        if arg == "{prompt_text}" and phase == "candidate" and "workflow_input" in (getattr(context, "candidate", None) or {}):
            args.append(context.prompt.read_text(encoding="utf-8-sig"))
            continue
        if arg == "{python}":
            args.append("python3")
            continue
        portable = arg.replace("{root}", str(context.config_dir)).replace("{config_dir}", str(context.config_dir))
        # Only argv words corresponding to an explicitly pinned file are mapped to host inputs.
        if portable and "\n" not in portable and Path(portable).is_absolute():
            try:
                path = (context.config_dir / portable).resolve()
            except (OSError, ValueError):
                path = None
            if path in locations:
                args.append(locations[path][1])
                continue
        for marker, value in markers.items():
            arg = arg.replace(marker, value)
        args.append(arg)
    return args


def apply_init_shell(args: list[str], init_shell: str | None) -> list[str]:
    if not init_shell:
        return args
    return ["/bin/bash", "-c", f"{init_shell} && exec \"$@\"", "capeval-init", *args]


def container_limit_flags(sandbox):
    resolved = sandbox.get("_limits", {})
    sandbox = {**sandbox, **resolved}
    tmp_mode = "rw,exec" if sandbox.get("tmpfs_exec") else "rw,noexec" if resolved else "rw"
    if size := sandbox.get("_tmpfs_limit") or resolved.get("tmp_size"):
        tmp_mode += f",size={size}"
    flags = [f"--pids-limit={sandbox.get('pids_limit', 1024)}",
             "--tmpfs", f"/tmp:{tmp_mode},nosuid,nodev,mode=1777"]
    if nofile := resolved.get("nofile_limit"):
        flags.extend(("--ulimit", f"nofile={nofile}:{nofile}"))
    if memory := sandbox.get("_memory_limit") or resolved.get("memory_limit"):
        memory = str(memory)
        flags.extend(("--memory", memory, "--memory-swap", memory))
    if shm_size := sandbox.get("shm_size"):
        flags.extend(("--shm-size", shm_size))
    return flags


def output_receipt(source: Path, destination: Path, *, self_report=False) -> None:
    try:
        mode = checked_mode(source)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(mode) or source.stat().st_size > MAX_RECEIPT:
        raise EvalError(f"Invalid phase output: {source.name}")
    # Docker has removed the only process with write access before we open this file.
    value = read_json(source)
    if self_report:
        if not isinstance(value, dict):
            raise EvalError("Candidate-reported usage must be an object")
        value = validate_usage({**value, "source": "self_reported"})
    if source.name == "verdict.json":
        value = checked_verdict_metrics(value)
    write_json(destination, value)


def phase_env(context, phase, timeout, artifact):
    env = {
        "HOME": HOME, "USER": "capeval", "LOGNAME": "capeval", "TMPDIR": "/tmp", "TMP": "/tmp", "TEMP": "/tmp",
        "CODEX_HOME": HOME + "/.codex", "CLAUDE_CONFIG_DIR": HOME + "/.claude",
        "XDG_CONFIG_HOME": HOME + "/.config", "XDG_CACHE_HOME": HOME + "/.cache",
        "XDG_DATA_HOME": HOME + "/.local/share", "XDG_STATE_HOME": HOME + "/.local/state",
        "CAP_EVAL_ROOT": ROOT, "CAP_EVAL_WORKSPACE": WORK, "CAP_EVAL_ATTEMPT_DIR": OUTPUT,
        "CAP_EVAL_USAGE_FILE": f"{OUTPUT}/usage.json", "CAP_EVAL_VERDICT_FILE": f"{OUTPUT}/verdict.json",
        "CAP_EVAL_MODEL": context.model, "CAP_EVAL_PHASE": phase, "CAP_EVAL_TASK_ID": context.slot.task_id,
        "CAP_EVAL_REPEAT": str(context.slot.repeat),
        "CAP_EVAL_TIMEOUT_SECONDS": str(timeout),
    }
    if phase == "candidate":
        env["CAP_EVAL_DIAGNOSTICS_FILE"] = f"{OUTPUT}/diagnostics.json"
    if phase != "reviewer":
        env["CAP_EVAL_CANDIDATE_ID"] = context.slot.candidate_id
    # Suppress proxy injection by the Docker client when its user configuration contains proxies.
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "FTP_PROXY", "NO_PROXY"):
        env[name] = env[name.lower()] = ""
    if phase in ("candidate", "reviewer"):
        env["CAP_EVAL_PROMPT_FILE"] = "/prompt/" + context.prompt.name
        if artifact is not None:
            env["CAP_EVAL_ARTIFACT"] = "/artifact"
    return env


def network_args(mode, args, stack, context, meter, capture, inherited, *, cache_key=None,
                 remote: RemoteHost | None = None, remote_dir: str | None = None, block_web_search=True):
    if mode == "none":
        if meter.get("metering"):
            raise EvalError("Model relay metering requires sandbox.network=relay")
        return [], args
    if remote is None and sys.platform != "linux":
        raise EvalError("The model-only Docker network requires a local Linux Docker host or an ssh:// sandbox.host")
    if mode == "relay":
        protocol = meter.get("metering", "anthropic-relay")
        if protocol not in RELAY_ENV:
            raise EvalError("Unsupported sandbox model relay")
        kwargs = {"protocol": protocol, "provider": meter.get("provider"),
                  "model_aliases": meter.get("model_aliases"), "capture": capture,
                  "block_web_search": block_web_search, "cache_key": cache_key}
        upstream = {key: os.environ[key] for key in UPSTREAM_ENV[protocol] if key in os.environ}
        child = stack.enter_context(local_metering(upstream, context.attempt_dir,
                                                   context.attempt_dir / "usage.json", **kwargs))
        url_key, token_keys = RELAY_ENV[protocol]
        port = urlsplit(child[url_key]).port
        if not port:
            raise EvalError("The model relay did not provide a local port")
        inherited.update({key: child[key] for key in token_keys})
    elif mode == "codex":
        if meter.get("metering"):
            raise EvalError("Model relay metering requires sandbox.network=relay")
        protocol, port = "codex", None
        if "OPENAI_API_KEY" in os.environ:
            inherited["OPENAI_API_KEY"] = os.environ["OPENAI_API_KEY"]
    else:
        raise EvalError(f"Unknown sandbox network: {mode}")
    if remote is not None:
        assert remote_dir is not None
        remote_script = f"{remote_dir}/model_network.py"
        remote_socket = f"{remote_dir}/model.sock"
        remote.upload_path(Path(sandbox_network.__file__), remote_dir, arcname="model_network.py")
        stack.enter_context(remote.remote_socket(remote_script, remote_socket, local_relay_port=port))
        mounts = bind(remote_socket, sandbox_network.SOCKET) + bind(remote_script, sandbox_network.SCRIPT)
        return mounts, ["python3", "-I", sandbox_network.SCRIPT, protocol, *args]
    endpoint = stack.enter_context(sandbox_network.model_socket(relay_port=port))
    mounts = bind(endpoint, sandbox_network.SOCKET) + bind(Path(sandbox_network.__file__), sandbox_network.SCRIPT)
    return mounts, ["python3", "-I", sandbox_network.SCRIPT, protocol, *args]


def checked_docker(args, *, timeout=30, **options):
    proc = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                          stdin=subprocess.DEVNULL, timeout=timeout, check=False, **options)
    if proc.returncode:
        raise EvalError(f"Docker {args[0]} failed: {proc.stderr.strip()[:2000]}")
    return proc.stdout.strip()


def docker_host(remote: RemoteHost | None = None, *, timeout=None):
    # Project just the required daemon fields: docker info can also contain proxy URLs, labels and registry details.
    template = ('{"id":{{json .ID}},"architecture":{{json .Architecture}},"cpus":{{json .NCPU}},'
                '"memory_bytes":{{json .MemTotal}},"kernel":{{json .KernelVersion}},'
                '"os_type":{{json .OSType}},"server_version":{{json .ServerVersion}}}')
    try:
        raw = (remote.docker(["info", "--format", template], timeout=10 if timeout is None else timeout)
               if remote is not None else checked_docker(["info", "--format", template], timeout=5 if timeout is None else timeout))
        data = json.loads(raw)
    except (OSError, EvalError, ValueError, TypeError, subprocess.SubprocessError):
        return None
    if not isinstance(data, dict) or not all(
            isinstance(data.get(key), str) and data[key].strip() for key in ("id", "architecture", "kernel")):
        return None
    if not all(type(data.get(key)) is int and data[key] > 0 for key in ("cpus", "memory_bytes")):
        return None
    receipt = {key: data[key] for key in ("architecture", "cpus", "memory_bytes", "kernel")}
    receipt["daemon_id_sha256"] = hashlib.sha256(data["id"].strip().encode()).hexdigest()
    for key in ("os_type", "server_version"):
        if isinstance(data.get(key), str) and data[key].strip():
            receipt[key] = data[key]
    return receipt


def resolve_device_gids(devices: list[str], mode: str, remote: RemoteHost | None) -> list[int]:
    if not devices or mode != "auto":
        return []
    if remote is not None:
        return remote.device_gids(devices)
    gids = []
    for path in devices:
        try:
            gids.append(os.stat(path).st_gid)
        except OSError as error:
            raise EvalError(f"Sandbox device unavailable on host: {path}") from error
    return list(dict.fromkeys(gids))


def phase_timeout(deadline, limit):
    if deadline is None:
        return limit
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired("Docker phase budget", limit)
    return min(limit, remaining)


def create_container(create, name, image, env, *, remote: RemoteHost | None = None, deadline=None, lease=None):
    def run_docker(args):
        options = {"timeout": phase_timeout(deadline, 30)} if deadline is not None else {}
        if lease is not None and args[0] == "create":
            from .resource_pool import lease_command

            return lease_command(lease.host, "docker-create", lease.identity, lease.token, args,
                                 timeout=options.get("timeout", 30), env=env)
        return remote.docker(args, **options) if remote is not None else checked_docker(args, env=env, **options)

    try:
        run_docker(create)
        return
    except EvalError as exc:
        if not re.search(r"(?:unknown flag|flag provided but not defined|unrecognized option):?\s+['\"]?--?pull\b",
                         str(exc), re.IGNORECASE):
            raise
    # Older clients have no --pull option. Check both ends of creation before running any code.
    if run_docker(["image", "inspect", "--format", "{{.Id}}", image]) != image:
        raise EvalError("The immutable Docker image is unavailable locally")
    legacy = create.copy()
    legacy.remove("--pull=never")
    run_docker(legacy)
    if run_docker(["inspect", "--format", "{{.Image}}", name]) != image:
        raise EvalError("The created container does not use the requested immutable Docker image")


def execute_container(create, name, image, env, timeout, stdin, stdout, stderr, outcome, clocks,
                      *, remote: RemoteHost | None = None, deadline=None, lease=None):
    def run_docker(args, **options):
        return remote.docker(args, **options) if remote is not None else checked_docker(args, **options)

    created = False
    try:
        create_container(create, name, image, env, remote=remote, deadline=deadline, lease=lease)
        created = True
        clocks["attached"] = time.monotonic()
        outcome["candidate_started"] = None
        try:
            attach = ["docker", "start", "--attach"]
            if stdin != subprocess.DEVNULL:
                attach.append("--interactive")
            limit = phase_timeout(deadline, timeout)
            if remote is not None and remote.transport:
                remote.transport.attach([*attach, name], None if stdin == subprocess.DEVNULL else stdin,
                                        stdout, stderr, limit)
            else:
                command = remote.ssh_argv([*attach, name]) if remote is not None else [*attach, name]
                subprocess.run(command, stdout=stdout, stderr=stderr, stdin=stdin, timeout=limit, check=False)
        except subprocess.TimeoutExpired:
            outcome["status"] = "timeout"
            return
        finally:
            clocks["detached"] = time.monotonic()
        options = {"timeout": phase_timeout(deadline, 30)} if deadline is not None else {}
        state = run_docker(["inspect", "--format", "{{.State.Status}} {{.State.ExitCode}} {{.State.Error}}", name], **options)
        status, _, details = state.partition(" ")
        code, _, start_error = details.partition(" ")
        if status == "created" and start_error:
            outcome["candidate_started"] = False
        elif status == "exited" and code.isdecimal():
            outcome["candidate_started"] = True
        if outcome["candidate_started"] is not True or start_error:
            raise EvalError(f"Docker did not report a completed command: {state[:2000]}")
        outcome["returncode"] = int(code)
    finally:
        if created or lease is None:
            try:
                options = {"timeout": 5} if deadline is not None else {}
                run_docker(["rm", "-f", name], **options)
            except (EvalError, OSError, subprocess.SubprocessError) as exc:
                if "no such container" not in str(exc).lower():
                    outcome["cleanup_error"] = str(exc)


def run_docker_phase(argv, files, context, phase, timeout, *, sandbox, artifact=None, meter=None,
                     pass_env=(), capture=None, cache_key=None, review_skills=(), review_base=None, deadline=None) -> dict:
    started = time.monotonic()
    clocks = {}
    outcome = {"argv": list(argv), "status": "exited", "returncode": None, "candidate_started": False}
    training_phase = None
    directory = context.attempt_dir
    try:
        image = sandbox.get("image")
        if phase not in ("candidate", "verifier", "reviewer") or not isinstance(image, str) or not IMAGE.fullmatch(image):
            raise EvalError("Docker phases require a supported phase and an immutable sha256 image ID")
        model_phase = phase in ("candidate", "reviewer")
        internet = phase == "candidate"
        mode = sandbox.get("network", "none") if model_phase else "none"
        host_spec = sandbox.get("host", "local")
        remote = sandbox.get("_host")
        if remote is None and host_spec != "local":
            remote = parse_remote_host(host_spec, remote_root=sandbox.get("remote_root"), relay_port=sandbox.get("relay_port"))
        if phase == "reviewer":
            from .resource_pool import NO_ACCELERATORS

            # Keep the lease token for fenced Docker creation and cleanup.
            sandbox = {**sandbox, "devices": [], "device_groups": "none", "_gpus": [], "_card_keys": [],
                       "env": {**sandbox.get("env", {}), **NO_ACCELERATORS}}
        devices = list(sandbox.get("devices", ()))
        device_groups = sandbox.get("device_groups", "none")
        extra_mounts = list(sandbox.get("mounts", ()))
        if remote is not None and extra_mounts:
            remote.check_mounts(extra_mounts)
        sandbox = policy.prepare(sandbox, remote)
        static_env = {**policy.cache_env(sandbox), **sandbox.get("env", {})}
        init_shell = sandbox.get("init_shell")
        name = f"capeval-{phase}-{uuid4().hex}"
        with ExitStack() as stack:
            stage = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="capeval-output-")))
            entries = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="capeval-entry-")))
            files = phase_files(files, context.config_dir, entries)
            args = command_args(argv, context, phase, files, artifact)
            if phase == "reviewer":
                args, _ = sandbox_network.fixed_cli_argv(args)
            outcome["argv"] = args
            env = {**phase_env(context, phase, timeout, artifact), **{
                key: value for key, value in static_env.items() if key.upper() != "CAP_EVAL_DIAGNOSTICS_FILE"
            }}
            candidate = getattr(context, "candidate", None) or {}
            if phase == "candidate" and "workflow_input" in candidate:
                adaptation = candidate["workflow_input"]
                env.update({key: command_args([value], context, phase, files, artifact)[0]
                            for key, value in adaptation.get("env", {}).items()})
                input_stdin = adaptation.get("stdin") == "prompt"
            else:
                input_stdin = model_phase and sandbox_network.native_stdin_cli(args) is not None
            # Only explicit non-credential values reach the candidate. Relay keys are replaced below.
            reserved = {key.upper() for key in env}
            inherited = {key: os.environ[key] for key in pass_env if phase == "candidate" and key in os.environ
                         and key.upper() not in reserved
                         and not key.upper().startswith(("ANTHROPIC_", "OPENAI_", "GOOGLE_", "GEMINI_"))}
            forwarded = sorted(inherited)
            settings = (meter or {}) if model_phase else {}
            host_subscription = settings.get("metering") == HOST_CODEX_SUBSCRIPTION
            if host_subscription and (phase != "candidate" or (remote is None and sys.platform != "linux")):
                raise EvalError("Host Codex requires a local Linux or SSH Docker controller.")
            if candidate.get("prompt_stdin") and candidate.get("harness") == "codex" and settings.get("metering") == "openai-relay":
                env["CAP_EVAL_CODEX_HTTP_RELAY"] = "1"
            remote_dir = stack.enter_context(remote.phase_dir(name)) if remote is not None else None
            if remote is not None:
                uid, gid = remote.remote_ids()
            else:
                uid, gid = (os.getuid(), os.getgid()) if hasattr(os, "getuid") else (65534, 65534)
            device_gids = resolve_device_gids(devices, device_groups, remote)
            launch_args = apply_init_shell(args, init_shell)
            network_kwargs = {}
            if internet and mode == "relay":
                network_kwargs["block_web_search"] = False
            if cache_key is not None:
                network_kwargs["cache_key"] = cache_key
            if remote is not None:
                network_kwargs.update(remote=remote, remote_dir=remote_dir)
            if host_subscription:
                from .codex_host import host_codex_broker
                from .codex_host_client import CLIENT, SOCKET

                socket_path = stack.enter_context(host_codex_broker(
                    name, context, capture, init_shell=init_shell, remote=remote, remote_dir=remote_dir))
                client = entries / "codex"
                client.write_text(Path(__file__).with_name("codex_host_client.py").read_text(encoding="utf-8"),
                                  encoding="utf-8", newline="\n")
                client.chmod(0o555)
                if remote:
                    remote.write_text(f"{remote_dir}/codex", client.read_text(encoding="utf-8"), mode="555")
                    client = f"{remote_dir}/codex"
                mounts = bind(socket_path, SOCKET) + bind(client, CLIENT)
                workspace_alias = context.workspace.resolve().as_posix()
                if not remote and workspace_alias != WORK:
                    mounts += bind(context.workspace, workspace_alias, writable=True)
                launch_args = apply_init_shell(launch_args, f'export PATH="{PurePosixPath(CLIENT).parent}:$PATH"')
                mode, internet = HOST_CODEX_SUBSCRIPTION, False
            else:
                mounts, launch_args = network_args(mode, launch_args, stack, context, settings, capture, inherited,
                                                   **network_kwargs)
            create = ["create", "--pull=never", "--name", name, "--network", "bridge" if internet else "none", "--read-only",
                      "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user", f"{uid}:{gid}",
                      *container_limit_flags(sandbox),
                      *policy.home_flags(sandbox, uid, gid),
                      *policy.cache_mount(stack, sandbox, uid, gid, remote=remote, remote_dir=remote_dir,
                                          scratch=directory),
                      *policy.passwd_flags(stack, sandbox, uid, gid, remote, remote_dir),
                      "--workdir", WORK if phase == "candidate" else "/tmp"]
            if "_lease_token" in sandbox:
                from .resource_pool import device_flags
                create += device_flags(sandbox)
            else:
                for device in devices:
                    create += ["--device", device]
            for extra_gid in device_gids:
                if extra_gid != gid:
                    create += ["--group-add", str(extra_gid)]
            for item in extra_mounts:
                create += bind(item["source"], item["target"], writable=False)
            if (group := sandbox.get("_distributed")) is not None:
                from .distributed import BROKER_PATH, CLIENT_PATH, training_broker
                endpoint, training_phase = stack.enter_context(training_broker(
                    group, context, phase, timeout, remote=remote, remote_dir=remote_dir))
                client = entries / "capeval-job"
                client.write_text(Path(__file__).with_name("job_client.py").read_text(encoding="utf-8"),
                                  encoding="utf-8", newline="\n")
                client.chmod(0o555)
                if remote:
                    remote.write_text(f"{remote_dir}/capeval-job", client.read_text(encoding="utf-8"), mode="555")
                    client = f"{remote_dir}/capeval-job"
                create += bind(endpoint, BROKER_PATH) + bind(client, CLIENT_PATH)
            stdin = subprocess.DEVNULL
            install = None
            if remote is not None:
                assert remote_dir is not None
                remote_work = f"{remote_dir}/workspace"
                remote_output = f"{remote_dir}/output"
                remote.upload_path(context.workspace, remote_work)
                remote.run(["mkdir", "-p", "-m", "700", remote_output], timeout=20)
                create += bind(remote_work, WORK, writable=phase == "candidate") + bind(remote_output, OUTPUT, writable=True)
                create += mounts
                for index, (source, target) in enumerate(files.values()):
                    remote_file_dir = f"{remote_dir}/entries/{index}"
                    remote.upload_path(source, remote_file_dir)
                    create += bind(f"{remote_file_dir}/{source.name}", target)
                if model_phase:
                    remote_prompt_dir = f"{remote_dir}/prompt"
                    remote.upload_path(context.prompt, remote_prompt_dir)
                    create += bind(f"{remote_prompt_dir}/{context.prompt.name}", env["CAP_EVAL_PROMPT_FILE"])
                    if input_stdin:
                        create.append("--interactive")
                        stdin = stack.enter_context(context.prompt.open("rb"))
                    if artifact is not None:
                        remote_artifact = f"{remote_dir}/artifact"
                        remote.upload_path(artifact, remote_artifact)
                        create += bind(remote_artifact, "/artifact")
                        install = skill_installation(getattr(context, "candidate", None), artifact, PurePosixPath(HOME))
                        if install is not None:
                            create += bind(remote_artifact, install.as_posix())
            else:
                create += bind(context.workspace, WORK, writable=phase == "candidate") + bind(stage, OUTPUT, writable=True)
                create += mounts
                for source, target in files.values():
                    create += bind(source, target)
                if model_phase:
                    create += bind(context.prompt, env["CAP_EVAL_PROMPT_FILE"])
                    if input_stdin:
                        create.append("--interactive")
                        stdin = stack.enter_context(context.prompt.open("rb"))
                    if artifact is not None:
                        create += bind(artifact, "/artifact")
                        install = skill_installation(getattr(context, "candidate", None), artifact, PurePosixPath(HOME))
                        if install is not None:
                            create += bind(artifact, install.as_posix())
            if phase == "reviewer":
                if review_base is not None:
                    source = review_base
                    if remote is not None:
                        source = f"{remote_dir}/review-original"
                        remote.upload_path(review_base, source)
                    create += bind(source, "/opt/capeval/original")
                for index, (path, skill) in enumerate(review_skills):
                    install_path = skill_installation(skill, path, PurePosixPath(HOME))
                    if install_path is None:
                        raise EvalError("The reviewer Skill could not be installed.")
                    source = path
                    if remote is not None:
                        source = f"{remote_dir}/review-skills/{index}"
                        remote.upload_path(path, source)
                    create += bind(source, install_path.as_posix())
            for key, value in env.items():
                create += ["--env", f"{key}={value}"]
            remote_env_file = None
            if inherited:
                if remote is not None:
                    assert remote_dir is not None
                    remote_env_file = f"{remote_dir}/phase.env"
                    if any(any(char in value for char in "\r\n\0") for value in inherited.values()):
                        raise EvalError("Forwarded environment values must occupy one env-file line.")
                    payload = "".join(f"{key}={value}\n" for key, value in inherited.items())
                    remote.write_text(remote_env_file, payload, mode="600")
                    create += ["--env-file", remote_env_file]
                else:
                    for key in inherited:
                        create += ["--env", key]  # Values, including trial tokens, stay out of CLI argv and logs.
            create += ["--entrypoint", launch_args[0], image, *launch_args[1:]]
            stdout = stack.enter_context((directory / f"{phase}.stdout.log").open("xb"))
            stderr = stack.enter_context((directory / f"{phase}.stderr.log").open("xb"))
            execution_options = {"deadline": deadline} if deadline is not None else {}
            if "_lease" in sandbox:
                execution_options["lease"] = sandbox["_lease"]
            execute_container(create, name, image, {**os.environ, **inherited}, timeout, stdin, stdout, stderr,
                              outcome, clocks, remote=remote, **execution_options)
            if remote is not None:
                assert remote_dir is not None
                verifier_exited = phase == "verifier" and outcome["status"] == "exited"
                if phase == "candidate":
                    try:
                        remote.download_dir(f"{remote_dir}/workspace", context.workspace)
                    except (EvalError, OSError, subprocess.SubprocessError) as exc:
                        outcome["failure_phase"] = "read_delivery"
                        outcome["delivery_error"] = str(exc)
                    try:
                        remote.download_file(f"{remote_dir}/output/diagnostics.json", stage / "diagnostics.json",
                                             max_bytes=MAX_DIAGNOSTICS)
                    except (EvalError, OSError, subprocess.SubprocessError) as exc:
                        outcome["diagnostics_warning"] = str(exc)
                elif verifier_exited:
                    try:
                        remote.download_file(f"{remote_dir}/output/verdict.json", stage / "verdict.json", max_bytes=MAX_RECEIPT)
                    except (EvalError, OSError, subprocess.SubprocessError) as exc:
                        outcome["receipt_error"] = str(exc)
                if phase == "candidate" or verifier_exited:
                    try:
                        remote.download_file(f"{remote_dir}/output/usage.json", stage / "usage.json", max_bytes=MAX_RECEIPT)
                    except (EvalError, OSError, subprocess.SubprocessError) as exc:
                        field = "self_report_error" if phase == "candidate" else "usage_error"
                        outcome[field] = str(exc)
            outcome["isolation"] = {"engine": "docker", "image": image, "network": mode,
                                    "workspace": "read-write" if phase == "candidate" else "read-only",
                                    "home": "per-phase", "filesystem": "explicit-mounts"}
            if "_limits" in sandbox:
                outcome["isolation"]["limits"] = sandbox["_limits"]
                if "_retained_cache" in sandbox:
                    outcome["isolation"]["retained_cache"] = sandbox["_retained_cache"]
            if remote is not None:
                outcome["isolation"]["host_mode"] = "ssh"
                outcome["isolation"]["remote_host_sha256"] = remote.host_digest
            if devices:
                outcome["isolation"]["devices"] = devices
            if sandbox.get("_gpus"):
                outcome["isolation"]["devices"] = list(sandbox["_gpus"])
            if extra_mounts:
                outcome["isolation"]["mounts"] = [item["target"] for item in extra_mounts]
            if init_shell:
                outcome["isolation"]["init_shell"] = hashlib.sha256(init_shell.encode("utf-8")).hexdigest()
            remaining = None if deadline is None else deadline - time.monotonic()
            host = docker_host(remote) if remaining is None else docker_host(remote, timeout=min(5, remaining)) if remaining > 0 else None
            if host:
                outcome["isolation"]["docker_host"] = host
            if phase == "candidate":
                outcome["isolation"]["internet"] = "docker-bridge" if internet else "none"
                outcome["isolation"]["web_search"] = "disabled" if host_subscription else "allowed"
                outcome["isolation"]["forwarded_env"] = forwarded
                if install is not None:
                    outcome["skill_installation"] = {"harness": context.candidate["harness"], "name": install.name,
                                                     "path": install.as_posix(), "method": "read-only-bind",
                                                     "trigger_status": "unknown"}
                try:
                    if (receipt := stage / "diagnostics.json").exists() or receipt.is_symlink():
                        write_json(directory / "candidate-diagnostics.json", read_candidate_diagnostics(receipt))
                except (OSError, ValueError, EvalError, RecursionError) as exc:
                    outcome["diagnostics_warning"] = str(exc)
                try:
                    output_receipt(stage / "usage.json", directory / "candidate-reported-usage.json", self_report=True)
                except (OSError, ValueError, EvalError, RecursionError) as exc:
                    outcome["self_report_error"] = str(exc)
            elif phase == "verifier" and outcome["status"] == "exited":
                output_receipt(stage / "verdict.json", directory / "verdict.json")
                try:
                    output_receipt(stage / "usage.json", directory / "verifier-usage.json")
                except (OSError, ValueError, EvalError, RecursionError) as exc:
                    outcome["usage_error"] = str(exc)
    except TrainingBrokerError as exc:
        outcome["phase_infra_error"] = str(exc)
    except (AttributeError, OSError, ValueError, EvalError, subprocess.SubprocessError, RecursionError) as exc:
        if outcome["returncode"] is not None or outcome["status"] == "timeout":
            outcome.setdefault("post_execution_error", str(exc))
        else:
            outcome.update(status="start_error", reason=str(exc))
    if training_phase is not None and training_phase.infrastructure_error:
        outcome["phase_infra_error"] = training_phase.infrastructure_error
    if phase != "candidate":
        outcome.pop("candidate_started", None)
    finished = time.monotonic()
    outcome["duration_seconds"] = round(finished - started, 3)
    if phase == "candidate" and "detached" in clocks:
        outcome.update(setup_seconds=round(clocks["attached"] - started, 3),
                       agent_wall_seconds=round(clocks["detached"] - clocks["attached"], 3),
                       teardown_seconds=round(finished - clocks["detached"], 3))
    return outcome
