"""Resolve authored evaluation projects into a frozen execution plan."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from difflib import get_close_matches
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import time

from ..sandbox.command_sandbox import IMAGE, apply_init_shell, checked_docker, probe_codex_command, probe_options
from .config import (Plan, SCHEMA_VERSION, bounded_int, build_plan, command, command_files, command_name, entries,
                     env_program_index, interpreter_options, load_mapping, metadata, nonempty, normalize_sandbox,
                     validate_candidate_usage, workflow_input)
from .project_config import (BUDGETS, CONTAINER_OPTIONS, DEFAULT_AGENT_ID, INTERNAL_PROFILE_FIELDS, LEGACY_COMPACT_FIELDS,
                             PROJECT_FIELDS, RUNTIME_FIELDS, STATIC_OPTIONS, candidate_specs,
                             existing_path, inherited_reviewer, is_authored_project, is_unified,
                             read_task_collection, verifier_spec)
from ..native_harness import CODEX_NAMESPACE_ERROR, codex_namespace_denied, codex_sandbox_mode, skill_name, subscription_file
from ..accounting.metering import _gateway
from ..sandbox.remote_docker import parse_remote_host
from ..sandbox import resource_pool
from ..storage import EvalError, path_digest, json_digest, run_lock
from ..accounting.usage import HOST_CODEX_SUBSCRIPTION, subscription_gateway, usage_settings


COMPACT_FIELDS = LEGACY_COMPACT_FIELDS
_UNRESOLVED_PROFILE = object()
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
    static_targets: list[tuple[dict, object]] = field(default_factory=list)
    static_programs: dict[tuple[str, str], bool] = field(default_factory=dict)
    command_probes: list[dict] = field(default_factory=list)
    runtime_probes: list[dict] = field(default_factory=list)

    def issue(self, key, message, *, severity="error"):
        self.issues.append({"field": key, "severity": severity, "message": str(message)})

    def require_plan(self):
        if self.plan is None or any(issue["severity"] == "error" for issue in self.issues):
            raise EvalError("\n".join(f"{issue['field']}: {issue['message']}" for issue in self.issues))
        return self.plan

    def summary(self):
        return {key: getattr(self, key) for key in ("candidates", "tasks", "machines", "issues", "requested_model",
                                                     "reviewer", "command_probes", "runtime_probes")}


def is_compact(config):
    """Historical name retained for callers; unified projects use the same planner."""
    return is_authored_project(config)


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


def scan_tasks(config, base, check, *, unified=False, collection=None):
    if collection is None:
        collection = read_task_collection(config, base, unified=unified)
    check.issues.extend(collection.issues)
    defaults = config.get("defaults", {})
    if not isinstance(defaults, dict) or defaults.keys() - BUDGETS.keys():
        check.issue("defaults", "Use cards, timeout_seconds, and verifier_timeout_seconds.")
        defaults = {}
    tasks = []
    for source in collection.rows:
        identifier, path, override = source.id, source.directory, source.overrides
        key = f"tasks/{identifier}"
        try:
            if unified and override.get("backend") == "benchflow" and "verifier_timeout_seconds" in override:
                raise EvalError(f"{key}.verifier_timeout_seconds is not supported by BenchFlow; configure the native task verifier timeout in its package.")
            if override.get("distributed") is not None and override.get("cards", 0):
                raise EvalError(f"{key}: use distributed.devices_per_node to set the card count for a multinode task")
            budget = {name: bounded_int(override.get(name, 0 if name == "cards" and override.get("distributed") is not None
                                                    else defaults.get(name, value)), name, int(name != "cards"))
                      for name, value in BUDGETS.items()}
            if "prompt" in override:
                prompt = existing_path(override["prompt"], base, f"{key}.prompt")
            elif path and (path / "prompt.md").is_file():
                prompt = path / "prompt.md"
            else:
                raise EvalError(f"Missing {path / 'prompt.md' if path else 'prompt'}. Set {key}.prompt to an existing file or add prompt.md to the task directory.")
            check.tasks.append({"id": identifier, **budget})
            task = {"id": identifier, "prompt": str(prompt), "resources": override.get("resources", [])}
            if override.get("distributed") is not None:
                task["distributed"] = override["distributed"]
            if budget["cards"]:
                task["cards"] = budget["cards"]
            workspace = path / "workspace" if path else None
            if "workspace" in override:
                task["workspace"] = str(existing_path(override["workspace"], base, f"{key}.workspace", directory=True))
            elif workspace and workspace.exists():
                task["workspace"] = str(existing_path(str(workspace), base, f"{key}/workspace", directory=True))
            for name in ("timeout_seconds", "verifier_timeout_seconds"):
                if name in override:
                    task[name] = budget[name]
            task.update({name: override[name] for name in ("metrics", "report_columns") if name in override})
            if unified:
                task.update({name: override[name] for name in ("backend", "benchflow_target", "environment", "pinned_files",
                                                              "verifier_inputs", "adapter") if name in override})
                if "verifier" in override:
                    task["_verifier_spec"] = override["verifier"]
                if runtime := {key: override[key] for key in RUNTIME_FIELDS if key in override}:
                    task["_runtime"] = runtime
            tasks.append(task)
        except (OSError, EvalError) as error:
            check.issue(key, error)
    return tasks


def verifier_command(value, base):
    path = existing_path(value, base, "verifier")
    if path.suffix.lower() != ".py":
        raise EvalError("Use a Python verifier (.py), or verifier.kind: script with verifier.command for another executable.")
    return ["{python}", entry_path(path, base)]


def harness_choices(requested, usage, label):
    """Explicit format and metering constrain auto selection, not just validation."""
    if not isinstance(requested, str) or requested not in ("auto", *HARNESSES):
        raise EvalError(f"{label}: use auto, codex, or claude-code.")
    meter = usage.get("metering")
    if usage.get("billing") == "subscription" and meter and meter != HOST_CODEX_SUBSCRIPTION and not subscription_gateway(usage):
        raise EvalError(f"{label}: choose subscription billing or API relay metering, not both.")
    candidates = tuple(HARNESSES) if requested == "auto" else (requested,)
    eligible = tuple(kind for kind in candidates if usage.get("format", kind) == kind
                     and (meter in (None, HARNESSES[kind][1]) or kind == "codex" and meter == HOST_CODEX_SUBSCRIPTION))
    if not eligible:
        raise EvalError(f"{label}: usage format and relay must match the selected harness (codex/openai-relay or claude-code/anthropic-relay).")
    return eligible


def select_credential_route(available, usage, *, trusted_subscription, frozen_agent=None, frozen_mode=None):
    """Prefer ready API routes across compatible CLIs, not merely within the first CLI.

    An archived implicit choice is kept even if its credentials are now absent;
    preflight reports that failure instead of silently changing execution conditions.
    """
    if usage.get("metering") == HOST_CODEX_SUBSCRIPTION:
        return "codex", "host-subscription"
    if usage.get("billing") == "subscription" and not usage.get("metering"):
        agent = next((kind for kind in available if subscription_file(kind)), available[0])
        return agent, "subscription"
    automatic = not usage.get("billing") and not usage.get("metering")
    if automatic and frozen_agent in available and frozen_mode in ("api", "subscription"):
        if frozen_mode != "subscription" or trusted_subscription:
            return frozen_agent, frozen_mode
    for kind in available:
        if relay_ready(HARNESSES[kind][1], usage):
            return kind, "api"
    if automatic and trusted_subscription:
        for kind in available:
            if subscription_file(kind):
                return kind, "subscription"
    return available[0], "api"


def archived_credential_mode(record):
    usage = record.get("usage", {})
    return record.get("credential_mode") or ("subscription" if usage.get("billing") == "subscription" and not usage.get("metering") else "api")


def reviewer_config(value, base, sandbox, check, *, credentials, trusted_local=False, preferred_agent=None, prior=None):
    if set(value) - {"agent", "rubric", "skills", "tools", "model", "usage", "runtime"}:
        raise EvalError("Agent verifier accepts agent, rubric, skills, tools, model, runtime and usage.")
    requested = value.get("agent")
    usage = usage_settings(value.get("usage", {}))
    eligible = harness_choices(requested, usage, "Verifier")
    runtime = value.get("runtime", "docker")
    if runtime not in ("docker", "local"):
        raise EvalError("verifier.runtime must be docker or local.")
    local = runtime == "local"
    if local and sandbox:
        raise EvalError("Local reviewer requires local process execution without image or remote machines; use runtime: docker for strict evaluation.")
    if not local and not sandbox:
        raise EvalError("Agent verification requires a Docker image for strict judging. For trusted local development, set verifier.runtime: local explicitly.")
    prior = prior or {}
    frozen_agent = prior.get("agent")
    frozen_mode = prior.get("credential_mode")
    if requested == "auto" and frozen_agent in eligible:
        eligible = (frozen_agent,)
    choices = [kind for kind in eligible if check_harness(kind, sandbox, check)]
    if not choices:
        raise EvalError(f"Install {' or '.join(eligible)} for Agent verification; configure the reviewer in your software profile.")
    if preferred_agent in choices:
        choices.remove(preferred_agent)
        choices.insert(0, preferred_agent)
    agent, credential_mode = select_credential_route(choices, usage, trusted_subscription=local and trusted_local,
                                                     frozen_agent=frozen_agent, frozen_mode=frozen_mode)
    if not local and credentials and sys.platform != "linux" and not check.hosts and (sandbox or {}).get("host", "local") == "local":
        check.issue("verifier.agent", "Strict local model relay requires Linux Docker; use WSL/Linux or configure machines: [ssh://host].")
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
    usage = dict(usage)
    meter = HARNESSES[agent][1]
    subscription = credential_mode == "subscription"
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
    if (frozen is not None or target.startswith("sha256:")) and target != image_id:
        raise EvalError(f"Docker resolved the immutable image to a different ID: {target}")
    return image_id


def resolve_distributed(config, tasks, sandbox, check, existing, *, dynamic, connections):
    from ..sandbox.distributed import compile_group

    previous = {row["id"]: row.get("distributed", {}) for row in (existing or {}).get("tasks", [])}
    for task in tasks:
        if "distributed" not in task:
            continue
        control = task.get("sandbox", sandbox)
        try:
            if not config.get("multinode"):
                raise EvalError("Select a Profile with multinode configured")
            remote = control and control.get("host", "local") != "local"
            supported = config["multinode"].get("backend") == "ssh-docker" if remote else sys.platform == "linux"
            if dynamic or not control or control.get("devices") or not supported:
                raise EvalError("Multinode training requires one Linux Docker controller. For ssh-docker set machines to one SSH address.")
            if task.get("backend") == "benchflow" or task.get("adapter") or config.get("adapter"):
                raise EvalError("distributed requires CapEval's Docker command runtime")
            frozen = previous.get(task["id"], {}).get("worker_image")
            wait = bounded_int(config.get("resource_wait_seconds", 300), "resource_wait_seconds")
            task["distributed"] = compile_group(config["multinode"], task["distributed"], wait,
                                                 lambda image: inspect_image(image, frozen), frozen_image=frozen,
                                                 connections=connections)
            next(row for row in check.tasks if row["id"] == task["id"])["distributed"] = task["distributed"]
        except (EvalError, OSError) as error:
            check.issue(f"tasks/{task['id']}.distributed", error)


def resolve_runtime(config, check, existing, *, connections, dynamic, tasks=()):
    try:
        options = normalize_sandbox({key: config[key] for key in ("mounts", *CONTAINER_OPTIONS) if key in config},
                                    "config", require_image=False)
    except EvalError as error:
        check.issue("config", error)
        return None
    if dynamic:
        return resolve_pool(config, check, existing, connections, options, tasks=tasks)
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
            check.issue(key, "Use machines with an image for automatic SSH scheduling, or explicitly set host for static Docker execution.")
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


def resolve_pool(config, check, existing, connections, options, *, tasks=()):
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
                                               programs=("python3", "codex", "claude", *sorted(authored_programs(config, tasks) - {"python3", "codex", "claude"})), sandbox=options)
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


def resolve_static_runtime(config, tasks, check, existing, *, connections=None):
    """Explicit per-task image/host/device settings, using the same runtime fields.

    Static placement and automatic card allocation are mutually exclusive. Both
    produce the same task sandbox records consumed by the execution engine.
    """
    if config.get("machines", ["local"]) != ["local"] or any(t.get("cards") for t in tasks):
        check.issue("machines", "Explicit task image/host/device overrides cannot be combined with dynamic machines or cards.")
        return None, {}
    refs = {}
    previous = {t["id"]: t.get("sandbox", {}) for t in (existing or {}).get("tasks", [])}
    previous_refs = (existing or {}).get("quickstart", {}).get("task_image_refs", {})
    shared = {key: config[key] for key in RUNTIME_FIELDS if key in config}
    for task in tasks:
        label = f"tasks/{task['id']}"
        try:
            if task.get("backend", "command") != "command":
                raise EvalError("BenchFlow manages its own runtime; omit CapEval image/host/device settings.")
            overrides = task.pop("_runtime", {})
            options = {**shared, **overrides}
            if "container" in options:
                from ..sandbox import runtime_defaults as policy
                options["container"] = policy.merge(policy.options(shared), policy.options(overrides))
                for field in policy.LEGACY:
                    options.pop(field, None)
            if isinstance(shared.get("env"), dict) and isinstance(overrides.get("env"), dict):
                options["env"] = {**shared["env"], **overrides["env"]}
            if "network" in options:
                task["_requested_network"] = options["network"]
            image = nonempty(options.pop("image", None), f"{label}.image")
            if image.startswith("-"):
                raise EvalError("Use a Docker image name or immutable image ID.")
            sandbox = normalize_sandbox(options, label, require_image=False)
            host = sandbox.get("host", "local")
            frozen = previous.get(task["id"], {}).get("image") if previous_refs.get(task["id"]) == image else None
            remote = None
            if host == "local":
                resolved = inspect_image(image, frozen)
                if sys.platform == "linux":
                    for mount in sandbox.get("mounts", []):
                        if not Path(mount["source"]).exists():
                            raise EvalError(f"Read-only mount source is not on the execution host: {mount['source']}")
            else:
                # A fixed controller can also be a worker with a saved login.
                remote = (connections or {}).get(host)
                if isinstance(remote, Exception):
                    raise remote
                if remote is None:
                    remote = parse_remote_host(host, remote_root=sandbox.get("remote_root"), relay_port=sandbox.get("relay_port"))
                resolved = remote.docker(["image", "inspect", "--format", "{{.Id}}", frozen or image])
                if sandbox.get("mounts"):
                    remote.check_mounts(sandbox["mounts"])
                if not IMAGE.fullmatch(resolved) or (frozen or image).startswith("sha256:") and resolved != (frozen or image):
                    raise EvalError("Docker did not return the requested immutable image ID.")
            sandbox["image"] = resolved
            task["sandbox"] = sandbox
            refs[task["id"]] = image
            if not any(target == sandbox for target, _ in check.static_targets):
                check.static_targets.append((sandbox, remote))
                check.machines.append({"host": host, "status": "ready", "image": resolved})
        except (OSError, EvalError, ValueError, subprocess.SubprocessError) as error:
            check.issue(f"{label}.image", error)
    return (check.static_targets[0][0] if check.static_targets else None), refs


def harness_executable(harness, sandbox, hosts=()):
    executable, _ = HARNESSES[harness]
    if hosts:
        return executable if any(executable in host.programs for host in hosts) else None
    if not sandbox:
        return executable if shutil.which(executable) else None
    return executable if docker_program(sandbox, executable) else None


def static_program_available(sandbox, program, check, *, all_targets=False):
    targets = check.static_targets if all_targets else [(target, remote) for target, remote in check.static_targets if target == sandbox]
    for target, remote in targets:
        key = (json_digest(target), program)
        if key not in check.static_programs:
            check.static_programs[key] = docker_program(target, program, remote=remote)
        if not check.static_programs[key]:
            return False
    return bool(targets)


def check_harness(harness, sandbox, check, *, all_targets=False):
    if check.static_targets:
        program = HARNESSES[harness][0]
        return program if static_program_available(sandbox, program, check, all_targets=all_targets) else None
    return harness_executable(harness, sandbox, check.hosts)


def docker_program(sandbox, executable, *, remote=None):
    entry, *argv = apply_init_shell(["/bin/sh", "-c", 'command -v "$1"', "capeval", executable],
                                   sandbox.get("init_shell"))
    try:
        if remote is not None:
            host = resource_pool.Host(sandbox["host"], remote)
            host.probe_container(sandbox["image"], probe_options(sandbox), entry, argv)
        else:
            checked_docker(["run", "--rm", "--pull=never", "--network", "none", "--read-only",
                            *probe_options(sandbox), "--entrypoint", entry, sandbox["image"], *argv])
    except (OSError, EvalError, subprocess.SubprocessError):
        return False
    return True


def native_template(config, sandbox, check, existing, *, probe_harness=True):
    requested = config.get("harness", "auto")
    if not isinstance(requested, str) or requested not in ("auto", *HARNESSES):
        check.issue("harness", "Use auto, codex, or claude-code.")
        return {}
    prior = existing.get("quickstart", {}) if existing else {}
    frozen = prior.get("harness")
    try:
        common = usage_settings(config.get("usage", {}))
        choices = harness_choices(requested, common, "Native candidate")
    except EvalError as error:
        check.issue("usage", error)
        return {}
    if requested == "auto" and frozen in choices:
        choices = (frozen,)
    # An excluded candidate still needs a manifest entry. Its frozen harness or
    # profile and usage select the route without requiring its CLI on this host.
    local_runner = config.get("runner_location") == "local"
    available = ([kind for kind in choices if (shutil.which(kind) if local_runner else
                                               check_harness(kind, sandbox, check, all_targets=True))]
                 if probe_harness else choices)
    if not available:
        check.issue("harness", f"Install {' or '.join(choices)} on the execution host or in the selected image.")
        return {}
    trusted_subscription = config.get("trusted_local_subscription") is True and not sandbox
    harness, credential_mode = select_credential_route(available, common, trusted_subscription=trusted_subscription,
                                                       frozen_agent=frozen, frozen_mode=prior.get("credential_mode"))
    binary, meter = HARNESSES[harness]
    prior_codex = [c.get("entry") for c in (existing or {}).get("candidates", []) if c.get("harness") == "codex"]
    frozen_mode = next((mode for entry in prior_codex if (mode := codex_sandbox_mode(entry))), None)
    # For managed Docker, the read-only image and the phase's mounts are the sandbox.
    codex_mode = "workspace-write" if local_runner else frozen_mode or ("danger-full-access" if sandbox else "workspace-write")
    argv = ([binary, "-c", "sandbox_workspace_write.network_access=true", "exec", "--json", "--skip-git-repo-check",
             "--sandbox", codex_mode]
            if harness == "codex" else
            [binary, "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "acceptEdits",
             "--setting-sources", "user", "--strict-mcp-config"])
    if harness == "codex" and (local_runner or not sandbox):
        preference = "features.prefer_mxc=true"
        # Replay the archived launch arguments when resuming a compact run.
        prefer_mxc = sys.platform == "win32" if existing is None else any(preference in (entry or ()) for entry in prior_codex)
        if prefer_mxc:
            argv[1:1] = ["-c", preference]
    model = config.get("model", "auto")
    if model != "auto" and isinstance(model, str):
        argv += ["--model", model]
    if harness == "codex":
        argv.append("-")
    usage = {"format": harness}
    if credential_mode == "host-subscription":
        usage.update(billing="subscription", metering=HOST_CODEX_SUBSCRIPTION)
    elif credential_mode == "subscription":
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
    offset = 0
    while command_name(argv[offset]) == "env":
        index = env_program_index(argv[offset:])
        if index is None:
            return None
        offset += index
    return next((offset + index for kind, index, word in interpreter_options(argv[offset:])
                 if kind == "script" and word != "-"), None)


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
        # Only the command and its entry point imply project paths. Other arguments
        # stay literal unless the author uses a project or trial placeholder.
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
        if index in (0, script_index) and arg and not arg.startswith("-") and not deferred and not project_path and "\n" not in arg:
            try:
                path = base / Path(arg).expanduser()
                if path.is_file() and (index != 0 or "/" in arg or "\\" in arg or Path(arg).is_absolute()):
                    arg = entry_path(path.resolve(), base)
            except (OSError, ValueError):
                pass
        normalized.append(arg)
    return normalized


def profile_model_command(argv, harness, model):
    """Apply the selected Profile's model to a custom native command."""
    args = iter(argv[1:])
    for arg in args:
        if arg == "--":
            break
        if arg in ("--model", "--fallback-model") or arg.startswith(("--model=", "--fallback-model=", "-m")):
            raise EvalError("Remove the model flag from the Agent command and set model in the selected Profile.")
        if harness == "codex":
            if arg == "--profile" or arg.startswith(("--profile=", "-p")):
                raise EvalError("Remove the Codex profile flag from the Agent command and select a CapEval Profile instead.")
            if arg in ("-c", "--config"):
                setting = next(args, "")
            elif arg.startswith("--config="):
                setting = arg.split("=", 1)[1]
            elif arg.startswith("-c"):
                setting = arg[2:].removeprefix("=")
            else:
                continue
            key = setting.partition("=")[0].strip().strip("'\"")
            if key in ("model", "profile") or key.startswith("profiles."):
                raise EvalError("Remove the model or profile override from the Agent command and use the selected Profile.")
    options = ["-c", "sandbox_workspace_write.network_access=true"] if harness == "codex" else []
    if model != "auto":
        options += ["--model", model]
    return [argv[0], *options, *argv[1:]]


def native_command_harness(argv):
    binary = Path(argv[0].replace("\\", "/")).name.lower().removesuffix(".exe").removesuffix(".cmd")
    return next((kind for kind, (program, _) in HARNESSES.items() if binary == program), None)


def workflow_program(entry):
    if not isinstance(entry, list) or not entry or not isinstance(entry[0], str):
        return None
    program = entry[0]
    if program in ("{python}", "python", "python3"):
        return "python3"
    return program if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*", program) else None


def workflow_programs(config):
    rows = config.get("candidates", []) if is_unified(config) else config.get("workflows", [])
    return {program for row in rows if isinstance(row, dict)
            and (program := workflow_program(row.get("command")))} if isinstance(rows, list) else set()


def authored_programs(config, tasks=()):
    programs = workflow_programs(config)
    if is_unified(config):
        for task in tasks or ({},):
            spec = task.get("_verifier_spec", config.get("verifier"))
            if isinstance(spec, dict) and spec.get("kind") == "script":
                if program := workflow_program(spec.get("command")):
                    programs.add(program)
    return programs


def resolve_verifiers(config, tasks, base, sandbox, check, *, unified, credentials, preferred_agent, existing=None):
    """Use one verifier record per task; shared defaults are just a convenience."""
    shared = None
    if "verifier" in config or not unified:
        try:
            shared = verifier_spec(config.get("verifier"), unified=unified)
        except EvalError as error:
            check.issue("verifier", error)
    cache = {}
    reviewers = []
    summaries = []
    rows = {row["id"]: row for row in check.tasks}
    previous = {task["id"]: task.get("reviewer", {}) for task in (existing or {}).get("tasks", [])}
    for task in tasks or [None]:
        label = "verifier"
        spec = shared
        runtime = (task or {}).get("sandbox", sandbox)
        try:
            if task is not None and "_verifier_spec" in task:
                label = f"tasks/{task['id']}.verifier"
                spec = verifier_spec(task.pop("_verifier_spec"), label, unified=True)
            if spec is None:
                if not any(i["field"] == "verifier" and i["severity"] == "error" for i in check.issues):
                    raise EvalError("Specify a verifier with kind: script, agent, or benchflow.")
                continue
            backend = (task or {}).get("backend", "command")
            kind = spec["kind"]
            if (kind == "benchflow") != (backend == "benchflow"):
                raise EvalError("BenchFlow tasks require verifier.kind: benchflow; other tasks use script or agent.")
            value = inherited_reviewer(spec, config, runtime) if kind == "agent" and unified else {k: v for k, v in spec.items() if k != "kind"}
            saved = previous.get((task or {}).get("id"), {}) if kind == "agent" else {}
            prior = {"agent": saved.get("agent"), "credential_mode": archived_credential_mode(saved)} if saved else None
            key = json_digest({"kind": kind, "value": value, "sandbox": runtime, "prior": prior})
            if key not in cache:
                if kind == "agent":
                    reviewer = reviewer_config(value, base, runtime, check, credentials=credentials,
                                               trusted_local=config.get("trusted_local_subscription") is True,
                                               preferred_agent=preferred_agent, prior=prior)
                    cache[key] = (None, reviewer)
                elif kind == "script":
                    if "path" in value:
                        argv = verifier_command(value["path"], base)
                    else:
                        argv = workflow_command(value["command"], base, f"{label}.command", container=bool(runtime or config.get("image")))
                    if not runtime and "image" not in config and argv[0] != "{python}" and not shutil.which(argv[0].replace("{root}", str(base))):
                        raise EvalError(f"Executable not found: {argv[0]}. Install it on the execution host or select a Docker profile.")
                    cache[key] = (argv, None)
                else:
                    cache[key] = (None, None)
            verifier, reviewer = cache[key]
            if task is not None:
                task["verifier"] = verifier
                if reviewer:
                    task["reviewer"] = reviewer
                    reference = Path(task["prompt"]).with_name("acceptance.md")
                    if reference.is_file() and (not unified or reference.resolve() != Path(reviewer["rubric"]).resolve()):
                        task["reviewer_rubric"] = str(reference)
                    route = reviewer.get("credential_mode", "api")
                    summary = {"agent": reviewer["agent"], "model": reviewer["model"],
                               "credential_mode": route, "billing": reviewer["usage"].get("billing", route)}
                    rows[task["id"]]["reviewer"] = summary
                    summaries.append(summary)
                    reviewers.append(reviewer)
        except (OSError, EvalError, ValueError, TypeError) as error:
            check.issue(label, error)
    if summaries and all(item == summaries[0] for item in summaries):
        check.reviewer = summaries[0]
    return reviewers


def resolve_candidates(config, base, template, check, *, specs, unified=False, sandbox=None, existing=None,
                       allow_native=True, only=()):
    candidates = []
    native_cache = {}

    def native(entry, identifier):
        if not unified:
            return template
        if not allow_native:
            return {}
        common = usage_settings(config.get("_native_usage", config.get("usage", {})))
        settings = {**common, **usage_settings(entry.get("usage", {}))}
        effective = {**config, "usage": settings}
        if "harness" in entry:
            effective["harness"] = entry["harness"]
        prior = existing
        if existing:
            saved = next((c for c in existing["candidates"] if c["id"] == identifier), None) if identifier else None
            if saved and saved.get("harness"):
                mode = archived_credential_mode(saved)
                prior = {"candidates": [saved], "quickstart": {"harness": saved["harness"], "credential_mode": mode}}
        probe_harness = not only or identifier in only
        cache_key = json_digest({"harness": effective.get("harness", "auto"), "model": effective.get("model", "auto"),
                                 "usage": settings, "prior": (prior or {}).get("quickstart", {}),
                                 "prior_entries": [c.get("entry") for c in (prior or {}).get("candidates", [])],
                                 "probe_harness": probe_harness})
        if cache_key not in native_cache:
            resolved = native_template(effective, sandbox, check, prior, probe_harness=probe_harness)
            if resolved:
                harness = resolved["harness"]
                harness_choices(harness, settings, "Native candidate")
                resolved["usage"] = {**settings, **resolved["usage"]}
            native_cache[cache_key] = resolved
        return native_cache[cache_key]

    for index, (key, entry) in enumerate(specs):
        kind = entry["kind"]
        field = key
        try:
            if "harness" in entry and (not isinstance(entry["harness"], str) or entry["harness"] not in ("auto", *HARNESSES)):
                field = f"{key}.harness"
                raise EvalError("Use auto, codex, or claude-code.")
            if kind in ("skill", "agent") and "command" in entry:
                field = f"{key}.command"
                argv = command(entry["command"], field)
                inferred = native_command_harness(argv) if argv else None
                requested = entry.get("harness", config.get("harness", "auto"))
                if inferred is None or requested not in ("auto", inferred):
                    raise EvalError("An explicit Agent command must start with its selected Codex or Claude CLI; use kind: workflow for other executables.")
                # A concrete command is more informative than an automatic CLI choice.
                entry = {**entry, "harness": inferred}
            if kind == "skill":
                field = f"{key}.path" if unified else key
                path = skill_path(entry.get("path"), base, field)
                name = skill_name(path)
                identifier = nonempty(entry.get("id", name), f"{key}.id")
                launch = native(entry, identifier)
                marker = "$" if launch.get("harness") == "codex" else "/"
                field = f"{key}.trigger"
                trigger = nonempty(entry.get("trigger", marker + name), field)
                field = f"{key}.trigger_mode"
                mode = entry.get("trigger_mode", "explicit")
                if mode not in ("explicit", "implicit"):
                    raise EvalError("Use explicit or implicit.")
                candidate = {**launch, "id": identifier, "kind": "skill", "artifact_ref": artifact_ref(path),
                             "artifact": str(path), "trigger_mode": mode, "trigger": trigger}
                if mode == "explicit" or "prompt_suffix" in entry:
                    field = f"{key}.prompt_suffix"
                    candidate["prompt_suffix"] = nonempty(entry.get("prompt_suffix", f"Use {trigger} to complete this task."), field)
            elif kind == "agent":
                identifier = entry.get("id")
                if unified and "id" not in entry:
                    identifier = DEFAULT_AGENT_ID
                    archived = (existing or {}).get("candidates", [])
                    # Keep old default IDs for this position only when resuming.
                    # The full manifest comparison still rejects any changed plan.
                    if index < len(archived):
                        saved = archived[index]
                        if saved.get("kind") == "native" and saved.get("harness") in HARNESSES and saved["id"] in (
                                DEFAULT_AGENT_ID, f"raw-{saved['harness']}"):
                            identifier = saved["id"]
                launch = native(entry, identifier)
                if not launch:
                    continue
                harness = launch["harness"]
                candidate = {**launch, "id": nonempty(identifier if unified else entry.get("id", f"raw-{harness}"), f"{key}.id"),
                             "kind": "native", "artifact_ref": harness}
            elif kind == "benchflow":
                agent = nonempty(entry.get("agent"), f"{key}.agent")
                field = f"{key}.agent"
                model = config.get("model", "auto")
                if agent not in ("oracle", "nop") and model in ("auto", "unknown-model"):
                    raise EvalError("Set an explicit model in the selected Profile for a BenchFlow model-backed agent.")
                candidate = {"id": nonempty(entry.get("id"), f"{key}.id"), "benchflow_agent": agent,
                             "artifact_ref": f"benchflow:{agent}"}
            else:
                field = f"{key}.{'id' if unified else 'name'}"
                identifier = nonempty(entry.get("id"), field)
                source = "path" if "path" in entry else "command"
                field = f"{key}.{source}"
                if source == "path":
                    path = existing_path(entry["path"], base, field)
                    if path.suffix.lower() != ".py":
                        raise EvalError("Use a Python script (.py) with path, or command: [program, ...] for other workflows.")
                    argv = ["{python}", entry_path(path, base)]
                    ref = artifact_ref(path)
                else:
                    argv = workflow_command(entry["command"], base, field, container=bool(sandbox or config.get("image")))
                    ref = "sha256:" + json_digest({"entry": argv, "files": command_files(argv, base)})[:12]
                adaptation = workflow_input({k: entry[k] for k in ("stdin", "prompt_file", "env") if k in entry}, key)
                candidate = {"id": identifier, "kind": "workflow", "artifact_ref": ref, "entry": argv}
                if source == "command" or adaptation:
                    candidate["workflow_input"] = adaptation
            if "environment" in entry:
                field = f"{key}.environment"
                candidate["environment"] = metadata(entry["environment"], field)
            if "artifact_ref" in entry:
                field = f"{key}.artifact_ref"
                candidate["artifact_ref"] = nonempty(entry["artifact_ref"], field)
            if "artifact" in entry:
                asset = base / Path(nonempty(entry["artifact"], f"{key}.artifact")).expanduser()
                if not (asset.is_file() or asset.is_dir()):
                    raise EvalError(f"{key}.artifact does not exist: {asset}")
                candidate["artifact"] = str(asset.resolve())
                if "artifact_ref" not in entry:
                    candidate["artifact_ref"] = artifact_ref(asset.resolve())
            if kind in ("skill", "agent") and "command" in entry and candidate.get("harness"):
                field = f"{key}.command"
                argv = workflow_command(entry["command"], base, field, container=bool(sandbox))
                if native_command_harness(argv) != candidate["harness"]:
                    raise EvalError("An explicit Agent command must start with its selected Codex or Claude CLI; use kind: workflow for other executables.")
                candidate["entry"] = profile_model_command(argv, candidate["harness"], config.get("model", "auto"))
            if kind not in ("agent", "skill") and "usage" in entry:
                field = f"{key}.usage"
                candidate["usage"] = usage_settings(entry["usage"])
            candidates.append(candidate)
        except (OSError, EvalError, ValueError, TypeError, RecursionError) as error:
            check.issue(field, error)
    if not candidates and not check.issues:
        check.issue("candidates", "Specify at least one candidate.")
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
        candidate["usage"] = route
        try:
            validate_candidate_usage(route, candidate["id"], benchflow="benchflow_agent" in candidate, subscription=subscription)
        except EvalError as error:
            check.issue("usage", error)
            continue
        meter = route.get("metering")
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
        if meter == HOST_CODEX_SUBSCRIPTION:
            remote_only = check.static_targets and all(remote for _, remote in check.static_targets)
            if not sandbox or (sys.platform != "linux" and not remote_only):
                check.issue("usage", "Use Linux Docker locally or select an SSH Docker controller for host Codex.")
            if candidate.get("model", config.get("model", "auto")) == "auto":
                check.issue("model", "Select an explicit model for host Codex subscription.")
            if credentials and meter not in warned:
                if not shutil.which("codex") or not subscription_file("codex"):
                    check.issue("credentials", "Install Codex and sign in on the machine running CapEval.")
                warned.add(meter)
            continue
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
                    hint = (f" For trusted local tasks, run {login} and use profile: default / --profile default, "
                            "or set trusted_local_subscription: true (auto: --trusted-local-subscription).")
            check.issue("credentials", f"Configure {names} and any provider base URL for {meter} on the launch host.{hint}")
            warned.add(meter)
    if sandbox and active_metered:
        for candidate in candidates:
            if only and candidate["id"] not in only:
                continue
            if candidate.get("kind") == "workflow" and not candidate["usage"].get("metering"):
                check.issue("usage", f"{candidate['id']} does not use the model relay. Set usage.metering to collect relay usage.",
                            severity="warning")
    local_docker = not check.static_targets or any(target.get("host", "local") == "local" for target, _ in check.static_targets)
    if credentials and sandbox and active_metered and sys.platform != "linux" and not check.hosts and local_docker:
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
    return None, "—"


def describe_task_verifiers(check):
    planned = {task["id"]: task for task in check.plan.manifest["tasks"]}
    for row in check.tasks:
        task = planned[row["id"]]
        row["verifier_kind"], row["verifier"] = verifier_description(task)
        row["resources"] = task.get("resources", [])
        if task.get("backend") == "benchflow":
            row["verifier_timeout_seconds"] = None


def inspect_standard_runtime(check, only=()):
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
            if only and candidate["id"] not in only:
                continue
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


def probe_leased_runtime(status, target, cards):
    """Use the same fenced allocation as a trial, without starting a candidate."""
    from ..sandbox import runtime_defaults as policy

    pool = resource_pool.ResourcePool((status,))
    # A later check on this machine can reclaim an interrupted probe's durable lease.
    journal = Path.home() / ".cap-eval" / "probes" / json_digest([status.host.address, status.identity])
    journal.mkdir(parents=True, exist_ok=True, mode=0o700)
    with run_lock(journal):
        pool.bind(journal)
        if pool.cleanup_errors:
            raise EvalError("Could not release the previous device probe lease: " + str(pool.cleanup_errors))
        lease = pool.acquire(cards, deadline=time.monotonic() + 30)
        try:
            if lease is None:
                return None
            selected = resource_pool.selected_sandbox(target, lease)
            resource_pool.verify_visible(lease, selected)
            _, receipt = policy.inspect_runtime(selected)
            return {**receipt, "card_indices": [card.index for card in lease.cards]}
        finally:
            if lease is not None:
                pool.release(lease, None)
            if pool.cleanup_errors:
                raise EvalError("Device probe cleanup pending. Retry the check: " + str(pool.cleanup_errors))


def probe_runtime_limits(check, *, probe_devices=False):
    """Run hardware checks only on an explicit check, never on configuration save."""
    from ..sandbox import runtime_defaults as policy
    seen = set()
    for task in check.plan.manifest["tasks"]:
        sandbox = task.get("sandbox", {})
        if not sandbox or not ("container" in sandbox or task.get("cards") or sandbox.get("devices")):
            continue
        cards = task.get("cards", 0)
        settings = policy.options(sandbox).get("preflight", {})
        requested = settings.get("enabled", True) and (settings.get("accelerator") or settings.get("distributed"))
        for status in check.hosts or [None]:
            address = status.host.address if status else sandbox.get("host", "local")
            remote = status.host.remote if status else next(
                (r for target, r in check.static_targets if target.get("host") == address), None)
            key = (address, repr(sandbox), cards)
            if key in seen:
                continue
            seen.add(key)
            try:
                target = {**sandbox, "host": address, "_host": remote, "_training": bool(cards)}
                receipt = None
                if requested and probe_devices and cards and status and status.capacity() >= cards:
                    receipt = probe_leased_runtime(status, target, cards)
                if receipt is None:
                    _, receipt = policy.inspect_runtime(target, include_devices=False)
                    if requested:
                        receipt = {**receipt, "devices_deferred": True}
                        if probe_devices:
                            check.issue("container", f"{address}: no eligible device lease for this check. "
                                        "Device tests deferred until execution.", severity="warning")
                check.runtime_probes.append({"host": address, "task": task["id"], **receipt})
            except (OSError, EvalError, ValueError, subprocess.SubprocessError) as exc:
                check.issue("container", f"{address}: {exc}")


def probe_candidate_commands(check, sandbox, candidates, only, *, dynamic):
    commands = dict.fromkeys(
        (entry[0], codex_sandbox_mode(entry) or "read-only")
        for candidate in candidates
        if candidate.get("harness") == "codex" and (not only or candidate["id"] in only)
        if (entry := candidate.get("entry"))
    )
    if not commands:
        return
    targets = ([(item.host.address, sandbox, item.host.remote) for item in check.hosts if "codex" in item.programs]
               if dynamic else [(target.get("host", "local"), target, remote)
                                for target, remote in (check.static_targets or [(sandbox, None)])])
    failures = []
    for host, target, remote in targets:
        for executable, mode in commands:
            reason = None
            try:
                probe_codex_command(target, executable, mode, remote=remote)
            except (OSError, EvalError, subprocess.SubprocessError) as error:
                reason = str(error)
                if codex_namespace_denied(reason):
                    reason = CODEX_NAMESPACE_ERROR
                failures.append((host, mode, reason))
            check.command_probes.append({"host": host, "mode": mode, "ok": reason is None})

    unavailable = {host for host, _, _ in failures}
    if dynamic:
        check.hosts = [item for item in check.hosts if item.host.address not in unavailable]
    for row in check.machines:
        if row["host"] in unavailable:
            row["status"] = "command probe failed"
    for host, mode, reason in failures:
        check.issue("codex.sandbox", f"{host} ({mode}): container command probe failed. {reason}",
                    severity="warning" if dynamic and check.hosts else "error")


def probe_report_agent(check, connections):
    profile = check.plan.report_agent
    if profile is None:
        return
    if profile.get("runtime") == "windows":
        from ..reporting.windows_agent import check_windows_report
        try:
            check_windows_report(profile)
        except EvalError as error:
            check.issue("report_agent", f"{error} 评测仍可生成标准报告。", severity="warning")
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


def check_candidate_subset(check, only):
    if unknown := set(only) - {candidate["id"] for candidate in check.candidates}:
        check.issue("only", f"Unknown --only candidate: {', '.join(sorted(unknown))}")
        return False
    return True


def preflight(config, base, *, existing=None, only=(), credentials=True, probe_standard=False, probe_devices=False, connections=None,
              config_path=None, probe_report=False, profile_name=_UNRESOLVED_PROFILE, task_collection=None):
    check = Check()
    if profile_name is _UNRESOLVED_PROFILE:
        from .profiles import resolve_project_config
        try:
            config, profile_name, task_collection = resolve_project_config(config, base, existing=existing)
        except (EvalError, OSError, ValueError) as error:
            check.issue("profile", error)
            return check
    check.profile_name = profile_name
    if not is_authored_project(config):
        # Compatibility only: previous complete YAML is already an explicit
        # execution-plan input. Do not reinterpret its defaults or fingerprints.
        try:
            check.plan = build_plan(config, base, config_path=config_path)
            check.candidates = check.plan.manifest["candidates"]
            if not check_candidate_subset(check, only):
                return check
            manifest = check.plan.manifest
            check.requested_model = manifest.get("model")
            check.tasks = [{"id": task["id"], "timeout_seconds": manifest["timeout_seconds"],
                            "verifier_timeout_seconds": manifest["verifier_timeout_seconds"],
                            "resources": task.get("resources")} for task in manifest["tasks"]]
            describe_task_verifiers(check)
            if probe_standard:
                inspect_standard_runtime(check, only)
            if credentials and (probe_standard or probe_report):
                probe_report_agent(check, connections)
        except (OSError, EvalError, ValueError) as error:
            check.issue("config", error)
        return check
    unified = is_unified(config)
    allowed = PROJECT_FIELDS | INTERNAL_PROFILE_FIELDS if unified else COMPACT_FIELDS | {"multinode"}
    unknown = sorted(config.keys() - allowed)
    if unknown:
        suggestions = [f"{key} -> {match[0]}" for key in unknown
                       if (match := get_close_matches(key, sorted(allowed - INTERNAL_PROFILE_FIELDS), n=1, cutoff=0.7))]
        hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
        if unified and set(unknown) & {"skills", "workflows", "baseline", "schema_version", "suite"}:
            hint += (" Do not mix legacy and unified YAML. Move skills/workflows into candidates "
                     "(kind: skill with path, kind: workflow with path or command), add kind: agent "
                     "instead of baseline: true, and use reference: raw-agent for that default Agent ID. "
                     "See docs/configuration.md for the unified format.")
        check.issue("config", f"Unknown {'project' if unified else 'compact'} fields: {', '.join(unknown)}{hint}")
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
    tasks = scan_tasks(config, base, check, unified=unified, collection=task_collection)
    specs = candidate_specs(config, check, unified=unified)
    machines_value = config.get("machines", ["local"])
    # A distributed group schedules its own workers. One explicit SSH machine
    # is the fixed controller, not another pool of accelerators to reserve.
    controller = (unified and tasks and all("distributed" in task for task in tasks)
                  and isinstance(machines_value, list) and len(machines_value) == 1
                  and str(machines_value[0]).startswith("ssh://") and "host" not in config
                  and not any("host" in t.get("_runtime", {}) for t in tasks))
    if controller:
        config = {**config, "host": machines_value[0], "machines": ["local"]}
        machines_value = ["local"]
    local_runner = config.get("runner_location") == "local"
    if local_runner and not controller:
        check.issue("machines", "Local Runner needs distributed tasks and one SSH machine for independent verification.")
        return check
    dynamic = any(task.get("cards") for task in tasks) or machines_value != ["local"]
    if dynamic:
        for task in tasks:
            overrides = task.get("_runtime", {})
            if overrides and overrides.keys() <= {"container", "shm_size", "pids_limit", "tmpfs_exec"}:
                task["_limits_override"] = task.pop("_runtime")
    static = unified and (any(key in config for key in STATIC_OPTIONS) or any(t.get("_runtime") for t in tasks))
    image_refs = {}
    if static:
        sandbox, image_refs = resolve_static_runtime(config, tasks, check, existing,
                                                     connections=connections if controller else None)
    else:
        sandbox = resolve_runtime(config, check, existing, connections=connections or {}, dynamic=dynamic, tasks=tasks)
    resolve_distributed(config, tasks, sandbox, check, existing, dynamic=dynamic, connections=connections)
    if any(t.get("backend") == "benchflow" for t in tasks) and (sandbox or dynamic or config.get("image")):
        check.issue("tasks", "BenchFlow uses its native execution environment; omit CapEval Docker/machine/card settings.")
    needs_harness = bool(config.get("skills")) or config.get("baseline") is True
    allow_native = not any(issue["severity"] == "error" and (issue["field"] in ("config", "image", "harness", "machines", "model")
                           or issue["field"].endswith(".image")) for issue in check.issues)
    template = native_template(config, sandbox, check, existing) if not unified and needs_harness and allow_native else {}
    candidates = resolve_candidates(config, base, template, check, specs=specs, unified=unified,
                                    sandbox=sandbox, existing=existing, allow_native=allow_native, only=only)
    check.candidates = candidates
    if not any(issue["severity"] == "error" for issue in check.issues) and not check_candidate_subset(check, only):
        return check
    for candidate in candidates:
        if "workflow_input" not in candidate:
            continue
        adaptation = candidate["workflow_input"]
        if not sandbox and "image" not in config and (not only or candidate["id"] in only):
            program = candidate["entry"][0]
            if program != "{python}" and not shutil.which(program.replace("{root}", str(base))):
                check.issue(f"{'candidates' if unified else 'workflows'}/{candidate['id']}", f"Executable not found: {program}. Install it on the host or select a Docker profile.")
        if name := adaptation.get("prompt_file"):
            for task in tasks:
                if workspace := task.get("workspace"):
                    target = Path(workspace) / name
                    if target.exists() or any(parent.is_file() for parent in target.parents if parent.is_relative_to(Path(workspace))):
                        check.issue(f"tasks/{task['id']}", f"Workflow {candidate['id']} prompt_file would overwrite an existing workspace input: {name}")
    native_candidates = [c for c in candidates if c.get("harness")]
    preferred = native_candidates[0]["harness"] if native_candidates else template.get("harness")
    reviewers = resolve_verifiers(config, tasks, base, sandbox, check, unified=unified, credentials=credentials,
                                  preferred_agent=preferred, existing=existing)
    def available(program, runtime=sandbox, *, all_targets=True):
        if check.static_targets:
            return static_program_available(runtime, program, check, all_targets=all_targets)
        return docker_program(runtime, program)
    if sandbox and not dynamic and (any(t.get("verifier") for t in tasks) or reviewers or any(c.get("kind") == "workflow" for c in candidates)):
        if not available("python3"):
            check.issue("image", "Install python3 in the evaluation image to run Python Workflows and verifiers.")
    custom_programs = {program for c in candidates if "workflow_input" in c and (not only or c["id"] in only)
                       and (program := workflow_program(c["entry"]))}
    verifier_programs = {program for t in tasks if (program := workflow_program(t.get("verifier")))}
    if sandbox and not dynamic and not local_runner:
        for program in sorted(custom_programs - {"python3"}):
            if not available(program):
                check.issue("image", f"Install {program} in the evaluation image for the Workflow command.")
        if unified:
            for task in tasks:
                program = workflow_program(task.get("verifier"))
                if program and program != "python3" and not available(program, task.get("sandbox", sandbox), all_targets=False):
                    check.issue(f"tasks/{task['id']}.verifier", f"Install {program} in the evaluation image for the verifier command.")
    metered = inspect_credentials(candidates, config, sandbox, check, only, credentials=credentials)
    if sandbox:
        network = "relay" if metered else "none"
        if static:
            for task in tasks:
                if target := task.get("sandbox"):
                    requested = task.pop("_requested_network", None)
                    if requested is not None and requested != network:
                        check.issue(f"tasks/{task['id']}.network", f"Network is determined by candidate usage: expected {network}; configure usage.metering instead.")
                    target["network"] = network
        else:
            sandbox["network"] = network
        if not local_runner and (probe_standard or probe_report) and not any(issue["severity"] == "error" for issue in check.issues):
            probe_candidate_commands(check, sandbox, native_candidates, only, dynamic=dynamic)
    if dynamic and check.hosts:
        required = {HARNESSES[c["harness"]][0] for c in candidates if c.get("harness") and
                    (not only or c["id"] in only)}
        required.update(custom_programs)
        required.update(verifier_programs)
        required.update(HARNESSES[r["agent"]][0] for r in reviewers)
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
    if unified and "reference" in config and allow_native:
        if not isinstance(config["reference"], str) or config["reference"] not in {c["id"] for c in candidates}:
            check.issue("reference", "Reference must be the ID of one of the configured candidates.")
    if any(issue["severity"] == "error" for issue in check.issues):
        return check
    expanded = {key: config[key] for key in ("pricing", "repeats", "infra_retries", "schedule",
                                                    "pinned_files", "verifier_inputs", "cache_policy", "metrics",
                                                    "report_columns", "report_agent", "environment", "pass_env",
                                                    "adapter", "adapter_overhead_seconds") if key in config}
    if isinstance(config.get("report_agent"), dict) and config["report_agent"].get("runtime") != "windows":
        expanded["report_agent"] = {**config["report_agent"], "model": model}
    defaults = config.get("defaults", {})
    expanded.update(schema_version=SCHEMA_VERSION, tasks=tasks, candidates=candidates,
                    model="unknown-model" if model == "auto" else model,
                    timeout_seconds=defaults.get("timeout_seconds", BUDGETS["timeout_seconds"]),
                    verifier_timeout_seconds=defaults.get("verifier_timeout_seconds", BUDGETS["verifier_timeout_seconds"]))
    expanded.setdefault("infra_retries", 1)
    expanded.setdefault("pricing", "official")
    if sandbox and not static:
        expanded["sandbox"] = sandbox
        for task in tasks:
            if override := task.pop("_limits_override", None):
                from ..sandbox import runtime_defaults as policy
                try:
                    updated = policy.merge(policy.options(sandbox), policy.options(override))
                except EvalError as exc:
                    check.issue("container", exc)
                    return check
                task["sandbox"] = {**{k: v for k, v in sandbox.items() if k not in policy.LEGACY}, "container": updated}
    compact = {"machines": sorted({target.get("host", "local") for target, _ in check.static_targets}) if static else config.get("machines", ["local"])}
    if profile_name:
        compact["profile"] = profile_name
    if local_runner:
        compact["runner_location"] = "local"
    if sandbox and not static:
        compact["image_ref"] = config["image"]
    if static:
        compact["task_image_refs"] = image_refs
    if unified and "reference" in config:
        compact["reference"] = config["reference"]
    if template:
        compact.update(harness=template["harness"], credential_mode=template["credential_mode"])
    elif native_candidates:
        for key in ("harness", "credential_mode"):
            values = {c.get(key) for c in native_candidates}
            if len(values) == 1 and None not in values:
                compact[key] = next(iter(values))
    try:
        if dynamic:
            compact["scheduler"] = "dynamic-v1"
            compact["resource_wait_seconds"] = bounded_int(config.get("resource_wait_seconds", 300), "resource_wait_seconds")
        check.plan = build_plan(expanded, base, compact=compact, config_path=config_path)
        describe_task_verifiers(check)
        if probe_standard:
            probe_runtime_limits(check, probe_devices=probe_devices)
        if credentials and (probe_standard or probe_report):
            probe_report_agent(check, connections)
    except (OSError, EvalError, ValueError, UnicodeError) as error:
        check.issue("config", error)
    return check
