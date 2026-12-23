from __future__ import annotations

import platform
import posixpath
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

import yaml

from ..accounting.pricing import load_prices, validate_prices
from ..accounting.usage import HOST_CODEX_SUBSCRIPTION, subscription_gateway, usage_settings
from ..native_harness import skill_installation, skill_name
from ..report_columns import overview_columns
from ..storage import EvalError, copy_pinned, file_digest, json_digest, path_digest, read_json, write_json
from ..yaml_config import ConfigLoader


SCHEMA_VERSION = 1
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")


@dataclass(frozen=True)
class Plan:
    config_dir: Path
    manifest: dict
    sources: dict[Path, tuple[Path | None, str]]
    schedule_defaulted: bool = False
    report_agent: dict | None = None


def load_mapping(path: Path) -> dict:
    try:
        value = yaml.load(path.read_text(encoding="utf-8-sig"), Loader=ConfigLoader)
    except (OSError, UnicodeError, TypeError, yaml.YAMLError) as exc:
        raise EvalError(f"Cannot read configuration {path}: {exc}") from exc
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise EvalError(f"Expected a mapping with string keys in {path}")
    return value


def nonempty(value, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise EvalError(f"{label} must be a nonempty string")
    return value


def bounded_int(value, label: str, minimum: int = 1) -> int:
    if type(value) is not int or value < minimum:
        raise EvalError(f"{label} must be an integer at least {minimum}")
    return value


def metadata(value, label: str) -> dict:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise EvalError(f"{label} must be a mapping with string keys")
    try:
        json_digest(value)
    except (TypeError, ValueError, RecursionError) as exc:
        raise EvalError(f"{label} must contain JSON-compatible values") from exc
    return value


def entries(value, label: str) -> list[dict]:
    if not isinstance(value, list) or not value:
        raise EvalError(f"{label} must be a nonempty list")
    known = set()
    for entry in value:
        if not isinstance(entry, dict):
            raise EvalError(f"Each {label} entry must be a mapping")
        identifier = nonempty(entry.get("id"), f"{label} id")
        if (not SAFE_ID.fullmatch(identifier) or identifier.endswith(".")
                or PureWindowsPath(identifier).is_reserved()):
            raise EvalError(f"Invalid {label} id: {identifier}. Use ASCII letters/digits, hyphens, underscores or dots; start with a letter/digit, up to 80 characters, no trailing dot or Windows reserved name (e.g. word-count).")
        if identifier.casefold() in known:
            raise EvalError(f"Duplicate {label} id: {identifier}")
        known.add(identifier.casefold())
    return value


def command(value, label: str) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not value:
        raise EvalError(f"{label} must be a nonempty list of command arguments")
    nonempty(value[0], label)
    if any(not isinstance(arg, str) or "\0" in arg for arg in value):
        raise EvalError(f"{label} must contain only strings without NUL bytes")
    return value


def workflow_input(value, label):
    """Launch-side adaptation; the candidate need not import CapEval."""
    if not isinstance(value, dict) or value.keys() - {"stdin", "prompt_file", "env"}:
        raise EvalError(f"{label} accepts stdin, prompt_file and env")
    result = dict(value)
    if "stdin" in result and result["stdin"] != "prompt":
        raise EvalError(f"{label}.stdin must be prompt")
    if "prompt_file" in result:
        name = nonempty(result["prompt_file"], f"{label}.prompt_file")
        if any(not SAFE_ID.fullmatch(part) or part.endswith(".") or PureWindowsPath(part).is_reserved()
               for part in name.split("/")):
            raise EvalError(f"{label}.prompt_file must be a safe workspace-relative file path (e.g. task.md or inputs/task.md)")
    if "env" in result:
        env = result["env"]
        if not isinstance(env, dict):
            raise EvalError(f"{label}.env must map environment names to string values")
        protected = {"PATH", "PATHEXT", "HOME", "USERPROFILE", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "APPDATA", "LOCALAPPDATA", "TMP", "TEMP", "TMPDIR", "SYSTEMROOT", "COMSPEC", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "FTP_PROXY"}
        for name, val in env.items():
            if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name)
                    or not isinstance(val, str) or any(c in val for c in "\r\n\0")
                    or name.upper() in protected or name.upper().startswith(("CAP_EVAL_", "XDG_", "OPENAI_", "ANTHROPIC_", "GEMINI_", "GOOGLE_"))
                    or re.search(r"(?i)(api[_-]?key|token|password|secret|credential|auth)", name)):
                raise EvalError(f"{label}.env accepts non-credential, non-runtime environment variables with single-line string values")
            if "{prompt_text}" in val:
                raise EvalError(f"{label}.env: use {{prompt}} for a prompt file, not prompt_text")
    return result


def expand_root(arg: str, config_dir: Path) -> str:
    return arg.replace("{config_dir}", str(config_dir)).replace("{root}", str(config_dir))


def command_files(argv: list[str] | None, config_dir: Path) -> list[dict]:
    files = {}
    for arg in argv or []:
        try:
            path = Path(expand_root(arg, config_dir))
            if path.is_absolute() and path.is_file():
                relpath = path.relative_to(config_dir) if path.is_relative_to(config_dir) else path
                files[relpath.as_posix()] = file_digest(path)
        except OSError:
            # A command argument may be a literal, including multiline source code.
            if arg.startswith(("{root}", "{config_dir}")):
                raise
    return [{"path": name, "sha256": digest} for name, digest in sorted(files.items())]


def register_input(sources: dict, value, base: Path, prefix: Path, *, directory: bool) -> dict:
    label = str(prefix)
    source = (base / nonempty(value, label)).resolve()
    if not (source.is_dir() if directory else source.is_file()):
        kind = "a directory" if directory else "a file"
        raise EvalError(f"{label} must refer to {kind}: {source}")
    destination = prefix if directory else prefix / source.name
    digest = path_digest(source)
    sources[destination] = (source, digest)
    return {"path": destination.as_posix(), "sha256": digest}


def pinned_files(value, config_dir: Path, sources: dict, prefix: Path = Path("controls")) -> list[dict]:
    if not isinstance(value, list):
        raise EvalError("pinned_files must be a list of file paths")
    files = []
    known = set()
    for index, entry in enumerate(value, 1):
        reference = Path(nonempty(entry, "pinned_files entry"))
        original = (config_dir / reference).resolve()
        if original in known:
            raise EvalError(f"Duplicate pinned file: {reference}")
        known.add(original)
        pinned = register_input(sources, entry, config_dir, prefix / str(index), directory=False)
        files.append({"path": reference.as_posix(), "sha256": pinned["sha256"], "snapshot": pinned["path"]})
    return files


def task_documents(config: dict, config_dir: Path) -> tuple[dict, Path]:
    if "suite" not in config:
        return config, config_dir
    if "tasks" in config:
        raise EvalError("Specify either tasks or suite")
    suite_path = (config_dir / nonempty(config["suite"], "suite")).resolve()
    suite = load_mapping(suite_path)
    if type(suite.get("schema_version", 1)) is not int or suite.get("schema_version", 1) != 1:
        raise EvalError("Unsupported suite schema_version")
    return suite, suite_path.parent


def command_name(program):
    return PurePosixPath(program.replace("\\", "/")).name.lower().removesuffix(".exe")


def env_program_index(argv):
    for index, word in enumerate(argv[1:], 1):
        if word == "--":
            return index + 1 if index + 1 < len(argv) else None
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", word, re.DOTALL):
            continue
        return index if not word.startswith("-") else None
    return None


def interpreter_options(argv):
    """Yield options that affect the script operand in supported interpreter commands."""
    name = command_name(argv[0])
    is_python = name == "{python}" or bool(re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?", name))
    is_shell = name in {"sh", "bash", "dash"}
    if not (is_python or is_shell or name in {"node", "nodejs", "perl", "ruby"}):
        return
    options = iter(enumerate(argv[1:], 1))
    for index, word in options:
        if word == "--":
            if script := next(options, None):
                yield "script", *script
            return
        if not word.startswith("-") or word == "-":
            yield "script", index, word
            return
        if is_python:
            if word in {"-W", "-X"}:
                next(options, None)
            elif re.fullmatch(r"-[bBEiIOPqsSuvx]+", word):
                if "I" in word:
                    yield "isolated", index, word
            elif word.startswith(("-m", "-c")):
                yield "python_inline", index, word
                return
            elif not word.startswith(("-W", "-X")):
                yield "unsupported", index, word
                return
        elif is_shell:
            if word in {"-o", "-O"}:
                next(options, None)
            elif re.fullmatch(r"-[abcefhiklmnprstuvxBECPT]+", word):
                if "c" in word:
                    return  # Inline source supplied by the project.
            else:
                yield "unsupported", index, word
                return
        elif word in {"-e", "--eval"} or word.startswith("--eval="):
            return
        elif name in {"node", "nodejs"} and word in {"--no-warnings", "--enable-source-maps", "--trace-warnings"}:
            continue
        elif name in {"perl", "ruby"} and (word == "-I" or word.startswith("-I")):
            yield "include_path", index, next(options, (index, ""))[1] if word == "-I" else word[2:]
        elif name not in {"perl", "ruby"} or not re.fullmatch(r"-[wnTW]+", word):
            yield "unsupported", index, word
            return


def checked_verifier_entry(argv: list[str] | None) -> list[str] | None:
    """Keep the Docker verifier's executable and source separate from its submission."""
    if not argv:
        return argv
    program, *args = argv
    path_error = "The Docker verifier must run code from its image or a private pinned file outside the workspace"
    wrapper_error = "Put the Docker verifier's launch wrapper or unsupported options in a private pinned script"

    def check_path(value, *, allow_image_command=False):
        # Check the effective paths inside the container, including normalized dot components.
        path = value.replace("{workspace}", "/workspace").replace("{attempt_dir}", "/output")
        path = path.replace("{root}", "/opt/capeval/entry").replace("{config_dir}", "/opt/capeval/entry")
        path = path.replace("{verdict}", "/output/verdict.json").replace("{usage}", "/output/usage.json")
        if path.startswith("/"):
            path = posixpath.normpath("/" + path.lstrip("/"))
            if any(path == root or path.startswith(root + "/") for root in ("/workspace", "/output", "/tmp")):
                raise EvalError(path_error)
            return
        if Path(path).is_absolute() or (allow_image_command and "/" not in path and "\\" not in path and "{" not in path):
            return
        raise EvalError(path_error)

    name = command_name(program)
    if program != "{python}":
        check_path(program, allow_image_command=True)
    if name == "env":
        index = env_program_index(argv)
        if index is None:
            raise EvalError(wrapper_error)
        for assignment in argv[1:index]:
            key = assignment.partition("=")[0]
            if key in {"PATH", "PYTHONPATH", "PYTHONHOME", "ENV", "BASH_ENV", "NODE_OPTIONS", "PERL5OPT", "RUBYOPT"} or key.startswith("LD_"):
                raise EvalError(wrapper_error)
        return [*argv[:index], *checked_verifier_entry(argv[index:])]
    if name in {"timeout", "nice", "nohup", "stdbuf", "time", "setsid", "taskset", "ionice", "chrt", "chroot",
                "busybox", "tini", "dumb-init", "xargs", "su", "sudo", "runuser", "setpriv"}:
        raise EvalError(wrapper_error)

    isolated = False
    for kind, _, word in interpreter_options(argv):
        if kind in ("script", "include_path"):
            check_path(word)
        elif kind == "isolated":
            isolated = True
        elif kind == "python_inline":
            return argv if isolated else [program, "-I", *args]
        elif kind == "unsupported":
            raise EvalError(wrapper_error)
    return argv


def normalize_sandbox(sandbox, prefix: Path, *, require_image=True) -> dict:
    from ..sandbox.remote_docker import parse_remote_host, validate_posix_path

    allowed_keys = {
        "image", "network", "host", "remote_root", "relay_port",
        "devices", "device_groups", "mounts", "env", "init_shell",
        "shm_size", "pids_limit", "tmpfs_exec", "container",
    }
    if not isinstance(sandbox, dict):
        raise EvalError(f"{prefix} sandbox must be a mapping")
    if unknown := sandbox.keys() - allowed_keys:
        raise EvalError(f"{prefix} unsupported sandbox fields: {', '.join(sorted(map(str, unknown)))}")
    if require_image and not re.fullmatch(r"sha256:[0-9a-f]{64}", str(sandbox.get("image", ""))):
        raise EvalError(f"{prefix} sandbox.image needs an immutable Docker image ID (sha256:...)")
    if sandbox.get("network", "none") not in ("none", "codex", "relay"):
        raise EvalError(f"{prefix} sandbox.network must be none, codex, or relay")
    normalized: dict = {"network": sandbox.get("network", "none")}
    if require_image:
        normalized["image"] = sandbox["image"]
    host = sandbox.get("host", "local")
    if host != "local":
        if not isinstance(host, str) or not host.startswith("ssh://"):
            raise EvalError(f"{prefix} sandbox.host must be 'local' or an ssh://[user@]host[:port] URL")
        parse_remote_host(host, remote_root=sandbox.get("remote_root"), relay_port=sandbox.get("relay_port"))
        normalized["host"] = host
        if "remote_root" in sandbox:
            normalized["remote_root"] = validate_posix_path(sandbox["remote_root"], f"{prefix} sandbox.remote_root")
        if "relay_port" in sandbox:
            normalized["relay_port"] = sandbox["relay_port"]
    elif "remote_root" in sandbox or "relay_port" in sandbox:
        raise EvalError(f"{prefix} sandbox remote_root/relay_port require an ssh:// sandbox.host")
    if "devices" in sandbox:
        devices = sandbox["devices"]
        if not isinstance(devices, list) or not all(isinstance(item, str) for item in devices):
            raise EvalError(f"{prefix} sandbox.devices must be a list of /dev/... paths")
        cleaned = []
        for item in devices:
            path = validate_posix_path(item, f"{prefix} sandbox.devices")
            if not path.startswith("/dev/"):
                raise EvalError(f"{prefix} sandbox.devices entries must live under /dev/: {item}")
            if path in cleaned:
                raise EvalError(f"{prefix} sandbox.devices contains a duplicate device: {path}")
            cleaned.append(path)
        if cleaned:
            normalized["devices"] = cleaned
    if "device_groups" in sandbox:
        mode = sandbox["device_groups"]
        if mode not in ("none", "auto"):
            raise EvalError(f"{prefix} sandbox.device_groups must be 'none' or 'auto'")
        if mode == "auto":
            normalized["device_groups"] = "auto"
    if "mounts" in sandbox:
        mounts = sandbox["mounts"]
        if not isinstance(mounts, list):
            raise EvalError(f"{prefix} sandbox.mounts must be a list of read-only bind mappings")
        reserved_targets = (
            PurePosixPath("/workspace"), PurePosixPath("/output"), PurePosixPath("/prompt"),
            PurePosixPath("/artifact"), PurePosixPath("/opt/capeval"), PurePosixPath("/home/capeval"),
            PurePosixPath("/run/capeval-model.sock"),
        )
        cleaned_mounts = []
        seen_targets = set()
        for item in mounts:
            if not isinstance(item, dict) or item.keys() - {"source", "target", "readonly"}:
                raise EvalError(f"{prefix} sandbox.mounts entries accept only source, target, readonly")
            if item.get("readonly", True) is not True:
                raise EvalError(f"{prefix} sandbox.mounts must be read-only")
            source = validate_posix_path(item.get("source"), f"{prefix} sandbox.mounts.source")
            target = validate_posix_path(item.get("target"), f"{prefix} sandbox.mounts.target")
            target_path = PurePosixPath(target)
            if target in seen_targets or any(
                target_path == reserved or target_path.is_relative_to(reserved) or reserved.is_relative_to(target_path)
                for reserved in reserved_targets
            ):
                raise EvalError(f"{prefix} sandbox.mounts target conflicts with a reserved path: {target}")
            seen_targets.add(target)
            cleaned_mounts.append({"source": source, "target": target, "readonly": True})
        if cleaned_mounts:
            normalized["mounts"] = cleaned_mounts
    if "env" in sandbox:
        env = sandbox["env"]
        if not isinstance(env, dict):
            raise EvalError(f"{prefix} sandbox.env must be a string mapping")
        blocked_names = {
            "HOME", "USER", "LOGNAME", "TMPDIR", "TMP", "TEMP", "CODEX_HOME", "CLAUDE_CONFIG_DIR",
            "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "FTP_PROXY", "NO_PROXY",
        }
        cleaned_env = {}
        for key, value in env.items():
            if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key) or not isinstance(value, str):
                raise EvalError(f"{prefix} sandbox.env requires valid environment variable names and string values")
            if "\0" in value:
                raise EvalError(f"{prefix} sandbox.env contains a NUL in {key}")
            upper = key.upper()
            if upper in blocked_names or upper.startswith(("CAP_EVAL_", "ANTHROPIC_", "OPENAI_", "GOOGLE_", "GEMINI_")):
                raise EvalError(f"{prefix} sandbox.env cannot override reserved variable: {key}")
            cleaned_env[key] = value
        if cleaned_env:
            normalized["env"] = cleaned_env
    if "init_shell" in sandbox:
        normalized["init_shell"] = nonempty(sandbox["init_shell"], f"{prefix} sandbox.init_shell")
    if "container" in sandbox:
        from ..sandbox.runtime_defaults import options, LEGACY
        normalized["container"] = options(sandbox)
        sandbox = {k: v for k, v in sandbox.items() if k not in LEGACY}
    if "shm_size" in sandbox:
        size = sandbox["shm_size"]
        if not isinstance(size, str) or not re.fullmatch(r"[1-9][0-9]*[bkmgBKMG]?", size):
            raise EvalError(f"{prefix} sandbox.shm_size must be a valid Docker size such as '1g'")
        normalized["shm_size"] = size
    if "pids_limit" in sandbox:
        limit = bounded_int(sandbox["pids_limit"], f"{prefix} sandbox.pids_limit", 64)
        if limit > 65536:
            raise EvalError(f"{prefix} sandbox.pids_limit must be at most 65536")
        normalized["pids_limit"] = limit
    if "tmpfs_exec" in sandbox:
        if type(sandbox["tmpfs_exec"]) is not bool:
            raise EvalError(f"{prefix} sandbox.tmpfs_exec must be a boolean")
        normalized["tmpfs_exec"] = sandbox["tmpfs_exec"]
    return normalized


def freeze_reviewer(spec, task_rubric, base, prefix, sources):
    from ..sandbox.command_sandbox import phase_target

    root = prefix / "reviewer"
    rubrics = [spec["rubric"]] + ([task_rubric] if task_rubric else [])
    criteria = [register_input(sources, str(path), base, root / "rubric" / str(index), directory=False)
                for index, path in enumerate(rubrics)]
    skills = []
    known = set()
    for path in spec["skills"]:
        name = skill_name(Path(path))
        if name in known:
            raise EvalError(f"Duplicate verifier Skill name: {name}")
        known.add(name)
        pin = register_input(sources, path, base, root / "skills" / name, directory=True)
        skills.append({"name": name, "artifact": pin})
    tools = []
    if spec["tools"]:
        for tool in entries([{"id": name, "entry": argv} for name, argv in spec["tools"].items()], "verifier tools"):
            script = checked_verifier_entry(tool["entry"])[1]
            source = Path(expand_root(script, base)).resolve()
            pin = register_input(sources, str(source), base, root / "tools" / tool["id"], directory=False)
            tools.append({"id": tool["id"], "script": {**pin, "mount_path": phase_target(source, base)}})
    return {"protocol": 1, "agent": spec["agent"], "model": spec["model"], "usage": spec["usage"], "rubrics": criteria,
            "skills": skills, "tools": tools,
            **({"runtime": "local", "credential_mode": spec["credential_mode"]} if spec.get("runtime") == "local" else {})}


def reviewer_input_paths(reviewer, sources):
    pins = [*reviewer["rubrics"], *(skill["artifact"] for skill in reviewer["skills"]),
            *(tool["script"] for tool in reviewer["tools"])]
    return {sources[Path(pin["path"])][0] for pin in pins}


def load_tasks(config: dict, config_dir: Path, sources: dict, *, compact=False, config_path=None) -> list[dict]:
    from .report_metrics import task_metric_config

    suite, base = task_documents(config, config_dir)
    common = [(str(config_path or config_dir / 'eval.yaml'), config)]
    if suite is not config:
        common.append((str((config_dir / config['suite']).resolve()), suite))
    shared_verifier = suite.get("verifier", config.get("verifier"))
    tasks = []
    for entry in entries(suite.get("tasks"), "tasks"):
        prefix = Path("tasks") / entry["id"]
        backend = entry.get("backend", "command")
        if backend not in ("command", "benchflow"):
            raise EvalError(f"Unknown task backend: {backend}")
        verifier = command(entry.get("verifier", shared_verifier), f"{prefix} verifier")
        task = {
            "id": entry["id"],
            "backend": backend,
            "prompt": register_input(sources, entry.get("prompt"), base, prefix / "prompt", directory=False),
            "workspace": workspace_input(entry, base, prefix / "workspace", sources, compact=compact),
            "verifier": verifier,
            "verifier_files": command_files(verifier, config_dir),
            "environment": metadata(entry.get("environment", {}), f"{prefix} environment"),
        }
        if compact:
            for key in ("timeout_seconds", "verifier_timeout_seconds"):
                if key in entry:
                    task[key] = bounded_int(entry[key], f"{prefix} {key}")
            if "cards" in entry:
                task["cards"] = bounded_int(entry["cards"], f"{prefix} cards", 0)
            if "distributed" in entry:
                task["distributed"] = entry["distributed"]
        sandbox = entry.get("sandbox", suite.get("sandbox", config.get("sandbox")))
        if sandbox is not None:
            if backend != "command":
                raise EvalError(f"{prefix} sandbox requires backend: command")
            task["sandbox"] = normalize_sandbox(sandbox, prefix)
            task["verifier"] = checked_verifier_entry(verifier)
        reviewer = entry.get("reviewer", config.get("reviewer")) if compact else None
        if reviewer is not None:
            if backend != "command" or verifier is not None:
                raise EvalError(f"{prefix} needs exactly one independent verifier")
            task["reviewer"] = freeze_reviewer(reviewer, entry.get("reviewer_rubric"),
                                               config_dir, prefix, sources)
        task_label = Path(entry['prompt']).with_name('task.yaml') if compact else f"{common[-1][0]}:{prefix.as_posix()}"
        task_metric_config(task, [*common, (str(task_label), entry)])
        verifier_inputs = entry.get("verifier_inputs", suite.get("verifier_inputs", config.get("verifier_inputs")))
        if verifier_inputs is not None:
            if not sandbox or (verifier is None and "reviewer" not in task):
                raise EvalError("verifier_inputs requires a Docker command verifier")
            extra = pinned_files(verifier_inputs, config_dir, sources, prefix / "verifier-inputs")
            if "reviewer" in task:
                from ..sandbox.command_sandbox import phase_target
                task["reviewer"]["private_inputs"] = [
                    {"path": item["snapshot"], "sha256": item["sha256"],
                     "mount_path": phase_target((config_dir / item["path"]).resolve(), config_dir)}
                    for item in extra
                ]
            files = {f["path"]: f for f in task["verifier_files"]}
            for item in extra:
                files[item["path"]] = {"path": item["path"], "sha256": item["sha256"]}
            task["verifier_files"] = list(files.values())
        if "resources" in entry:
            names = entry["resources"]
            if not isinstance(names, list) or any(not isinstance(n, str) or not SAFE_ID.fullmatch(n) for n in names):
                raise EvalError(f"{prefix} resources must list resource IDs")
            task["resources"] = sorted(set(names))
        adapter = entry.get("adapter", suite.get("adapter", config.get("adapter")))
        if adapter is not None:
            if not isinstance(adapter, str) or not SAFE_ID.fullmatch(adapter) or sandbox or backend != "command":
                raise EvalError(f"Unsupported {prefix} host adapter")
            task["adapter"] = adapter
        if "pinned_files" in entry:
            task["pinned_files"] = pinned_files(entry["pinned_files"], config_dir, sources, prefix / "controls")
        if backend == "benchflow":
            if verifier is not None:
                raise EvalError(f"{prefix} uses the verifier in its native BenchFlow task")
            task["benchflow_target"] = register_input(
                sources, entry.get("benchflow_target"), base, prefix / "benchflow-target", directory=True,
            )
        tasks.append(task)
    return tasks


def workspace_input(entry, base, destination, sources, *, compact):
    if not compact or "workspace" in entry:
        return register_input(sources, entry.get("workspace"), base, destination, directory=True)
    digest = json_digest([])
    sources[destination] = (None, digest)
    return {"path": destination.as_posix(), "sha256": digest}


def validate_candidate_usage(usage, candidate_id, *, benchflow=False, subscription=False):
    """Check the effective route after shared and candidate settings are merged."""
    if not usage.get("metering"):
        return
    if benchflow:
        raise EvalError(f"{candidate_id}: BenchFlow uses native metering; omit usage.metering (CapEval API relay is not supported).")
    if usage["metering"] == HOST_CODEX_SUBSCRIPTION:
        if subscription or usage.get("billing") != "subscription" or usage.get("format", "codex") != "codex":
            raise EvalError(f"{candidate_id}: host Codex execution requires Codex subscription billing.")
        return
    if subscription or (usage.get("billing") == "subscription" and not subscription_gateway(usage)):
        raise EvalError(f"{candidate_id}: choose subscription billing or API relay metering, not both.")


def load_candidates(config: dict, config_dir: Path, backends: set[str], sources: dict, *, compact=False) -> list[dict]:
    candidates = []
    default_usage = usage_settings(config.get("usage", {}))
    for entry in entries(config.get("candidates"), "candidates"):
        candidate_id = entry["id"]
        argv = command(entry.get("entry"), f"{candidate_id} entry")
        if "command" in backends and argv is None:
            raise EvalError(f"Candidate {candidate_id} needs an entry for command tasks")
        candidate = {
            "id": candidate_id,
            "artifact_ref": nonempty(entry.get("artifact_ref"), f"{candidate_id} artifact_ref"),
            "entry": argv,
            "entry_files": command_files(argv, config_dir),
            "environment": metadata(entry.get("environment", {}), f"{candidate_id} environment"),
        }
        for field, choices in (("kind", {"native", "skill", "workflow"}), ("trigger_mode", {"implicit", "explicit"})):
            if field in entry:
                if not isinstance(entry[field], str) or entry[field] not in choices:
                    raise EvalError(f"Invalid {candidate_id}.{field}")
                candidate[field] = entry[field]
        if "harness" in entry:
            candidate["harness"] = nonempty(entry["harness"], f"{candidate_id} harness")
        if "workflow_input" in entry:
            if entry.get("kind") != "workflow":
                raise EvalError(f"{candidate_id}.workflow_input requires kind: workflow")
            candidate["workflow_input"] = workflow_input(entry["workflow_input"], f"{candidate_id}.workflow_input")
        if compact and entry.get("prompt_stdin"):
            candidate["prompt_stdin"] = True
            if entry.get("credential_mode") == "subscription":
                candidate["credential_mode"] = "subscription"
        if "model" in entry:
            candidate["model"] = nonempty(entry["model"], f"{candidate_id} model")
        if "artifact" in entry:
            path = nonempty(entry["artifact"], f"{candidate_id} artifact")
            candidate["artifact"] = register_input(sources, path, config_dir, Path("artifacts") / candidate_id,
                                                   directory=(config_dir / path).is_dir())
        if "prompt_suffix" in entry:
            if candidate.get("trigger_mode") != "explicit":
                raise EvalError(f"{candidate_id} needs trigger_mode: explicit to add a prompt suffix")
            candidate["prompt_suffix"] = nonempty(entry["prompt_suffix"], f"{candidate_id} prompt_suffix")
        if "trigger" in entry:
            candidate["trigger"] = nonempty(entry["trigger"], f"{candidate_id} trigger")
        if "benchflow" in backends:
            candidate["benchflow_agent"] = nonempty(entry.get("benchflow_agent"), f"{candidate_id} benchflow_agent")
        usage = {**default_usage, **usage_settings(entry.get("usage", {}))}
        validate_candidate_usage(usage, candidate_id, benchflow="benchflow" in backends,
                                 subscription=candidate.get("credential_mode") == "subscription")
        if usage:
            candidate["usage"] = usage
        candidates.append(candidate)
    return candidates


def load_plan(path: Path) -> Plan:
    path = path.resolve()
    config = load_mapping(path)
    from .quickstart import is_compact, preflight
    if is_compact(config) or "profile" in config:
        return preflight(config, path.parent, config_path=path).require_plan()
    return build_plan(config, path.parent, config_path=path)


def build_plan(config: dict, config_dir: Path, *, compact: dict | None = None, config_path=None) -> Plan:
    if type(config.get("schema_version")) is not int or config["schema_version"] != SCHEMA_VERSION:
        raise EvalError(f"schema_version must be {SCHEMA_VERSION}")
    sources = {}
    tasks = load_tasks(config, config_dir, sources, compact=compact is not None, config_path=config_path)
    overview_columns({task["id"]: task for task in tasks})
    candidates = load_candidates(config, config_dir, {task["backend"] for task in tasks}, sources,
                                 compact=compact is not None)
    for candidate in candidates:
        if any(t["backend"] == "benchflow" for t in tasks) and (
                candidate.get("artifact") or candidate.get("prompt_suffix") or config.get("cache_policy") == "trial_prefix"):
            raise EvalError("BenchFlow reads its native task and agent package. Configure skills and prompts there.")
        triggers = [rf"(?<![\w-]){re.escape(candidate['trigger'])}(?![\w-])"] if candidate.get("trigger") else []
        if candidate.get("trigger_mode") == "implicit" and candidate.get("kind") == "skill" and candidate.get("artifact"):
            artifact = sources[Path(candidate["artifact"]["path"])][0]
            install = skill_installation(candidate, artifact, PurePosixPath("/home/candidate"))
            if install is not None:
                triggers.append(rf"(?<![\w./:-])(?:\$|/){re.escape(install.name)}(?![\w./-])")
        if candidate.get("trigger_mode") == "implicit" and triggers:
            for task in tasks:
                if task["backend"] == "benchflow":
                    prompt_path = sources[Path(task["benchflow_target"]["path"])][0] / "task.md"
                    if not prompt_path.is_file():
                        raise EvalError(f"Cannot check the implicit trigger without the native BenchFlow task.md: {task['id']}")
                else:
                    prompt_path = sources[Path(task["prompt"]["path"])][0]
                prompt = prompt_path.read_text(encoding="utf-8-sig")
                if any(re.search(marker, prompt) for marker in triggers):
                    raise EvalError(f"Implicit trigger for {candidate['id']} occurs in public prompt {task['id']}")
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "model": nonempty(config.get("model"), "model"),
        "timeout_seconds": bounded_int(config.get("timeout_seconds"), "timeout_seconds"),
        "verifier_timeout_seconds": bounded_int(config.get("verifier_timeout_seconds", 60), "verifier_timeout_seconds"),
        "repeats": bounded_int(config.get("repeats", 1), "repeats"),
        "infra_retries": bounded_int(config.get("infra_retries", 0), "infra_retries", 0),
        "environment": metadata(config.get("environment", {}), "environment"),
        "runtime": {
            "platform": sys.platform,
            "architecture": platform.machine(),
            "python_version": platform.python_version(),
        },
        "tasks": tasks,
        "candidates": candidates,
    }
    if "pass_env" in config:
        names = config["pass_env"]
        if not isinstance(names, list) or any(not isinstance(name, str) or not re.fullmatch(
                r"[A-Za-z_][A-Za-z_0-9]*", name) for name in names):
            raise EvalError("pass_env must list individual environment variable names")
        manifest["pass_env"] = sorted(set(names))
    schedule = config.get("schedule", "balanced")
    if schedule not in ("balanced", "listed"):
        raise EvalError("schedule must be balanced or listed")
    manifest["schedule"] = schedule
    if "cache_policy" in config:
        if config["cache_policy"] not in ("observed", "trial_prefix"):
            raise EvalError("cache_policy must be observed or trial_prefix")
        manifest["cache_policy"] = config["cache_policy"]
    if "adapter_overhead_seconds" in config:
        manifest["adapter_overhead_seconds"] = bounded_int(config["adapter_overhead_seconds"], "adapter_overhead_seconds", 0)
    if "pinned_files" in config:
        manifest["pinned_files"] = pinned_files(config["pinned_files"], config_dir, sources)
    trusted_controllers = {}
    for task in tasks:
        if adapter := task.get("adapter"):
            from ..adapters.adapter_contract import validate_adapter
            validate_adapter(adapter, candidates, {**task, "pass_env": manifest.get("pass_env", []),
                             "pinned_files": [*manifest.get("pinned_files", []), *task.get("pinned_files", [])]}, config_dir)
            # A validated host adapter intentionally uses one trusted controller
            # for both phases. This exception never covers its private inputs.
            trusted_controllers[task["id"]] = Path(expand_root(task["verifier"][1], config_dir)).resolve()
    private_entries = {(config_dir / f["path"]).resolve() for t in tasks for f in t["verifier_files"]}
    if any("reviewer" in task for task in tasks):
        for task in tasks:
            if "reviewer" in task:
                private_entries.update(reviewer_input_paths(task["reviewer"], sources))
    for task in tasks:
        if not task.get("sandbox") and compact is None:
            continue
        controls = [*manifest.get("pinned_files", []), *task.get("pinned_files", [])]
        private = private_entries | {(config_dir / item["path"]).resolve() for item in controls}
        public = [task["workspace"], task["prompt"], *(c["artifact"] for c in candidates if c.get("artifact"))]
        for pin in public:
            location = sources[Path(pin["path"])][0]
            if location is not None and any(item.is_relative_to(location) or location.is_relative_to(item)
                                            for item in private):
                raise EvalError(f"Public input {location} contains a verifier file or a private control; keep it outside candidate inputs")
        for candidate in candidates:
            for f in candidate["entry_files"]:
                source = (config_dir / f["path"]).resolve()
                if source != Path(sys.executable).resolve() and any(
                        source.is_relative_to(item) and not source == item == trusted_controllers.get(task["id"])
                        for item in private_entries):
                    raise EvalError(f"Candidate {candidate['id']} exposes a private verifier file")
        if (compact is not None and (sandbox := task.get("sandbox")) and sandbox.get("host", "local") == "local"
                and "local" in compact.get("machines", ["local"])):
            for mount in sandbox.get("mounts", []):
                mounted = Path(mount["source"]).resolve()
                if any(item.is_relative_to(mounted) or mounted.is_relative_to(item) for item in private):
                    raise EvalError(f"Mount {mount['source']} contains a private verifier input. Use a separate directory.")
    if "pricing" in config:
        manifest["pricing"] = load_prices(nonempty(config["pricing"], "pricing"), config_dir)
    if compact is not None:
        manifest["quickstart"] = compact
    manifest["fingerprint"] = json_digest(manifest)
    from .report_metrics import report_agent_profile
    author = report_agent_profile(config["report_agent"]) if "report_agent" in config else None
    return Plan(config_dir, manifest, sources, "schedule" not in config, author)


def load_manifest(run_dir: Path) -> dict:
    manifest = read_json(run_dir / "manifest.json")
    if (not isinstance(manifest, dict) or type(manifest.get("schema_version")) is not int
            or manifest["schema_version"] != SCHEMA_VERSION):
        raise EvalError("Unsupported run manifest")
    fingerprint = manifest.pop("fingerprint", None)
    if fingerprint != json_digest(manifest):
        raise EvalError("Manifest fingerprint does not match its content")
    manifest["fingerprint"] = fingerprint
    if "pricing" in manifest:
        validate_prices(manifest["pricing"])
    return manifest


def prepare_run(plan: Plan, run_dir: Path) -> None:
    output = run_dir.resolve()
    for task in plan.manifest["tasks"]:
        if ("reviewer" not in task or not task.get("sandbox") or task["sandbox"].get("host", "local") != "local"
                or "local" not in plan.manifest.get("quickstart", {}).get("machines", ["local"])):
            continue
        for mount in task["sandbox"].get("mounts", []):
            source = Path(mount["source"]).resolve()
            if output.is_relative_to(source) or source.is_relative_to(output):
                raise EvalError("The run directory and candidate mounts must not overlap when using an Agent verifier.")
    manifest_path = run_dir / "manifest.json"
    if manifest_path.exists():
        existing = load_manifest(run_dir)
        if plan.schedule_defaulted and "schedule" not in existing:
            legacy = {k: v for k, v in plan.manifest.items() if k not in ("fingerprint", "schedule")}
            if json_digest(legacy) == existing["fingerprint"]:
                plan.manifest.clear()
                plan.manifest.update(existing)
        if existing["fingerprint"] != plan.manifest["fingerprint"]:
            changed = sorted(key for key in existing.keys() | plan.manifest.keys()
                             if key != "fingerprint" and existing.get(key) != plan.manifest.get(key))
            raise EvalError("Run manifest differs from the current configuration or pinned inputs. "
                            f"Changed sections: {', '.join(changed) or 'manifest fingerprint'}. "
                            "Resume only an unchanged plan; use a new -o directory (or omit -o) for a new evaluation.")
    else:
        if any(path.name != ".lock" for path in run_dir.iterdir()):
            raise EvalError(f"Run directory must be empty or contain a manifest: {run_dir}")
        write_json(manifest_path, plan.manifest)

    inputs = run_dir / "inputs"
    if inputs.exists():
        return
    with tempfile.TemporaryDirectory(dir=run_dir, prefix=".inputs-") as staging:
        staged = Path(staging) / "inputs"
        for destination, (source, digest) in plan.sources.items():
            if source is None:
                (staged / destination).mkdir(parents=True)
            else:
                copy_pinned(source, staged / destination, digest)
        # A Windows indexer can briefly hold a just-written file open.
        for attempt in range(6):
            try:
                staged.rename(inputs)
                break
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32) or inputs.exists() or attempt == 5:
                    raise
                time.sleep(0.02 * (2 ** attempt))
