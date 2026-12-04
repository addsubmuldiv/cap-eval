"""Expand a compact evaluation into the standard V2 plan."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from difflib import get_close_matches
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys

from ..sandbox.command_sandbox import IMAGE, apply_init_shell, checked_docker, probe_options
from .config import Plan, SCHEMA_VERSION, bounded_int, build_plan, entries, load_mapping, nonempty, normalize_sandbox, command, command_files, workflow_input
from ..native_harness import skill_name, subscription_file
from ..accounting.metering import _gateway
from ..sandbox.remote_docker import parse_remote_host
from ..sandbox import resource_pool
from ..storage import EvalError, path_digest, json_digest
from ..accounting.usage import usage_settings


CONTAINER_OPTIONS = ("shm_size", "pids_limit", "tmpfs_exec", "init_shell", "env")
COMPACT_FIELDS = {
    "skills", "workflows", "tasks", "verifier", "baseline", "harness", "machines", "image", "mounts",
    "defaults", "model", "pricing", "repeats", "infra_retries", "schedule", "pinned_files", "usage",
    "verifier_inputs", "cache_policy", "trusted_local_subscription", "resource_wait_seconds", "metrics",
    "report_columns", "report_agent", *CONTAINER_OPTIONS,
}
_UNRESOLVED_PROFILE = object()
BUDGETS = {"cards": 0, "timeout_seconds": 600, "verifier_timeout_seconds": 60}
HARNESSES = {"codex": ("codex", "openai-relay"), "claude-code": ("claude", "anthropic-relay")}


@dataclass
class Check:
    candidates: list[dict] = field(default_factory=list)
    tasks: list[dict] = field(default_factory=list)
    machines: list[dict] = field(default_factory=list)
    issues: list[dict] = field(default_factory=list)
    plan: Plan | None = None
    profile_name: str | None = None
    requested_model: str | None = None
    reviewer: dict | None = None
    hosts: list[resource_pool.HostStatus] = field(default_factory=list)
    recovery_hosts: list[resource_pool.Host] = field(default_factory=list)

    def issue(self, key, message, *, severity="error"):
        self.issues.append({"field": key, "severity": severity, "message": str(message)})

    def require_plan(self):
        if self.plan is None or any(issue["severity"] == "error" for issue in self.issues):
            raise EvalError("\n".join(f"{issue['field']}: {issue['message']}" for issue in self.issues))
        return self.plan

    def summary(self):
        return {key: getattr(self, key) for key in ("candidates", "tasks", "machines", "issues", "requested_model", "reviewer")}


def is_compact(config):
    return isinstance(config.get("tasks"), str) or "skills" in config or "workflows" in config


def existing_path(value, base, field_name, *, directory=False):
    path = base / Path(nonempty(value, field_name)).expanduser()
    if not (path.is_dir() if directory else path.is_file()):
        raise EvalError(f"{path} does not exist. Set {field_name} to an existing {'directory' if directory else 'file'}.")
    return path.resolve()


def skill_path(value, base, field_name):
    """Accept either the original Skill directory or its SKILL.md entry point."""
    path = base / Path(nonempty(value, field_name)).expanduser()
    if path.name == "SKILL.md" and path.is_file():
        path = path.parent
    if not path.is_dir():
        raise EvalError(f"{path} does not exist or is not a Skill directory. Set {field_name} to an existing Skill directory or its SKILL.md file.")
    return path.resolve()


def entry_path(path, base):
    if path.is_relative_to(base):
        return "{root}/" + path.relative_to(base).as_posix()
    return str(path)


def artifact_ref(path):
    digest = path_digest(path)
    try:
        options = {"cwd": path.parent, "text": True, "capture_output": True, "check": True, "timeout": 5}
        tracked = subprocess.run(["git", "ls-files", "--", path.name], **options).stdout
        if tracked:
            head = subprocess.run(["git", "rev-parse", "HEAD"], **options).stdout.strip()
            dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all", "--ignored",
                                    "--", path.name], **options).stdout
            return f"git:{head}+sha256:{digest[:12]}" if dirty else f"git:{head}"
    except (OSError, subprocess.SubprocessError):
        pass
    return f"sha256:{digest[:12]}"


def scan_tasks(config, base, check):
    try:
        root = existing_path(config.get("tasks"), base, "tasks", directory=True)
        dirs = []
        for path in sorted(root.iterdir()):
            if path.name.startswith("."):
                continue
            if path.is_dir():
                if (path / "prompt.md").is_file():
                    dirs.append(path)
                else:
                    check.issue(f"tasks/{path.name}", f"Missing {path / 'prompt.md'}. Rename the task prompt to prompt.md or remove the non-task directory from tasks/.")
            elif path.suffix.lower() == ".md" and path.name.lower() != "readme.md":
                check.issue(f"tasks/{path.name}", f"Expected tasks/<id>/prompt.md; move {path.name} into a task subdirectory.")
        if not dirs:
            raise EvalError(f"No tasks with prompt.md found in {root}. Add a task subdirectory.")
    except (OSError, EvalError) as error:
        check.issue("tasks", error)
        return []
    defaults = config.get("defaults", {})
    if not isinstance(defaults, dict) or defaults.keys() - BUDGETS.keys():
        check.issue("defaults", "Use cards, timeout_seconds, and verifier_timeout_seconds.")
        defaults = {}
    tasks = []
    for path in dirs:
        key = f"tasks/{path.name}"
        try:
            spec = path / "task.yaml"
            override = load_mapping(spec) if spec.exists() else {}
            if override.keys() - (BUDGETS.keys() | {"metrics", "report_columns"}):
                raise EvalError("Task overrides support budgets, metrics, and report_columns.")
            budget = {name: bounded_int(override.get(name, defaults.get(name, value)), name, int(name != "cards"))
                      for name, value in BUDGETS.items()}
            check.tasks.append({"id": path.name, **budget})
            task = {"id": path.name, "prompt": str(path / "prompt.md"), "resources": []}
            if budget["cards"]:
                task["cards"] = budget["cards"]
            workspace = path / "workspace"
            if workspace.exists():
                task["workspace"] = str(existing_path(str(workspace), base, f"{key}/workspace", directory=True))
            for name in ("timeout_seconds", "verifier_timeout_seconds"):
                if name in override:
                    task[name] = budget[name]
            task.update({name: override[name] for name in ("metrics", "report_columns") if name in override})
            tasks.append(task)
        except (OSError, EvalError) as error:
            check.issue(key, error)
    return tasks


def verifier_command(value, base):
    path = existing_path(value, base, "verifier")
    if path.suffix.lower() != ".py":
        raise EvalError("Use a Python verifier (.py) or a standard V2 verifier command.")
    return ["{python}", entry_path(path, base)]


def reviewer_config(value, base, sandbox, check, *, credentials, trusted_local=False, preferred_agent=None):
    if set(value) - {"agent", "rubric", "skills", "tools", "model", "usage", "runtime"}:
        raise EvalError("Agent verifier accepts agent, rubric, skills, tools, model, runtime and usage.")
    agent = value.get("agent")
    if agent == "auto":
        choices = [kind for kind in HARNESSES if harness_executable(kind, sandbox, check.hosts)]
        if preferred_agent in choices:
            choices.remove(preferred_agent)
            choices.insert(0, preferred_agent)
        usage = usage_settings(value.get("usage", {}))
        def ready(kind):
            if usage.get("format", kind) != kind or usage.get("metering", HARNESSES[kind][1]) != HARNESSES[kind][1]:
                return False
            if usage.get("billing") == "subscription":
                return bool(subscription_file(kind))
            return relay_ready(HARNESSES[kind][1], usage) or (
                trusted_local and not sandbox and not usage.get("billing") and bool(subscription_file(kind)))
        if not choices:
            raise EvalError("Install Codex or Claude Code for Agent verification; configure the reviewer in your software profile.")
        agent = next((kind for kind in choices if ready(kind)), choices[0])
    if not isinstance(agent, str) or agent not in HARNESSES:
        raise EvalError("Use auto, codex or claude-code as the verifier agent.")
    runtime = value.get("runtime", "docker")
    if runtime not in ("docker", "local"):
        raise EvalError("verifier.runtime must be docker or local.")
    local = runtime == "local"
    if local and sandbox:
        raise EvalError("Local reviewer requires local process execution without image or remote machines; use runtime: docker for strict evaluation.")
    if not local and not sandbox:
        raise EvalError("Agent verification requires a Docker image for strict judging. For trusted local development, set verifier.runtime: local explicitly.")
    if not local and credentials and sys.platform != "linux" and not check.hosts:
        check.issue("verifier.agent", "Strict local model relay requires Linux Docker; use WSL/Linux or configure machines: [ssh://host].")
    if not harness_executable(agent, sandbox, check.hosts):
        check.issue("verifier.agent", f"Install {HARNESSES[agent][0]} {'on PATH' if local else 'in the evaluation image'}.")
    if local:
        check.issue("verifier.runtime", "Trusted local development only: process/workspace copies are not host isolation; do not use for untrusted candidates or hidden tests.", severity="warning")
    rubric = existing_path(value.get("rubric"), base, "verifier.rubric")
    model = value.get("model", "auto")
    if not isinstance(model, str) or not re.fullmatch(r"[\w./:+-]{1,160}", model):
        raise EvalError("verifier.model must be a model ID or auto.")
    skills = value.get("skills", [])
    if not isinstance(skills, list):
        raise EvalError("verifier.skills must list Skill directories or SKILL.md paths.")
    tools = value.get("tools", {})
    if not isinstance(tools, dict):
        raise EvalError("verifier.tools must map tool names to Python scripts.")
    usage = usage_settings(value.get("usage", {}))
    meter = HARNESSES[agent][1]
    if usage.get("format", agent) != agent or usage.get("metering", meter) != meter:
        raise EvalError("Verifier usage format and relay must match its agent.")
    subscription = usage.get("billing") == "subscription"
    if local and trusted_local and not usage.get("metering") and not usage.get("billing"):
        subscription = not relay_ready(meter, usage) and bool(subscription_file(agent))
    login = "codex login" if agent == "codex" else "claude (sign in)"
    if subscription:
        if not local or not trusted_local or usage.get("metering"):
            raise EvalError("Verifier subscription requires runtime: local and trusted_local_subscription: true, without API metering.")
        usage.update(format=agent, billing="subscription")
        if credentials and not subscription_file(agent):
            check.issue("verifier.usage", f"Run {login} to sign in, or select an API profile.")
    else:
        usage.update(format=agent, metering=meter)
        if credentials and not relay_ready(meter, usage):
            hint = (f" Or run {login} to sign in and use a subscription profile." if local and trusted_local
                    else f" Or run {login} and select a trusted local subscription profile." if local else "")
            key = "OPENAI_API_KEY" if agent == "codex" else "ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN"
            check.issue("verifier.usage", f"Configure {key} on the launch host for the independent {meter} verifier.{hint}")
    return {"agent": agent, "model": model, "rubric": str(rubric), "usage": usage,
            "skills": [str(skill_path(path, base, "verifier.skills")) for path in skills],
            "tools": {name: verifier_command(path, base) for name, path in tools.items()},
            **({"runtime": "local", "credential_mode": "subscription" if subscription else "api"} if local else {})}


def inspect_image(image, frozen):
    target = frozen or image
    if target.startswith("-"):
        raise EvalError("Use a Docker image name or immutable image ID.")
    try:
        image_id = checked_docker(["image", "inspect", "--format", "{{.Id}}", target])
    except (EvalError, OSError, subprocess.SubprocessError) as error:
        raise EvalError(f"Docker could not inspect {target}. Install Docker and build or pull the image on local.") from error
    if not IMAGE.fullmatch(image_id):
        raise EvalError(f"Docker did not return one immutable image ID for {target}.")
    if frozen is not None and frozen != image_id:
        raise EvalError(f"Docker resolved the frozen image to a different ID: {target}")
    return image_id


def resolve_runtime(config, check, existing, *, connections, dynamic):
    try:
        options = normalize_sandbox({key: config[key] for key in ("mounts", *CONTAINER_OPTIONS) if key in config},
                                    "config", require_image=False)
    except EvalError as error:
        check.issue("config", error)
        return None
    if dynamic:
        return resolve_pool(config, check, existing, connections, options)
    machines = config.get("machines", ["local"])
    if not isinstance(machines, list) or not machines:
        check.issue("machines", "Provide a nonempty list of local or ssh:// addresses.")
        machines = []
    for index, machine in enumerate(machines):
        key = f"machines[{index}]"
        if machine == "local":
            check.machines.append({"host": "local", "status": "configured"})
            continue
        try:
            parse_remote_host(machine)
            check.machines.append({"host": machine, "status": "not probed"})
            check.issue(key, "Compact remote execution is not available yet. Use a standard V2 SSH Docker configuration.")
        except (EvalError, ValueError):
            check.issue(key, "Use local or ssh://[user@]host[:port] without credentials.")
    if len(machines) != len(set(host["host"] for host in check.machines)) and len(check.machines) == len(machines):
        check.issue("machines", "Use each machine address once.")
    if "image" not in config:
        if config.get("mounts") or config.get("verifier_inputs") or any(key in config for key in CONTAINER_OPTIONS):
            check.issue("image", "Container options, read-only mounts and private verifier inputs require a Docker image.")
        return None
    if sys.platform == "linux":
        for index, mount in enumerate(options.get("mounts", ())):
            source = Path(mount["source"])
            if not (source.is_dir() or source.is_file()):
                check.issue(f"mounts[{index}].source", f"Read-only mount source is not a local file or directory: {source}")
    try:
        image = nonempty(config["image"], "image")
        frozen = None
        if existing and existing.get("quickstart", {}).get("image_ref") == image:
            frozen = existing["tasks"][0]["sandbox"]["image"]
        image_id = inspect_image(image, frozen)
        for machine in check.machines:
            if machine["host"] == "local":
                machine.update(image=image_id, status="ready")
        return {**options, "image": image_id}
    except (EvalError, OSError, subprocess.SubprocessError) as error:
        check.issue("image", error)
        return None


def resolve_pool(config, check, existing, connections, options):
    machines = config.get("machines", ["local"])
    if not isinstance(machines, list) or not machines or any(not isinstance(host, str) for host in machines):
        check.issue("machines", "Provide a nonempty list of local or ssh:// addresses.")
        return None
    if len(set(machines)) != len(machines):
        check.issue("machines", "Use each machine address once.")
    if not isinstance(config.get("image"), str) or not config["image"].strip():
        check.issue("image", "Multi-machine and accelerator tasks require a Docker image.")
        return None
    tag = config["image"]
    frozen = None
    if existing and existing.get("quickstart", {}).get("image_ref") == tag:
        frozen = existing["tasks"][0]["sandbox"]["image"]
    resolved = frozen
    inspect_cards = any(task["cards"] for task in check.tasks)
    for address in machines:
        try:
            remote = connections.get(address)
            if address != "local" and address not in connections:
                remote = parse_remote_host(address, user_config=True)
            if isinstance(remote, Exception):
                raise remote
        except (EvalError, OSError, ValueError, subprocess.SubprocessError):
            check.machines.append({"host": "<unavailable SSH host>", "status": "unavailable"})
            check.issue("machines", "Confirm the SSH address, known host key and login. Use a terminal for password authentication.",
                        severity="warning")
            continue
        if address == "local" and sys.platform != "linux":
            check.machines.append({"host": address, "status": "unavailable"})
            check.issue("machines", "Dynamic local Docker execution requires Linux. Configure an SSH Linux host.", severity="warning")
            continue
        host = resource_pool.Host(address, remote)
        check.recovery_hosts.append(host)
        try:
            status = resource_pool.probe_host(host, frozen or tag, inspect_cards=inspect_cards,
                                              programs=("python3", "codex", "claude", *sorted(workflow_programs(config) - {"python3", "codex", "claude"})), sandbox=options)
            if resolved is None:
                resolved = status.image
            if status.image != resolved:
                raise EvalError("The image tag resolves to a different ID. Load the same image on this host.")
            if "python3" not in status.programs:
                raise EvalError("Install python3 in the selected image.")
            check.hosts.append(status)
            machine = {"host": address, "status": "ready", "image": status.image}
            if inspect_cards:
                machine.update(free=status.capacity(free=True), capacity=status.capacity(),
                               cards=[{"index": card.index, "vendor": card.vendor, "state": card.state}
                                      for card in status.cards])
            check.machines.append(machine)
        except (EvalError, OSError, ValueError, subprocess.SubprocessError) as error:
            check.machines.append({"host": address, "status": "unavailable"})
            detail = str(error).splitlines()[0] if isinstance(error, (EvalError, OSError)) and str(error) else type(error).__name__
            check.issue("machines", f"{address}: {detail}. Check SSH login, the frozen image and asset paths.", severity="warning")
    if not check.hosts or resolved is None:
        check.issue("machines", "No execution machine has the requested Docker image and runtime prerequisites.")
        return None
    return {**options, "image": resolved}


def harness_executable(harness, sandbox, hosts=()):
    executable, _ = HARNESSES[harness]
    if hosts:
        return executable if any(executable in host.programs for host in hosts) else None
    if not sandbox:
        return executable if shutil.which(executable) else None
    return executable if docker_program(sandbox, executable) else None


def docker_program(sandbox, executable, *, remote=None):
    entry, *argv = apply_init_shell(["/bin/sh", "-c", 'command -v "$1"', "capeval", executable],
                                   sandbox.get("init_shell"))
    try:
        probe = remote.docker if remote is not None else checked_docker
        probe(["run", "--rm", "--pull=never", "--network", "none", "--read-only",
               *probe_options(sandbox), "--entrypoint", entry, sandbox["image"], *argv])
    except (OSError, EvalError, subprocess.SubprocessError):
        return False
    return True


def native_template(config, sandbox, check, existing):
    requested = config.get("harness", "auto")
    if not isinstance(requested, str) or requested not in ("auto", *HARNESSES):
        check.issue("harness", "Use auto, codex, or claude-code.")
        return {}
    prior = existing.get("quickstart", {}) if existing else {}
    frozen = prior.get("harness")
    choices = (frozen,) if requested == "auto" and frozen in HARNESSES else tuple(HARNESSES) if requested == "auto" else (requested,)
    available = [kind for kind in choices if harness_executable(kind, sandbox, check.hosts)]
    if not available:
        check.issue("harness", f"Install {' or '.join(choices)} on the execution host or in the selected image.")
        return {}
    common = config.get("usage", {})
    common = common if isinstance(common, dict) else {}
    forced_subscription = common.get("billing") == "subscription"
    trusted_subscription = config.get("trusted_local_subscription") is True and not sandbox
    if forced_subscription and common.get("metering"):
        check.issue("usage", "Choose subscription billing or API relay metering for native candidates.")
    def mode(kind):
        if forced_subscription:
            return "subscription"
        if relay_ready(HARNESSES[kind][1], common):
            return "api"
        if trusted_subscription and not common.get("billing") and subscription_file(kind):
            return "subscription"
        return None
    harness = next((kind for kind in available if (bool(subscription_file(kind)) if forced_subscription else mode(kind))), available[0])
    credential_mode = prior.get("credential_mode") if frozen == harness and common.get("billing") is None else None
    if credential_mode == "subscription" and not trusted_subscription:
        credential_mode = None
    credential_mode = credential_mode or mode(harness) or "api"
    binary, meter = HARNESSES[harness]
    argv = ([binary, "-c", 'web_search="disabled"', "exec", "--json", "--skip-git-repo-check",
             "--sandbox", "workspace-write"]
            if harness == "codex" else
            [binary, "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "acceptEdits",
             "--setting-sources", "user", "--strict-mcp-config", "--disallowedTools=WebSearch,WebFetch"])
    if harness == "codex" and not sandbox:
        preference = "features.prefer_mxc=true"
        # Replay the archived launch arguments when resuming a compact run.
        prefer_mxc = sys.platform == "win32" if existing is None else any(
            candidate.get("harness") == "codex" and preference in (candidate.get("entry") or ())
            for candidate in existing["candidates"]
        )
        if prefer_mxc:
            argv[1:1] = ["-c", preference]
    model = config.get("model", "auto")
    if model != "auto" and isinstance(model, str):
        argv += ["--model", model]
    if harness == "codex":
        argv.append("-")
    usage = {"format": harness}
    if credential_mode == "subscription":
        usage["billing"] = "subscription"
    else:
        usage["metering"] = meter
    return {"harness": harness, "entry": argv, "prompt_stdin": True, "usage": usage,
            "credential_mode": credential_mode}


def relay_ready(meter, usage):
    try:
        _gateway(os.environ, meter.removesuffix("-relay"), usage.get("provider"))
    except EvalError:
        return False
    return True


def workflow_entry_index(argv):
    """Recognize a script operand without mistaking inline code or module names for files.

    This is deliberately narrow: arbitrary executables keep their own argument contract.
    """
    interpreter = Path(argv[0].replace("\\", "/")).name.lower().removesuffix(".exe")
    if interpreter not in ("python", "python3", "{python}", "bash", "sh", "node"):
        return None
    # Common flags that take no following argument. Unknown options may have their own operands.
    no_operand = {"python": {"-u", "-B", "-E", "-I", "-O", "-OO", "-s", "-S", "-q", "-v", "-b", "-bb"},
                  "bash": {"-e", "-u", "-x", "-n"}, "sh": {"-e", "-u", "-x", "-n"},
                  "node": {"--enable-source-maps", "--no-warnings", "--trace-warnings"}}
    family = "python" if interpreter in ("python", "python3", "{python}") else interpreter
    for index, arg in enumerate(argv[1:], 1):
        if arg == "--":
            return index + 1 if index + 1 < len(argv) and argv[index + 1] != "-" else None
        if arg in no_operand[family]:
            continue
        if arg.startswith("-"):
            # Includes -c, -m, -e and runtime-specific options: don't infer their operand.
            return None
        return index
    return None


def workflow_command(value, base, label, *, container=False):
    argv = command(value, label)
    if argv is None:
        raise EvalError(f"{label} must be a nonempty argument list")
    script_index = workflow_entry_index(argv)
    normalized = []
    for index, arg in enumerate(argv):
        if index == 0 and arg in ("python", "python3", "{python}"):
            normalized.append("{python}")
            continue
        # Paths in YAML refer to the project, while the child runs in the trial workspace.
        # Only whole file arguments are pinned; flags and workspace-relative outputs stay literal.
        # Literal braces are legal in paths (including Windows sandbox folders). Only
        # recognized CapEval placeholders have deferred, per-trial meanings.
        project_path = "{root}" in arg or "{config_dir}" in arg
        deferred = any(marker in arg for marker in ("{workspace}", "{prompt}", "{prompt_text}",
                                                      "{attempt_dir}", "{usage}", "{verdict}", "{artifact}"))
        if index == script_index and arg != "-" and not deferred:
            path = base / Path(arg.replace("{root}", str(base)).replace("{config_dir}", str(base))).expanduser()
            # A container can have an absolute entry path inside its image, which need not
            # exist on the launch host. Relative project entries and local entries must exist.
            absolute = Path(arg).expanduser().is_absolute() or PurePosixPath(arg).is_absolute()
            if not path.is_file() and (not container or project_path or not absolute):
                raise EvalError(f"Workflow entry file does not exist: {path}")
        if arg and not arg.startswith("-") and not deferred and not project_path and "\n" not in arg:
            try:
                path = base / Path(arg).expanduser()
                if path.is_file() and (index != 0 or "/" in arg or "\\" in arg or Path(arg).is_absolute()):
                    arg = entry_path(path.resolve(), base)
            except (OSError, ValueError):
                pass
        normalized.append(arg)
    return normalized


def workflow_program(entry):
    if not isinstance(entry, list) or not entry or not isinstance(entry[0], str):
        return None
    program = entry[0]
    if program in ("{python}", "python", "python3"):
        return "python3"
    return program if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*", program) else None


def workflow_programs(config):
    entries = config.get("workflows", [])
    return {program for row in entries if isinstance(row, dict)
            and (program := workflow_program(row.get("command")))} if isinstance(entries, list) else set()


def resolve_candidates(config, base, template, check):
    candidates = []
    skills = config.get("skills", [])
    if not isinstance(skills, (list, dict)):
        check.issue("skills", "Use a list of Skill directories or SKILL.md paths, or a mapping from candidate IDs to those paths.")
        skills = []
    items = skills.items() if isinstance(skills, dict) else ((None, path) for path in skills)
    for index, (alias, value) in enumerate(items):
        key = f"skills[{index}]"
        try:
            path = skill_path(value, base, key)
            name = skill_name(path)
            trigger = "$" if template.get("harness") == "codex" else "/"
            candidates.append({**template, "id": name if alias is None else nonempty(alias, f"{key} id"),
                               "kind": "skill", "artifact_ref": artifact_ref(path), "artifact": str(path),
                               "trigger_mode": "explicit", "trigger": trigger + name,
                               "prompt_suffix": f"Use {trigger}{name} to complete this task."})
        except (OSError, EvalError, ValueError) as error:
            check.issue(key, error)
    workflows = config.get("workflows", [])
    if not isinstance(workflows, list):
        check.issue("workflows", "Use a list of name/path or name/command mappings.")
        workflows = []
    for index, entry in enumerate(workflows):
        key = f"workflows[{index}]"
        if not isinstance(entry, dict) or entry.keys() - {"name", "path", "command", "stdin", "prompt_file", "env"} or (("path" in entry) == ("command" in entry)):
            check.issue(key, "Each workflow requires name and exactly one of path or command; optional stdin, prompt_file and env adapt the original input.")
            continue
        try:
            identifier = nonempty(entry.get("name"), f"{key}.name")
        except EvalError as error:
            check.issue(f"{key}.name", error)
            continue
        field = "path" if "path" in entry else "command"
        try:
            if field == "path":
                path = existing_path(entry["path"], base, f"{key}.path")
                if path.suffix.lower() != ".py":
                    raise EvalError("Use a Python script (.py) with path, or command: [program, ...] for other workflows.")
                argv = ["{python}", entry_path(path, base)]
                ref = artifact_ref(path)
            else:
                argv = workflow_command(entry["command"], base, f"{key}.command", container=bool(config.get("image")))
                ref = "sha256:" + json_digest({"entry": argv, "files": command_files(argv, base)})[:12]
            adaptation = workflow_input({k: entry[k] for k in ("stdin", "prompt_file", "env") if k in entry}, key)
            candidate = {"id": identifier, "kind": "workflow", "artifact_ref": ref, "entry": argv}
            if field == "command" or adaptation:
                candidate["workflow_input"] = adaptation
            candidates.append(candidate)
        except (OSError, EvalError, ValueError) as error:
            check.issue(f"{key}.{field}", error)
    if config.get("baseline") is True and template:
        harness = template["harness"]
        candidates.append({**template, "id": f"raw-{harness}", "kind": "native", "artifact_ref": harness})
    if not candidates and not check.issues:
        check.issue("candidates", "Specify at least one Skill or Workflow.")
    return candidates


def inspect_credentials(candidates, config, sandbox, check, only, *, credentials):
    try:
        common = usage_settings(config.get("usage", {}))
    except EvalError as error:
        check.issue("usage", error)
        return False
    all_metered = False
    active_metered = False
    warned = set()
    for candidate in candidates:
        route = {**common, **candidate.get("usage", {})}
        subscription = candidate.get("credential_mode") == "subscription"
        if subscription:
            route.pop("metering", None)
        meter = route.get("metering")
        candidate["usage"] = route
        all_metered |= bool(meter)
        if only and candidate["id"] not in only:
            continue
        if subscription:
            harness = candidate["harness"]
            if sandbox or config.get("trusted_local_subscription") is not True:
                if harness not in warned:
                    check.issue("usage", "Use an API relay, or enable trusted_local_subscription for trusted local tasks.")
                    warned.add(harness)
            elif credentials and not subscription_file(harness) and harness not in warned:
                check.issue("credentials", f"Run {'codex login' if harness == 'codex' else 'claude (sign in)'} to sign in, or select an API profile.")
                warned.add(harness)
        if not meter:
            continue
        active_metered = True
        if credentials and meter not in warned and not relay_ready(meter, route):
            _, names = {"openai-relay": ("openai", "OPENAI_API_KEY"),
                        "anthropic-relay": ("anthropic", "ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN"),
                        "gemini-relay": ("gemini", "GOOGLE_API_KEY or GEMINI_API_KEY")}[meter]
            hint = ""
            if not sandbox and candidate.get("harness") in HARNESSES:
                login = "codex login" if candidate["harness"] == "codex" else "claude (sign in)"
                if config.get("trusted_local_subscription"):
                    hint = f" Or run {login} to sign in and select a subscription profile if needed."
                else:
                    hint = (f" For trusted local tasks, run {login} and set trusted_local_subscription: true "
                            "in YAML, select a trusted local profile (profile: default / --profile default uses the built-in one "
                            "when no software config exists), or pass --trusted-local-subscription to cap-eval auto.")
            check.issue("credentials", f"Configure {names} and any provider base URL for {meter} on the launch host.{hint}")
            warned.add(meter)
    if sandbox and all_metered:
        for candidate in candidates:
            if candidate["kind"] == "workflow" and not candidate["usage"].get("metering"):
                check.issue("usage", f"{candidate['id']} is offline. Set usage.metering to share a model relay.",
                            severity="warning")
    if credentials and sandbox and active_metered and sys.platform != "linux" and not check.hosts:
        check.issue("image", "A local model relay requires a Linux Docker host.")
    return all_metered


def verifier_description(task):
    if task.get("reviewer"):
        reviewer = task["reviewer"]
        return "agent", f"agent · {reviewer['agent']}" + (" + scripts" if reviewer.get("tools") else "")
    if task.get("backend") == "benchflow":
        return "benchflow", "benchflow · native verifier"
    if argv := task.get("verifier"):
        index = workflow_entry_index(argv)
        if index is not None:
            name = Path(argv[index].replace("\\", "/")).name
            return "script", f"script · {name}"
        if Path(argv[0]).suffix.lower() in (".py", ".sh", ".js", ".mjs", ".cjs"):
            return "script", f"script · {Path(argv[0]).name}"
        executable = "python" if argv[0] == "{python}" else Path(argv[0]).name
        return "command", f"command · {executable}"
    return "manual", "manual"


def describe_task_verifiers(check):
    planned = {task["id"]: task for task in check.plan.manifest["tasks"]}
    for row in check.tasks:
        row["verifier_kind"], row["verifier"] = verifier_description(planned[row["id"]])


def inspect_standard_runtime(check):
    manifest = check.plan.manifest
    known = set()
    candidates = manifest["candidates"]
    for task in manifest["tasks"]:
        sandbox = task.get("sandbox", {})
        host = sandbox.get("host", "local")
        image = sandbox.get("image")
        key = (host, image, sandbox.get("network"), task.get("adapter"))
        if key in known:
            continue
        known.add(key)
        machine = {"host": host, "status": "configured"}
        check.machines.append(machine)
        if task.get("adapter"):
            check.issue("machines", f"{task['adapter']} probes its own environment during execution.", severity="warning")
            machine["status"] = "managed by adapter"
            continue
        if host != "local":
            check.issue("machines", f"{host} is configured; check does not probe this legacy SSH environment yet.",
                        severity="warning")
            machine["status"] = "not probed"
            continue
        if image:
            machine["image"] = image
            try:
                inspect_image(image, image)
                machine["status"] = "ready"
            except EvalError as error:
                machine["status"] = "unavailable"
                check.issue("image", error)
            if sandbox.get("network") in ("relay", "codex") and sys.platform != "linux":
                check.issue("image", "A local model tunnel requires Linux Docker.")
        for candidate in candidates:
            usage = candidate.get("usage", {})
            meter = usage.get("metering")
            mode = sandbox.get("network", "none")
            if sandbox and mode == "relay":
                meter = meter or "anthropic-relay"
            elif sandbox and meter:
                check.issue("usage", f"{candidate['id']} uses {meter}. Set sandbox.network to relay.")
                continue
            if meter and not relay_ready(meter, usage):
                check.issue("credentials", f"Set the host API credentials for {candidate['id']} ({meter}).")


def probe_report_agent(check, connections):
    profile = check.plan.report_agent
    if profile is None:
        return
    executable, meter = HARNESSES[profile["agent"]]
    if not relay_ready(meter, {}):
        check.issue("report_agent.credentials", f"Configure the host API credentials for {meter}.")
    address = profile.get("host")
    remote = (connections or {}).get(address)
    if address and (remote is None or isinstance(remote, Exception)):
        check.issue("report_agent.host", f"Could not connect to the report Agent Docker host: {remote or address}")
        return
    if remote is None and sys.platform != "linux":
        check.issue("report_agent.host", "Use local Linux Docker or set report_agent.host to an SSH Docker host.")
        return
    image = profile["image"]
    try:
        if remote is None:
            inspect_image(image, image)
        elif remote.docker(["image", "inspect", "--format", "{{.Id}}", image]) != image:
            raise EvalError("The report Agent Docker host returned a different image ID.")
    except (OSError, EvalError, subprocess.SubprocessError) as error:
        check.issue("report_agent.image", error)
        return
    for program in ("python3", executable):
        if not docker_program({"image": image}, program, remote=remote):
            check.issue("report_agent.image", f"Install {program} in the report Agent image.")


def preflight(config, base, *, existing=None, only=(), credentials=True, probe_standard=False, connections=None,
              config_path=None, probe_report=False, profile_name=_UNRESOLVED_PROFILE):
    check = Check()
    if profile_name is _UNRESOLVED_PROFILE:
        from .profiles import merge_config
        try:
            config, profile_name = merge_config(config)
        except (EvalError, OSError, ValueError) as error:
            check.issue("profile", error)
            return check
    check.profile_name = profile_name
    if not is_compact(config):
        try:
            check.plan = build_plan(config, base, config_path=config_path)
            check.candidates = check.plan.manifest["candidates"]
            manifest = check.plan.manifest
            check.requested_model = manifest.get("model")
            check.tasks = [{"id": task["id"], "timeout_seconds": manifest["timeout_seconds"],
                            "verifier_timeout_seconds": manifest["verifier_timeout_seconds"],
                            "resources": task.get("resources")} for task in manifest["tasks"]]
            describe_task_verifiers(check)
            if probe_standard:
                inspect_standard_runtime(check)
            if credentials and (probe_standard or probe_report):
                probe_report_agent(check, connections)
        except (OSError, EvalError, ValueError) as error:
            check.issue("config", error)
        return check
    unknown = sorted(config.keys() - COMPACT_FIELDS)
    if unknown:
        suggestions = [f"{key} -> {match[0]}" for key in unknown
                       if (match := get_close_matches(key, sorted(COMPACT_FIELDS), n=1, cutoff=0.7))]
        hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
        check.issue("config", f"Unknown compact fields: {', '.join(unknown)}{hint}")
        return check
    for name in ("baseline", "trusted_local_subscription"):
        if name in config and type(config[name]) is not bool:
            check.issue(name, "Use true or false.")
    model = config.get("model", "auto")
    check.requested_model = model if isinstance(model, str) else None
    if not isinstance(model, str) or not re.fullmatch(r"[\w./:+-]{1,160}", model):
        check.issue("model", "Use an installed model ID or auto.")
    if "harness" in config and (not isinstance(config["harness"], str) or config["harness"] not in ("auto", *HARNESSES)):
        check.issue("harness", "Use auto, codex, or claude-code.")
    tasks = scan_tasks(config, base, check)
    machines_value = config.get("machines", ["local"])
    dynamic = any(task.get("cards") for task in tasks) or machines_value != ["local"]
    sandbox = resolve_runtime(config, check, existing, connections=connections or {}, dynamic=dynamic)
    needs_harness = bool(config.get("skills")) or config.get("baseline") is True
    template = native_template(config, sandbox, check, existing) if needs_harness and not any(
        issue["severity"] == "error" and issue["field"] in ("config", "image", "harness", "machines")
        for issue in check.issues) else {}
    candidates = resolve_candidates(config, base, template, check)
    check.candidates = candidates
    for candidate in candidates:
        if "workflow_input" not in candidate:
            continue
        adaptation = candidate["workflow_input"]
        if not sandbox and "image" not in config:
            program = candidate["entry"][0]
            if program != "{python}" and not shutil.which(program.replace("{root}", str(base))):
                check.issue(f"workflows/{candidate['id']}", f"Executable not found: {program}. Install it on the host or select a Docker profile.")
        if name := adaptation.get("prompt_file"):
            for task in tasks:
                if workspace := task.get("workspace"):
                    target = Path(workspace) / name
                    if target.exists() or any(parent.is_file() for parent in target.parents if parent.is_relative_to(Path(workspace))):
                        check.issue(f"tasks/{task['id']}", f"Workflow {candidate['id']} prompt_file would overwrite an existing workspace input: {name}")
    reviewer = None
    try:
        value = config.get("verifier")
        if isinstance(value, dict):
            verifier = None
            reviewer = reviewer_config(value, base, sandbox, check, credentials=credentials,
                                       trusted_local=config.get("trusted_local_subscription") is True,
                                       preferred_agent=template.get("harness"))
            check.reviewer = {"agent": reviewer["agent"], "model": reviewer["model"],
                              "credential_mode": reviewer.get("credential_mode", "api")}
            for row in check.tasks:
                row["verifier"] = reviewer["agent"] + " (agent)"
        else:
            verifier = verifier_command(value, base)
            for row in check.tasks:
                row["verifier"] = value
    except (OSError, EvalError, ValueError) as error:
        check.issue("verifier", error)
        verifier = None
    if sandbox and not dynamic and (verifier or reviewer or any(c["kind"] == "workflow" for c in candidates)):
        if not docker_program(sandbox, "python3"):
            check.issue("image", "Install python3 in the evaluation image to run Python Workflows and verifiers.")
    custom_programs = {program for c in candidates if "workflow_input" in c and (not only or c["id"] in only)
                       and (program := workflow_program(c["entry"]))}
    if sandbox and not dynamic:
        for program in sorted(custom_programs - {"python3"}):
            if not docker_program(sandbox, program):
                check.issue("image", f"Install {program} in the evaluation image for the Workflow command.")
    metered = inspect_credentials(candidates, config, sandbox, check, only, credentials=credentials)
    if sandbox:
        sandbox["network"] = "relay" if metered else "none"
    if dynamic and check.hosts:
        required = {HARNESSES[c["harness"]][0] for c in candidates if c.get("harness") and
                    (not only or c["id"] in only)}
        required.update(custom_programs)
        if reviewer:
            required.add(HARNESSES[reviewer["agent"]][0])
        unavailable = {item.host.address for item in check.hosts if not required.issubset(item.programs)}
        check.hosts = [item for item in check.hosts if item.host.address not in unavailable]
        for machine in check.machines:
            if machine["host"] in unavailable:
                machine["status"] = "missing CLI"
                check.issue("machines", f"{machine['host']}: install {', '.join(sorted(required))} in the image.",
                            severity="warning")
        if not check.hosts:
            check.issue("machines", "No machine has the required candidate and verifier commands.")
        else:
            max_cards = max((item.capacity() for item in check.hosts), default=0)
            max_free = max((item.capacity(free=True) for item in check.hosts), default=0)
            for row in check.tasks:
                cards = row["cards"]
                if cards > max_cards:
                    check.issue(f"tasks/{row['id']}", f"Needs {cards} healthy cards on the same machine; the largest eligible group is {max_cards}.")
                elif cards > max_free:
                    check.issue(f"tasks/{row['id']}", f"Needs {cards} free cards on one machine; tasks will wait.",
                                severity="warning")
    for name, values in (("tasks", tasks), ("candidates", candidates)):
        if not values:
            continue
        try:
            entries(values, name)
        except EvalError as error:
            check.issue(name, error)
    if any(issue["severity"] == "error" for issue in check.issues):
        return check
    expanded = {key: config[key] for key in ("pricing", "repeats", "infra_retries", "schedule",
                                                    "pinned_files", "verifier_inputs", "cache_policy", "metrics",
                                                    "report_columns", "report_agent") if key in config}
    defaults = config.get("defaults", {})
    expanded.update(schema_version=SCHEMA_VERSION, tasks=tasks, candidates=candidates, verifier=verifier,
                    model="unknown-model" if model == "auto" else model,
                    timeout_seconds=defaults.get("timeout_seconds", BUDGETS["timeout_seconds"]),
                    verifier_timeout_seconds=defaults.get("verifier_timeout_seconds", BUDGETS["verifier_timeout_seconds"]))
    if reviewer:
        expanded["reviewer"] = reviewer
        for task in tasks:
            reference = Path(task["prompt"]).with_name("acceptance.md")
            if reference.is_file():
                task["reviewer_rubric"] = str(reference)
    expanded.setdefault("infra_retries", 1)
    expanded.setdefault("pricing", "official")
    if sandbox:
        expanded["sandbox"] = sandbox
    compact = {"machines": config.get("machines", ["local"])}
    if profile_name:
        compact["profile"] = profile_name
    if sandbox:
        compact["image_ref"] = config["image"]
    if template:
        compact["harness"] = template["harness"]
        compact["credential_mode"] = template["credential_mode"]
    try:
        if dynamic:
            compact["scheduler"] = "dynamic-v1"
            compact["resource_wait_seconds"] = bounded_int(config.get("resource_wait_seconds", 300), "resource_wait_seconds")
        check.plan = build_plan(expanded, base, compact=compact, config_path=config_path)
        describe_task_verifiers(check)
        if credentials and (probe_standard or probe_report):
            probe_report_agent(check, connections)
    except (OSError, EvalError, ValueError, UnicodeError) as error:
        check.issue("config", error)
    return check
