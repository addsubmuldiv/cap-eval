"""Run each command phase in a fresh, network-disabled Docker container."""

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

from . import sandbox_network
from .harness import skill_installation
from .metering import local_metering
from .storage import EvalError, checked_mode, copy_pinned, read_json, write_json
from .trials import validate_usage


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


def bind(source: Path, destination: str, *, writable: bool = False) -> list[str]:
    # Docker uses CSV for --mount. Quoting the complete field preserves commas in paths.
    fields = ["type=bind", "src=" + str(source.absolute()), "dst=" + destination]
    if not writable:
        fields.append("readonly")
    value = io.StringIO()
    csv.writer(value, lineterminator="\n").writerow(fields)
    return ["--mount", value.getvalue().rstrip("\n")]


def phase_files(files: list[dict], config_dir: Path, staging: Path) -> dict[Path, tuple[Path, str]]:
    locations = {}
    for index, pinned in enumerate(files):
        host = (config_dir / pinned["path"]).resolve(strict=True)
        if not stat.S_ISREG(checked_mode(host)):
            raise EvalError(f"Expected a regular pinned phase file: {host}")
        copy = staging / str(index) / host.name
        copy_pinned(host, copy, pinned["sha256"])
        if host.is_relative_to(config_dir):
            relative = host.relative_to(config_dir).as_posix()
            target = f"{ROOT}/{relative}"
        else:
            group = hashlib.sha256(str(host.parent).encode()).hexdigest()[:24]
            target = f"/opt/capeval/external/{group}/{host.name}"
        locations[host] = (copy, target)
    return locations


def command_args(argv, context, phase, locations, artifact):
    markers = {
        "{workspace}": WORK, "{attempt_dir}": OUTPUT,
        "{usage}": f"{OUTPUT}/usage.json", "{verdict}": f"{OUTPUT}/verdict.json",
        "{root}": ROOT, "{config_dir}": ROOT,
    }
    if phase == "candidate":
        markers["{prompt}"] = "/prompt/" + context.prompt.name
        if artifact is not None:
            markers["{artifact}"] = "/artifact"
    args = []
    for arg in argv:
        if arg == "{python}":
            args.append("python3")
            continue
        portable = arg.replace("{root}", str(context.config_dir)).replace("{config_dir}", str(context.config_dir))
        # Only argv words corresponding to an explicitly pinned file are mapped to host inputs.
        if portable and "\n" not in portable:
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
        "CAP_EVAL_CANDIDATE_ID": context.slot.candidate_id, "CAP_EVAL_REPEAT": str(context.slot.repeat),
        "CAP_EVAL_TIMEOUT_SECONDS": str(timeout),
    }
    # Suppress proxy injection by the Docker client when its user configuration contains proxies.
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "FTP_PROXY", "NO_PROXY"):
        env[name] = env[name.lower()] = ""
    if phase == "candidate":
        env["CAP_EVAL_PROMPT_FILE"] = "/prompt/" + context.prompt.name
        if artifact is not None:
            env["CAP_EVAL_ARTIFACT"] = "/artifact"
    return env


def network_args(mode, args, stack, context, meter, capture, inherited, *, cache_key=None):
    if mode == "none":
        if meter.get("metering"):
            raise EvalError("Model relay metering requires sandbox.network=relay")
        return [], args
    if sys.platform != "linux":
        raise EvalError("The model-only Docker network requires a local Linux Docker host")
    if mode == "relay":
        protocol = meter.get("metering", "anthropic-relay")
        if protocol not in RELAY_ENV:
            raise EvalError("Unsupported sandbox model relay")
        kwargs = {"protocol": protocol, "provider": meter.get("provider"),
                  "model_aliases": meter.get("model_aliases"), "capture": capture,
                  "block_web_search": True, "cache_key": cache_key}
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
    endpoint = stack.enter_context(sandbox_network.model_socket(relay_port=port))
    mounts = bind(endpoint, sandbox_network.SOCKET) + bind(Path(sandbox_network.__file__), sandbox_network.SCRIPT)
    return mounts, ["python3", "-I", sandbox_network.SCRIPT, protocol, *args]


def checked_docker(args, *, timeout=30, **options):
    proc = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                          stdin=subprocess.DEVNULL, timeout=timeout, check=False, **options)
    if proc.returncode:
        raise EvalError(f"Docker {args[0]} failed: {proc.stderr.strip()[:2000]}")
    return proc.stdout.strip()


def docker_host():
    # Project just the required daemon fields: docker info can also contain proxy URLs, labels and registry details.
    template = ('{"id":{{json .ID}},"architecture":{{json .Architecture}},"cpus":{{json .NCPU}},'
                '"memory_bytes":{{json .MemTotal}},"kernel":{{json .KernelVersion}},'
                '"os_type":{{json .OSType}},"server_version":{{json .ServerVersion}}}')
    try:
        data = json.loads(checked_docker(["info", "--format", template], timeout=5))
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


def create_container(create, name, image, env):
    try:
        checked_docker(create, env=env)
        return
    except EvalError as exc:
        if not re.search(r"(?:unknown flag|flag provided but not defined|unrecognized option):?\s+['\"]?--?pull\b",
                         str(exc), re.IGNORECASE):
            raise
    # Older clients have no --pull option. Check both ends of creation before running any code.
    if checked_docker(["image", "inspect", "--format", "{{.Id}}", image], env=env) != image:
        raise EvalError("The immutable Docker image is unavailable locally")
    legacy = create.copy()
    legacy.remove("--pull=never")
    checked_docker(legacy, env=env)
    if checked_docker(["inspect", "--format", "{{.Image}}", name], env=env) != image:
        raise EvalError("The created container does not use the requested immutable Docker image")


def execute_container(create, name, image, env, timeout, stdin, stdout, stderr, outcome, clocks):
    created = False
    try:
        create_container(create, name, image, env)
        created = True
        clocks["attached"] = time.monotonic()
        try:
            attach = ["docker", "start", "--attach"]
            if stdin != subprocess.DEVNULL:
                attach.append("--interactive")
            subprocess.run([*attach, name], stdout=stdout, stderr=stderr, stdin=stdin, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            outcome["status"] = "timeout"
            return
        finally:
            clocks["detached"] = time.monotonic()
        state = checked_docker(["inspect", "--format", "{{.State.Status}} {{.State.ExitCode}} {{.State.Error}}", name])
        status, _, details = state.partition(" ")
        code = details.partition(" ")[0]
        if status != "exited" or not code.isdecimal():
            raise EvalError(f"Docker did not report a completed command: {state[:2000]}")
        outcome["returncode"] = int(code)
    finally:
        try:
            checked_docker(["rm", "-f", name])
        except EvalError as exc:
            if created or "no such container" not in str(exc).lower():
                raise


def run_docker_phase(argv, files, context, phase, timeout, *, sandbox, artifact=None, meter=None,
                     pass_env=(), capture=None, cache_key=None) -> dict:
    started = time.monotonic()
    clocks = {}
    outcome = {"argv": list(argv), "status": "exited", "returncode": None}
    directory = context.attempt_dir
    try:
        image = sandbox.get("image")
        if phase not in ("candidate", "verifier") or not isinstance(image, str) or not IMAGE.fullmatch(image):
            raise EvalError("Docker phases require a candidate or verifier and an immutable sha256 image ID")
        mode = sandbox.get("network", "none") if phase == "candidate" else "none"
        name = f"capeval-{phase}-{uuid4().hex}"
        uid, gid = (os.getuid(), os.getgid()) if hasattr(os, "getuid") else (65534, 65534)
        with ExitStack() as stack:
            stage = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="capeval-output-")))
            entries = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="capeval-entry-")))
            files = phase_files(files, context.config_dir, entries)
            args = command_args(argv, context, phase, files, artifact)
            if phase == "candidate":
                args, web_search = sandbox_network.fixed_cli_argv(args)
            outcome["argv"] = args
            env = phase_env(context, phase, timeout, artifact)
            # Only explicit non-credential values reach the candidate. Relay keys are replaced below.
            reserved = {key.upper() for key in env}
            inherited = {key: os.environ[key] for key in pass_env if phase == "candidate" and key in os.environ
                         and key.upper() not in reserved
                         and not key.upper().startswith(("ANTHROPIC_", "OPENAI_", "GOOGLE_", "GEMINI_"))}
            forwarded = sorted(inherited)
            settings = (meter or {}) if phase == "candidate" else {}
            network_kwargs = {"cache_key": cache_key} if cache_key is not None else {}
            mounts, args = network_args(mode, args, stack, context, settings, capture, inherited, **network_kwargs)
            if phase == "candidate" and mode == "relay" and web_search == "unverified-custom-command":
                web_search = "disabled-by-host-relay"
            create = ["create", "--pull=never", "--name", name, "--network", "none", "--read-only",
                      "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=1024", "--user", f"{uid}:{gid}",
                      "--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777",
                      "--tmpfs", f"{HOME}:rw,nosuid,nodev,mode=0700,uid={uid},gid={gid}",
                      "--workdir", WORK if phase == "candidate" else "/tmp"]
            create += bind(context.workspace, WORK, writable=phase == "candidate") + bind(stage, OUTPUT, writable=True)
            create += mounts
            for source, target in files.values():
                create += bind(source, target)
            stdin = subprocess.DEVNULL
            install = None
            if phase == "candidate":
                create += bind(context.prompt, env["CAP_EVAL_PROMPT_FILE"])
                if web_search != "unverified-custom-command":
                    create.append("--interactive")
                    stdin = stack.enter_context(context.prompt.open("rb"))
                if artifact is not None:
                    create += bind(artifact, "/artifact")
                    install = skill_installation(getattr(context, "candidate", None), artifact, PurePosixPath(HOME))
                    if install is not None:
                        create += bind(artifact, install.as_posix())
            for key, value in env.items():
                create += ["--env", f"{key}={value}"]
            for key in inherited:
                create += ["--env", key]  # Values, including trial tokens, stay out of CLI argv and logs.
            create += ["--entrypoint", args[0], image, *args[1:]]
            stdout = stack.enter_context((directory / f"{phase}.stdout.log").open("xb"))
            stderr = stack.enter_context((directory / f"{phase}.stderr.log").open("xb"))
            execute_container(create, name, image, {**os.environ, **inherited}, timeout, stdin, stdout, stderr,
                              outcome, clocks)
            outcome["isolation"] = {"engine": "docker", "image": image, "network": mode,
                                    "workspace": "read-write" if phase == "candidate" else "read-only",
                                    "home": "per-phase", "filesystem": "explicit-mounts"}
            if host := docker_host():
                outcome["isolation"]["docker_host"] = host
            if phase == "candidate":
                outcome["isolation"]["web_search"] = web_search
                outcome["isolation"]["forwarded_env"] = forwarded
                if install is not None:
                    outcome["skill_installation"] = {"harness": context.candidate["harness"], "name": install.name,
                                                     "path": install.as_posix(), "method": "read-only-bind",
                                                     "trigger_status": "unknown"}
                try:
                    output_receipt(stage / "usage.json", directory / "candidate-reported-usage.json", self_report=True)
                except (OSError, ValueError, EvalError, RecursionError) as exc:
                    outcome["self_report_error"] = str(exc)
            elif outcome["status"] == "exited":
                output_receipt(stage / "verdict.json", directory / "verdict.json")
                output_receipt(stage / "usage.json", directory / "verifier-usage.json")
    except (AttributeError, OSError, ValueError, EvalError, subprocess.SubprocessError, RecursionError) as exc:
        outcome.update(status="start_error", reason=str(exc))
    finished = time.monotonic()
    outcome["duration_seconds"] = round(finished - started, 3)
    if phase == "candidate" and "detached" in clocks:
        outcome.update(setup_seconds=round(clocks["attached"] - started, 3),
                       agent_wall_seconds=round(clocks["detached"] - clocks["attached"], 3),
                       teardown_seconds=round(finished - clocks["detached"], 3))
    return outcome
