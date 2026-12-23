"""Machine-local reusable defaults; business inputs are never stored here."""
from __future__ import annotations

from copy import deepcopy
import os
from pathlib import Path
import re

import yaml

from ..accounting.usage import HOST_CODEX_SUBSCRIPTION, subscription_gateway, usage_settings
from ..sandbox import runtime_defaults as runtime_policy
from ..storage import EvalError, run_lock, write_text
from .config import SAFE_ID, load_mapping

PROFILE_FIELDS = {*runtime_policy.GROUPS, "harness", "model", "runtime", "runner_location", "credential_mode", "trusted_local_subscription", "machines", "image",
                  "mounts", "env", "init_shell", "shm_size", "pids_limit", "tmpfs_exec", "usage", "pricing", "defaults",
                  "resource_wait_seconds", "cache_policy", "reviewer", "report_agent", "multinode"}
REVIEWER_FIELDS = {"agent", "model", "runtime", "usage", "credential_mode"}
BUILTIN = {
    "default_profile": "local-auto",
    "profiles": {
        "local-auto": {"harness": "auto", "model": "auto", "runtime": "local", "credential_mode": "auto",
                       "trusted_local_subscription": True, "reviewer": {"agent": "auto", "model": "auto"},
                       "defaults": {"verifier_timeout_seconds": 600}},
        "local-codex": {"harness": "codex", "model": "auto", "runtime": "local", "credential_mode": "subscription",
                        "reviewer": {"agent": "codex", "model": "auto"}, "defaults": {"verifier_timeout_seconds": 600}},
        "local-claude": {"harness": "claude-code", "model": "auto", "runtime": "local", "credential_mode": "subscription",
                         "reviewer": {"agent": "claude-code", "model": "auto"}, "defaults": {"verifier_timeout_seconds": 600}},
        "local-api": {"harness": "auto", "model": "auto", "runtime": "local", "credential_mode": "api",
                      "reviewer": {"agent": "auto", "model": "auto"}, "defaults": {"verifier_timeout_seconds": 600}},
        "docker-linux": {"harness": "codex", "model": "auto", "runtime": "docker", "credential_mode": "api",
                         "machines": ["local"], "image": "eval-review:v1",
                         "reviewer": {"agent": "codex", "model": "auto"}, "defaults": {"verifier_timeout_seconds": 600}},
    },
}


def config_path():
    override = os.environ.get("CAP_EVAL_CONFIG")
    return Path(override).expanduser().resolve() if override else Path.home() / ".cap-eval" / "config.yaml"


def mapping(value, name):
    if not isinstance(value, dict) or any(not isinstance(k, str) for k in value):
        raise EvalError(f"{name} must be a mapping")
    return value


def reject_fields(value, allowed, name):
    if unknown := value.keys() - allowed:
        raise EvalError(f"Unknown {name} fields: {', '.join(sorted(unknown))}. Software profiles accept infrastructure defaults only.")


def mode_value(value, name):
    if value not in ("auto", "api", "subscription"):
        raise EvalError(f"{name} must be auto, api, or subscription")
    return value


def validate_profile(profile, name):
    p = mapping(profile, f"Profile {name}")
    reject_fields(p, PROFILE_FIELDS, f"profile {name}")
    runtime = p.get("runtime", "docker" if p.get("image") else "local")
    if runtime not in ("local", "docker"):
        raise EvalError(f"{name}.runtime must be local or docker")
    if p.keys() & set(runtime_policy.GROUPS):
        if runtime != "docker":
            raise EvalError(f"{name}: container settings require Docker")
        runtime_policy.options(p, profile=True)
    mode = mode_value(p.get("credential_mode", "auto"), f"{name}.credential_mode")
    if runtime == "docker" and (not isinstance(p.get("image"), str) or not p["image"].strip()):
        raise EvalError(f"{name}: Docker runtime requires image")
    if runtime == "local" and (p.get("image") or p.get("machines", ["local"]) != ["local"]):
        raise EvalError(f"{name}: local runtime cannot declare image or remote machines")
    host_subscription = isinstance(p.get("usage"), dict) and p["usage"].get("metering") == HOST_CODEX_SUBSCRIPTION
    if p.get("runner_location", "container") not in ("container", "local"):
        raise EvalError(f"{name}.runner_location must be local or container")
    if p.get("runner_location") == "local" and (
            not host_subscription or p.get("multinode", {}).get("backend") != "ssh-docker"):
        raise EvalError(f"{name}: local Runner requires host Codex subscription and SSH Docker workers")
    if host_subscription and (runtime != "docker" or mode != "subscription"):
        raise EvalError(f"{name}: {HOST_CODEX_SUBSCRIPTION} requires Docker and credential_mode: subscription")
    if runtime == "docker" and (p.get("trusted_local_subscription") or mode == "subscription" and not host_subscription):
        raise EvalError(f"{name}: subscription reuse is only allowed in trusted local mode")
    if "trusted_local_subscription" in p and type(p["trusted_local_subscription"]) is not bool:
        raise EvalError(f"{name}.trusted_local_subscription must be boolean")
    if mode == "subscription" and p.get("trusted_local_subscription") is False:
        raise EvalError(f"{name}: subscription mode conflicts with trusted_local_subscription: false")
    if mode == "api" and p.get("trusted_local_subscription") is True:
        raise EvalError(f"{name}: API mode conflicts with trusted_local_subscription: true")
    for key in ("harness",):
        if key in p and p[key] not in ("auto", "codex", "claude-code"):
            raise EvalError(f"{name}.{key} must be auto, codex, or claude-code")
    model = p.get("model", "auto")
    if not isinstance(model, str) or not re.fullmatch(r"[\w./:+-]{1,160}", model) or model == "unknown-model":
        raise EvalError(f"{name}.model must be a model ID or auto")
    usage_settings(p.get("usage", {}))
    if "env" in p:
        for key, val in mapping(p["env"], f"{name}.env").items():
            if re.search(r"(?i)(token|secret|password|credential|auth|api[_-]?key)", key):
                raise EvalError(f"{name}.env: credential {key} belongs in the host environment, not a profile")
            if not isinstance(val, str):
                raise EvalError(f"{name}.env values must be strings")
    if "defaults" in p:
        reject_fields(mapping(p["defaults"], f"{name}.defaults"), {"cards", "timeout_seconds", "verifier_timeout_seconds"}, f"{name}.defaults")
    reviewer = mapping(p.get("reviewer", {}), f"{name}.reviewer")
    reject_fields(reviewer, REVIEWER_FIELDS, f"{name}.reviewer")
    if "agent" in reviewer and reviewer["agent"] not in ("auto", "codex", "claude-code"):
        raise EvalError(f"{name}.reviewer.agent must be auto, codex, or claude-code")
    if "runtime" in reviewer and reviewer["runtime"] != runtime:
        raise EvalError(f"{name}.reviewer.runtime must match the profile runtime")
    if "credential_mode" in reviewer:
        reviewer_mode = mode_value(reviewer["credential_mode"], f"{name}.reviewer.credential_mode")
        if runtime == "docker" and reviewer_mode == "subscription":
            raise EvalError(f"{name}: reviewer subscription requires trusted local mode")
    usage_settings(reviewer.get("usage", {}))
    if "report_agent" in p:
        from .report_metrics import windows_report_profile
        windows_report_profile(p["report_agent"])
    if "multinode" in p:
        from ..sandbox.distributed import validate_pool
        validate_pool(p["multinode"])
        if runtime != "docker":
            raise EvalError(f"{name}.multinode requires a Docker agent runtime")
    return p


def validate_profile_name(name):
    if not isinstance(name, str) or not SAFE_ID.fullmatch(name) or name in ("none", "default"):
        raise EvalError(f"Invalid/reserved profile name: {name}")


def validate_software(data):
    reject_fields(data, {"default_profile", "profiles"}, "software config")
    profiles = mapping(data.get("profiles"), "profiles")
    if not profiles:
        raise EvalError("Software config needs at least one profile")
    for name, profile in profiles.items():
        validate_profile_name(name)
        validate_profile(profile, name)
    default = data.get("default_profile")
    if not isinstance(default, str) or default not in profiles:
        raise EvalError("default_profile must name a configured profile")
    return data


def load_software(path=None):
    path = path or config_path()
    if not path.exists():
        return deepcopy(BUILTIN), False
    return validate_software(load_mapping(path)), True


def selected_profile(data, selected):
    name = data["default_profile"] if selected in (None, "default") else selected
    if not isinstance(name, str) or name not in data["profiles"]:
        profiles = ", ".join(sorted(data["profiles"]))
        raise EvalError(f"Unknown profile {name!r}. Available profiles: {profiles or '(none)'}")
    return name, deepcopy(data["profiles"][name])


def apply_credential(target, mode):
    usage = dict(target.get("usage", {}))
    if mode == "subscription":
        if usage.get("metering") not in (None, HOST_CODEX_SUBSCRIPTION) or usage.get("billing") not in (None, "subscription"):
            raise EvalError("Subscription profile conflicts with API metering/billing")
        usage["billing"] = "subscription"
    elif mode == "api":
        if usage.get("billing") == "subscription" and not subscription_gateway(usage):
            raise EvalError("API profile conflicts with subscription billing")
        usage.setdefault("billing", "api")
    if usage:
        target["usage"] = usage


def resolve_project_config(project, base, override=None, *, path=None, existing=None):
    """Return infrastructure and the same task collection the planner will use."""
    from .project_config import is_unified, read_task_collection
    collection = read_task_collection(project, base, unified=True) if is_unified(project) else None
    merged, name = merge_config(project, override, path=path, task_collection=collection, base=base, existing=existing)
    return merged, name, collection


def merge_config(project, override=None, *, path=None, task_collection=None, base=None, existing=None):
    """Resolve infrastructure before planning; old explicit plans remain readable."""
    from .project_config import (
        INTERNAL_PROFILE_FIELDS, has_native_candidates, is_authored_project, is_unified, read_task_collection,
        require_profile_model,
    )
    if project.keys() & INTERNAL_PROFILE_FIELDS:
        raise EvalError("Internal profile fields cannot be supplied in eval.yaml")
    requested = override if override is not None else project.get("profile")
    business = {k: deepcopy(v) for k, v in project.items() if k != "profile"}
    unified = is_unified(business)
    if is_authored_project(business):
        require_profile_model(business, "eval.yaml model")
        require_profile_model(business.get("verifier"), "eval.yaml verifier.model", "reviewer.model")
        require_profile_model(business.get("report_agent"), "eval.yaml report_agent.model")
        if isinstance(business.get("report_agent"), dict) and business["report_agent"].get("runtime") == "windows":
            raise EvalError("Windows 报告 Agent 请在 Profile 里配置。")
    if requested == "none":
        return business, None
    if not is_authored_project(business):
        if requested is not None:
            raise EvalError("Profiles are supported for project YAML (including legacy compact YAML). Legacy full YAML already defines its execution conditions; use profile: none.")
        return business, None
    path = path or config_path()
    if requested is None:
        # New authored projects and auto have one default, even before the first
        # config init. An older unprofiled archive can resume its original route,
        # but only if the recompiled manifest still matches in full.
        if unified and existing is not None and not existing.get("quickstart", {}).get("profile"):
            return business, None
        if not unified and not path.exists():
            return business, None
    data, _ = load_software(path)
    name, profile = selected_profile(data, requested)
    validate_profile(profile, name)
    if "report_agent" in profile and "report_agent" in business:
        raise EvalError("报告 Agent 已在 Profile 配置，请移除项目里的 report_agent。")
    runtime = profile.pop("runtime", "docker" if profile.get("image") else "local")
    mode = profile.pop("credential_mode", "auto")
    reviewer = profile.pop("reviewer", {})
    host_subscription = profile.get("usage", {}).get("metering") == HOST_CODEX_SUBSCRIPTION
    reviewer_mode = reviewer.pop("credential_mode", "api" if host_subscription else mode)
    if host_subscription:
        apply_credential(profile, mode)
    # An explicitly supplied image is a project-level switch to Docker, including
    # for legacy projects. Do not carry local subscription settings into it.
    if unified and task_collection is None:
        task_collection = read_task_collection(business, base or Path.cwd(), unified=True)
    task_docker = task_collection is not None and any(row.overrides.get("image") for row in task_collection.rows)
    explicit_docker = business.get("image") or task_docker
    if explicit_docker and runtime == "local":
        runtime = "docker"
        mode = reviewer_mode = "api"
        reviewer.pop("runtime", None)
    if business.get("trusted_local_subscription") is False and mode == "subscription":
        mode = "api"
    if business.get("trusted_local_subscription") is False and reviewer_mode == "subscription":
        reviewer_mode = "api"
    defaults = deepcopy(profile)
    if "pricing" in defaults and isinstance(defaults["pricing"], str) and defaults["pricing"] not in ("official", "litellm"):
        defaults["pricing"] = str((path.parent / defaults["pricing"]).resolve())
    defaults["trusted_local_subscription"] = runtime == "local" and (
        mode == "subscription" or (mode == "auto" and defaults.get("trusted_local_subscription", False))
        or ((unified or isinstance(business.get("verifier"), dict)) and reviewer_mode == "subscription"))
    if (unified and runtime == "docker" and explicit_docker and defaults.get("usage", {}).get("billing") == "subscription"
            and not subscription_gateway(defaults["usage"])):
        defaults["usage"].pop("billing")
    # Only native candidates are automatically authenticated by the native harness.
    native_defaults = deepcopy(defaults) if unified else defaults
    if has_native_candidates(business):
        if (runtime == "docker" and native_defaults.get("usage", {}).get("billing") == "subscription" and explicit_docker
                and not subscription_gateway(native_defaults["usage"])):
            native_defaults["usage"].pop("billing")
        apply_credential(native_defaults, mode)
    if defaults.keys() & set(runtime_policy.GROUPS) or "container" in business:
        policy = runtime_policy.merge(runtime_policy.options(defaults, profile=True), runtime_policy.options(business))
        for key in (*runtime_policy.GROUPS, *runtime_policy.LEGACY):
            defaults.pop(key, None)
        for key in runtime_policy.LEGACY:
            business.pop(key, None)
        business["container"] = policy
    merged = {**defaults, **business}
    for field in ("defaults", "usage", "env"):
        if field in business and isinstance(business[field], dict) and isinstance(defaults.get(field), dict):
            merged[field] = {**defaults[field], **business[field]}
    # Business rubric/tools/skills remain project owned; only reviewer infrastructure is inherited.
    if unified or isinstance(business.get("verifier"), dict):
        reviewer_defaults = {"agent": profile.get("harness", "auto"), "model": profile.get("model", "auto"), "runtime": runtime, **reviewer}
        if (runtime == "docker" and reviewer_defaults.get("usage", {}).get("billing") == "subscription" and explicit_docker
                and not subscription_gateway(reviewer_defaults["usage"])):
            reviewer_defaults["usage"].pop("billing")
        apply_credential(reviewer_defaults, reviewer_mode)
        if unified:
            # Retain defaults for task.yaml and per-task Agent verifiers, without
            # turning script verifiers or black-box Workflows into model clients.
            merged["_reviewer_defaults"] = reviewer_defaults
            native_usage = native_defaults.get("usage", {})
            merged["_native_usage"] = {**native_usage, **business.get("usage", {})} if isinstance(business.get("usage", {}), dict) else native_usage
        else:
            supplied = business["verifier"]
            merged["verifier"] = {**reviewer_defaults, **supplied}
            if isinstance(supplied.get("usage"), dict) and isinstance(reviewer_defaults.get("usage"), dict):
                merged["verifier"]["usage"] = {**reviewer_defaults["usage"], **supplied["usage"]}
    # Never implicitly permit subscription in a container. Users may explicitly select a compatible profile.
    if (merged.get("image") or task_docker) and merged.get("trusted_local_subscription"):
        raise EvalError("Effective config mixes Docker with trusted local subscription. Select an API/Docker profile or override trusted_local_subscription: false and API billing.")
    if not merged.get("image") and merged.get("machines", ["local"]) != ["local"]:
        raise EvalError("Remote execution requires a Docker image; choose a Docker profile.")
    return merged, name


def create_software_config(path, config):
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as stream:
            stream.write("# CapEval infrastructure defaults. Keep secrets in environment variables or CLI login.\n"
                         "# docker-linux is an example: build/pull its image and set machines before selecting it.\n")
            yaml.safe_dump(config, stream, sort_keys=False, allow_unicode=True)
    except FileExistsError as error:
        raise EvalError(f"Software config already exists: {path}; edit it instead") from error
    return path


def software_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    return run_lock(path.parent, lock_name=f".{path.name}.lock")


def save_software(path, config, *, exists):
    if exists:
        write_text(path, yaml.safe_dump(config, sort_keys=False, allow_unicode=True), preserve_mode=True)
    else:
        create_software_config(path, config)


def init_software(path=None):
    path = path or config_path()
    with software_lock(path):
        return create_software_config(path, deepcopy(BUILTIN))


def use_profile(name, path=None):
    path = path or config_path()
    with software_lock(path):
        config, exists = load_software(path)
        selected, _ = selected_profile(config, name)
        config["default_profile"] = selected
        save_software(path, config, exists=exists)
    return selected
