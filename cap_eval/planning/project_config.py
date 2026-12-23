"""Public evaluation authoring schema and read-only legacy compatibility adapters.

All authored projects describe candidates, a task collection and a verifier.
The resolved manifest is an execution artifact, not a second authoring syntax.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from difflib import get_close_matches
from pathlib import Path

from ..storage import EvalError
from .config import load_mapping, nonempty


CONTAINER_OPTIONS = ("container", "shm_size", "pids_limit", "tmpfs_exec", "init_shell", "env")
STATIC_OPTIONS = ("host", "remote_root", "relay_port", "devices", "device_groups", "network")
RUNTIME_FIELDS = {"image", "mounts", *CONTAINER_OPTIONS, *STATIC_OPTIONS}
BUDGETS = {"cards": 0, "timeout_seconds": 600, "verifier_timeout_seconds": 60}
DEFAULT_AGENT_ID = "raw-agent"
COMMON_FIELDS = {"tasks", "verifier", "harness", "machines", "image", "mounts", "defaults", "model", "pricing", "repeats",
                 "infra_retries", "schedule", "pinned_files", "usage", "verifier_inputs", "cache_policy",
                 "trusted_local_subscription", "resource_wait_seconds", "metrics", "report_columns", "report_agent",
                 *CONTAINER_OPTIONS}
LEGACY_COMPACT_FIELDS = COMMON_FIELDS | {"skills", "workflows", "baseline"}
PROJECT_FIELDS = COMMON_FIELDS | {"candidates", "reference", "environment", "pass_env", "adapter",
                                  "adapter_overhead_seconds", *STATIC_OPTIONS}
TASK_FIELDS = set(BUDGETS) | {"prompt", "workspace", "verifier", "metrics", "report_columns", "resources", "environment", "distributed",
                               "pinned_files", "verifier_inputs", "adapter", "backend", "benchflow_target", *RUNTIME_FIELDS}
INTERNAL_PROFILE_FIELDS = {"_reviewer_defaults", "_native_usage", "multinode", "runner_location"}


def is_unified(config):
    tasks = config.get("tasks")
    verifier = config.get("verifier")
    return (isinstance(tasks, dict) or "reference" in config
            or isinstance(verifier, dict) and "kind" in verifier
            or "candidates" in config and "schema_version" not in config
            and not isinstance(tasks, list) and "suite" not in config)


def is_legacy_compact(config):
    return isinstance(config.get("tasks"), str) or "skills" in config or "workflows" in config


def is_authored_project(config):
    return is_unified(config) or is_legacy_compact(config)


def mapping(value, label):
    if not isinstance(value, dict) or any(not isinstance(k, str) for k in value):
        raise EvalError(f"{label} must be a mapping with string keys")
    return value


def existing_path(value, base, field_name, *, directory=False):
    path = base / Path(nonempty(value, field_name)).expanduser()
    if not (path.is_dir() if directory else path.is_file()):
        raise EvalError(f"{path} does not exist. Set {field_name} to an existing {'directory' if directory else 'file'}.")
    return path.resolve()


def reject_fields(value, allowed, label):
    unknown = sorted(set(mapping(value, label)) - allowed)
    if unknown:
        suggestions = [f"{k} -> {match[0]}" for k in unknown
                       if (match := get_close_matches(k, sorted(allowed), n=1, cutoff=0.7))]
        hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
        raise EvalError(f"Unknown {label} fields: {', '.join(unknown)}.{hint}")


def has_native_candidates(config):
    if is_unified(config):
        rows = config.get("candidates", [])
        return isinstance(rows, list) and any(isinstance(row, dict) and row.get("kind") in ("skill", "agent") for row in rows)
    return bool(config.get("skills")) or config.get("baseline") is True


def require_profile_model(value, label, field="model"):
    if isinstance(value, dict) and "model" in value:
        raise EvalError(f"{label} is not supported. Set {field} in the selected Profile.")


def candidate_specs(config, check, *, unified):
    """Translate legacy shortcuts into the same candidate records used by new YAML."""
    if unified:
        rows = config.get("candidates")
        if not isinstance(rows, list) or not rows:
            check.issue("candidates", "Provide a nonempty list of candidates (kind: skill, workflow, agent, or benchflow).")
            return []
        result = []
        common = {"id", "kind", "artifact_ref", "usage", "environment"}
        by_kind = {"skill": {"path", "harness", "command", "trigger_mode", "trigger", "prompt_suffix"},
                   "agent": {"harness", "command", "artifact"}, "workflow": {"path", "command", "stdin", "prompt_file", "env", "artifact"},
                   "benchflow": {"agent"}}
        for index, row in enumerate(rows):
            key = f"candidates[{index}]"
            try:
                row = mapping(row, key)
                require_profile_model(row, f"{key}.model")
                kind = row.get("kind")
                if not isinstance(kind, str) or kind not in by_kind:
                    raise EvalError(f"{key}.kind must be skill, workflow, agent, or benchflow")
                reject_fields(row, common | by_kind[kind], key)
                if kind == "workflow" and (("path" in row) == ("command" in row)):
                    raise EvalError("Workflow requires exactly one of path (Python) or command (original argv).")
                result.append((key, dict(row)))
            except EvalError as error:
                check.issue(key, error)
        return result
    # Legacy compact input only: preserve IDs, order and diagnostics for existing users.
    result = []
    skills = config.get("skills", [])
    if not isinstance(skills, (list, dict)):
        check.issue("skills", "Use a list of Skill directories or SKILL.md paths, or a mapping from candidate IDs to those paths.")
        skills = []
    items = skills.items() if isinstance(skills, dict) else ((None, path) for path in skills)
    for index, (alias, value) in enumerate(items):
        result.append((f"skills[{index}]", {"kind": "skill", "path": value, **({"id": alias} if alias is not None else {})}))
    workflows = config.get("workflows", [])
    if not isinstance(workflows, list):
        check.issue("workflows", "Use a list of name/path or name/command mappings.")
        workflows = []
    for index, row in enumerate(workflows):
        key = f"workflows[{index}]"
        if not isinstance(row, dict) or row.keys() - {"name", "path", "command", "stdin", "prompt_file", "env"} or (("path" in row) == ("command" in row)):
            check.issue(key, "Each workflow requires name and exactly one of path or command; optional stdin, prompt_file and env adapt the original input.")
            continue
        result.append((key, {"kind": "workflow", "id": row.get("name"), **{k: v for k, v in row.items() if k != "name"}}))
    if config.get("baseline") is True:
        result.append(("baseline", {"kind": "agent"}))
    return result


def verifier_spec(value, label="verifier", *, unified):
    if not unified:
        return {"kind": "agent", **value} if isinstance(value, dict) else {"kind": "script", "path": value}
    spec = mapping(value, label)
    kind = spec.get("kind")
    fields = {"script": {"path", "command"}, "agent": {"agent", "rubric", "skills", "tools", "model", "usage", "runtime"},
              "benchflow": set()}
    if not isinstance(kind, str) or kind not in fields:
        raise EvalError(f"{label}.kind must be script, agent, or benchflow")
    reject_fields(spec, {"kind", *fields[kind]}, label)
    if kind == "script" and (("path" in spec) == ("command" in spec)):
        raise EvalError(f"{label} requires exactly one of path or command")
    return dict(spec)


def merge_verifier_defaults(shared, override):
    """Override a verifier using the same fields, without carrying another kind's options."""
    if not isinstance(shared, dict) or not isinstance(override, dict):
        return override
    if "kind" in shared and "kind" in override and override["kind"] != shared["kind"]:
        return override
    merged = {**shared, **override}
    if "command" in override and "path" not in override:
        merged.pop("path", None)
    if "path" in override and "command" not in override:
        merged.pop("command", None)
    if isinstance(shared.get("usage"), dict) and isinstance(override.get("usage"), dict):
        merged["usage"] = {**shared["usage"], **override["usage"]}
    return merged


def merge_task_overrides(local, inline, label, *, shared_verifier=None):
    """Specific fields override defaults; metric declarations remain additive."""
    merged = {**local, **inline}
    # Resolve all three layers in order. Repeating a kind preserves its options;
    # switching kinds discards the previous options, even when switching back later.
    if "verifier" in local or "verifier" in inline:
        verifier = shared_verifier
        for layer, source in ((local, f"{label}/task.yaml"), (inline, label)):
            if "verifier" in layer:
                verifier = merge_verifier_defaults(verifier, mapping(layer["verifier"], f"{source}.verifier"))
        merged["verifier"] = verifier
    if "metrics" in local and "metrics" in inline:
        left = mapping(local["metrics"], f"{label}/task.yaml.metrics")
        right = mapping(inline["metrics"], f"{label}.metrics")
        if duplicates := left.keys() & right.keys():
            raise EvalError(f"{label}: duplicate metric declarations: {', '.join(sorted(duplicates))}")
        merged["metrics"] = {**left, **right}
    if "report_columns" in local and "report_columns" in inline:
        if not isinstance(local["report_columns"], list) or not isinstance(inline["report_columns"], list):
            raise EvalError(f"{label}.report_columns must be lists")
        merged["report_columns"] = local["report_columns"] + inline["report_columns"]
    return merged


@dataclass
class TaskSource:
    id: str
    directory: Path | None
    overrides: dict
    inherited_distributed: dict | None = None


@dataclass
class TaskCollection:
    rows: list[TaskSource] = field(default_factory=list)
    issues: list[dict] = field(default_factory=list)

    def issue(self, key, error):
        self.issues.append({"field": key, "severity": "error", "message": str(error)})


def read_task_collection(config, base, *, unified):
    """Discover and merge authored tasks before applying infrastructure defaults.

    All paths remain relative to the evaluation project, including tasks.file.
    Both profile inference and planning consume these same effective overrides.
    """
    collection = TaskCollection()
    try:
        value = config.get("tasks")
        if unified and isinstance(value, str):
            raise EvalError("Use tasks.directory in unified YAML, for example tasks: {directory: ./tasks}.")
        spec = mapping(value, "tasks") if unified else {"directory": value}
        reject_fields(spec, {"directory", "entries", "file"}, "tasks")
        if "file" in spec:
            if set(spec) != {"file"}:
                raise EvalError("Use tasks.file alone, or tasks.directory / tasks.entries directly.")
            source = existing_path(spec["file"], base, "tasks.file")
            spec = load_mapping(source)
            reject_fields(spec, {"directory", "entries"}, "tasks.file")
        inline = mapping(spec.get("entries", {}), "tasks.entries")
        root = None
        discovered = {}
        if "directory" in spec:
            root = existing_path(spec["directory"], base, "tasks.directory" if unified else "tasks", directory=True)
            for path in sorted(root.iterdir()):
                if path.name.startswith("."):
                    continue
                if path.is_dir():
                    if unified or (path / "prompt.md").is_file():
                        discovered[path.name] = path
                    else:
                        collection.issue(f"tasks/{path.name}", f"Missing {path / 'prompt.md'}. Rename the task prompt to prompt.md or remove the non-task directory from tasks/.")
                elif path.suffix.lower() == ".md" and path.name.lower() != "readme.md":
                    collection.issue(f"tasks/{path.name}", f"Expected tasks/<id>/prompt.md; move {path.name} into a task subdirectory.")
        for identifier in inline:
            discovered.setdefault(identifier, None)
        if not discovered:
            raise EvalError(f"No tasks with prompt.md found in {root}. Add a task subdirectory." if root else
                            "Specify tasks.directory or explicit tasks.entries with prompt files.")
    except (OSError, EvalError) as error:
        collection.issue("tasks", error)
        return collection
    for identifier, path in discovered.items():
        key = f"tasks/{identifier}"
        try:
            task_file = path / "task.yaml" if path else None
            override = load_mapping(task_file) if task_file and task_file.exists() else {}
            inherited_distributed = override.get("distributed")
            if unified:
                reject_fields(override, TASK_FIELDS, f"{key}/task.yaml")
                declared = mapping(inline.get(identifier, {}), f"tasks.entries.{identifier}")
                reject_fields(declared, TASK_FIELDS, f"tasks.entries.{identifier}")
                require_profile_model(override.get("verifier"), f"{key}/task.yaml verifier.model", "reviewer.model")
                require_profile_model(declared.get("verifier"), f"tasks.entries.{identifier}.verifier.model", "reviewer.model")
                override = merge_task_overrides(override, declared, key, shared_verifier=config.get("verifier"))
            elif override.keys() - (BUDGETS.keys() | {"metrics", "report_columns"}):
                raise EvalError("Task overrides support budgets, metrics, and report_columns.")
            collection.rows.append(TaskSource(identifier, path, override,
                                              inherited_distributed if isinstance(inherited_distributed, dict) else None))
        except (OSError, EvalError) as error:
            collection.issue(key, error)
    return collection


def inherited_reviewer(spec, config, sandbox):
    """Infrastructure defaults apply to every Agent verifier, including task overrides."""
    defaults = {"agent": config.get("harness", "auto"), "model": config.get("model", "auto"),
                "runtime": "docker" if sandbox else "local", **config.get("_reviewer_defaults", {})}
    supplied = {k: deepcopy(v) for k, v in spec.items() if k != "kind"}
    result = {**defaults, **supplied}
    if isinstance(supplied.get("usage"), dict) and isinstance(defaults.get("usage"), dict):
        result["usage"] = {**defaults["usage"], **supplied["usage"]}
    return result
