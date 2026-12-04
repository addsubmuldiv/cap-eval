"""Convention-based authoring syntax, normalized before manifest creation."""
from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

from .storage import EvalError

ADAPTER = str(Path(__file__).with_name("adapters.py").resolve())
AGENTS = {"codex": "codex", "claude-code": "claude", "opencode": "opencode"}
PROFILES = {
    "local": {},
    "codex-local": {"agent": "codex"},
    "claude-local": {"agent": "claude-code"},
    "opencode-local": {"agent": "opencode"},
}
RESERVED_ENV = {"CAP_EVAL_" + key for key in (
    "ROOT", "WORKSPACE", "PROMPT_FILE", "ATTEMPT_DIR", "USAGE_FILE", "VERDICT_FILE",
    "MODEL", "TASK_ID", "CANDIDATE_ID", "REPEAT", "TIMEOUT_SECONDS", "PHASE",
)}


def mapping(value, label):
    if not isinstance(value, dict) or any(not isinstance(k, str) for k in value):
        raise EvalError(f"{label} must be a mapping")
    return value


def keys(value, allowed, label):
    if unknown := value.keys() - set(allowed.split()):
        raise EvalError(f"Unknown {label} field(s): {', '.join(sorted(unknown))}")


def path_string(value, label):
    if not isinstance(value, str) or not value.strip():
        raise EvalError(f"{label} must be a path")
    return value


def script_command(value, base):
    if isinstance(value, list):
        if not value or any(not isinstance(v, str) for v in value):
            raise EvalError("command must contain string arguments")
        # Resolve existing relative file arguments against the project rather
        # than the candidate's temporary working directory.
        result = []
        for argument in value:
            try:
                candidate = base / argument
                result.append(str(candidate.resolve()) if argument and candidate.is_file() else argument)
            except OSError:
                result.append(argument)
        if Path(result[0]).is_absolute() and Path(result[0]).suffix == ".py":
            return ["{python}", *result]
        if Path(result[0]).is_absolute() and Path(result[0]).suffix == ".sh":
            return ["bash", *result]
        return result
    path = (base / path_string(value, "command")).resolve()
    if not path.is_file():
        raise EvalError(f"Command file does not exist: {path}")
    if path.suffix == ".py":
        return ["{python}", str(path)]
    if path.suffix == ".sh":
        return ["bash", str(path)]
    return [str(path)]


def profile(name, base):
    from .config import load_mapping

    profiles = dict(PROFILES)
    for path in (Path.home() / ".cap-eval" / "profiles.yaml", base / "profiles.yaml"):
        if path.is_file():
            profiles.update(mapping(load_mapping(path), "profiles"))
    if not isinstance(name, str) or name not in profiles:
        raise EvalError(f"Unknown runtime profile: {name}; define it in profiles.yaml")
    result = mapping(profiles[name], f"profile {name}")
    keys(result, "agent model timeout_seconds verifier_timeout_seconds usage environment requires_env env", "profile")
    required = result.get("requires_env", [])
    if not isinstance(required, list) or any(not isinstance(v, str) or not v for v in required):
        raise EvalError("requires_env must be a list of environment variable names")
    env = mapping(result.get("env", {}), "profile env")
    for key, value in env.items():
        if (not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or not isinstance(value, str)
                or key.upper() in RESERVED_ENV):
            raise EvalError("profile env must contain strings and cannot override trial protocol variables")
        if re.search(r"(?i)(token|password|secret|api[_-]?key|credential|auth)", key):
            raise EvalError(f"Keep credential {key} in the parent environment; use requires_env instead")
    return result


def discover_tasks(value, base):
    root = (base / path_string(value, "tasks")).resolve()
    if not root.is_dir():
        raise EvalError(f"Tasks directory does not exist: {root}")
    tasks = []
    for path in sorted(root.iterdir()):
        if path.name.startswith("."):
            continue
        if path.is_file() and path.suffix.lower() == ".md":
            tasks.append({"id": path.stem, "prompt": str(path)})
        elif path.is_dir() and (path / "prompt.md").is_file():
            task = {"id": path.name, "prompt": str(path / "prompt.md")}
            if (path / "workspace").is_dir():
                task["workspace"] = str(path / "workspace")
            if (path / "rubric.md").is_file():
                task["rubric"] = str(path / "rubric.md")
            tasks.append(task)
    if not tasks:
        raise EvalError(f"No tasks found in {root}; add <task>.md or <task>/prompt.md")
    return tasks


def normalize(config, base):
    if not isinstance(config.get("candidates"), dict) and not isinstance(config.get("tasks"), str):
        return config
    keys(config, "schema_version tasks candidates runtime model timeout_seconds verifier_timeout_seconds repeats infra_retries verifier usage pricing environment pinned_files workspace", "evaluation")
    name = config.get("runtime", "local")
    settings = profile(name, base)
    defaults = {k: v for k, v in settings.items() if k not in ("agent", "requires_env", "env")}
    result = {**defaults, **config}
    result["schema_version"] = config.get("schema_version", 1)
    result["model"] = result.get("model", "default")
    result["timeout_seconds"] = result.get("timeout_seconds", 1800)
    result["verifier_timeout_seconds"] = result.get("verifier_timeout_seconds", 300)
    result["usage"] = {**mapping(settings.get("usage", {}), "profile usage"),
                       **mapping(config.get("usage", {}), "usage")}
    result["environment"] = {**mapping(settings.get("environment", {}), "profile environment"),
                             **mapping(config.get("environment", {}), "environment")}
    result["simple"] = {"profile": name, "requires_env": settings.get("requires_env", []),
                        "env": settings.get("env", {})}
    candidates = []
    for identity, raw in mapping(config.get("candidates"), "candidates").items():
        raw = {"agent": raw} if isinstance(raw, str) else mapping(raw, f"candidate {identity}")
        keys(raw, "agent skill plugin command artifact_ref usage environment", f"candidate {identity}")
        entry = {"id": identity, **raw}
        kind = raw.get("agent", settings.get("agent"))
        if "command" in raw:
            if any(key in raw for key in ("agent", "skill", "plugin")):
                raise EvalError(f"{identity}: use command or agent/skill/plugin, not both")
            entry["entry"] = script_command(raw["command"], base)
            entry["artifact_ref"] = raw.get("artifact_ref", identity)
        else:
            if not isinstance(kind, str) or kind not in AGENTS:
                raise EvalError(f"{identity}: choose agent from {', '.join(AGENTS)} or provide command")
            entry["agent"] = kind
            entry["entry"] = ["{python}", ADAPTER, "candidate", kind]
            if "skill" in raw:
                source = (base / path_string(raw["skill"], "skill")).resolve()
                if not (source / "SKILL.md").is_file():
                    raise EvalError(f"{identity}: skill must be a directory containing SKILL.md")
                from .config import entries
                entries([{"id": source.name}], "skill")
                entry["entry"] += ["--skill", "{attempt_dir}/skill", "--skill-name", source.name]
            if "plugin" in raw:
                source = (base / path_string(raw["plugin"], "plugin")).resolve()
                if kind != "claude-code" or not (source / ".claude-plugin" / "plugin.json").is_file():
                    raise EvalError(f"{identity}: plugin requires Claude Code and a .claude-plugin/plugin.json manifest")
                entry["entry"] += ["--plugin", "{attempt_dir}/plugin"]
            entry["usage"] = {"format": kind, **mapping(raw.get("usage", {}), "candidate usage")}
            if entry["usage"]["format"] != kind:
                raise EvalError(f"{identity}: native usage format must match agent")
            entry["artifact_ref"] = raw.get("artifact_ref", f"{kind}:local")
        candidates.append(entry)
    result["candidates"] = candidates
    tasks = discover_tasks(config.get("tasks", "tasks"), base)
    verifier = config.get("verifier")
    if verifier is None:
        has_rubric = (base / "rubric.md").is_file() or any("rubric" in task for task in tasks)
        scripts = [name for name in ("verify.py", "verify.sh") if (base / name).is_file()]
        if len(scripts) > 1:
            raise EvalError("Multiple verifier scripts found; specify verifier.command explicitly")
        if has_rubric and scripts:
            verifier = {"type": "hybrid", "rubric": "rubric.md", "command": scripts[0]}
        elif has_rubric:
            verifier = {"type": "agent", "rubric": "rubric.md"}
        elif scripts:
            verifier = {"type": "script", "command": scripts[0]}
    if verifier is None:
        raise EvalError("Provide rubric.md or verifier (agent, script, hybrid, or explicit manual)")
    if verifier is not None:
        verifier = mapping(verifier, "verifier")
        keys(verifier, "type agent model rubric command usage", "verifier")
        kind = verifier.get("type", "agent")
        if kind not in ("agent", "script", "hybrid", "manual"):
            raise EvalError("verifier.type must be agent, script, hybrid, or manual")
        if ("command" in verifier) != (kind in ("script", "hybrid")):
            raise EvalError("script/hybrid verification requires command; other modes do not accept it")
        if kind in ("manual", "script") and verifier.keys() & {"agent", "model", "rubric", "usage"}:
            raise EvalError(f"{kind} verifier does not accept agent, model, rubric, or usage")
        if kind == "manual":
            verifier = None
    result["verifier"] = None
    for task in tasks:
        task["simple"] = True
        if "workspace" not in task and "workspace" in config:
            task["workspace"] = config["workspace"]
        rubric = task.pop("rubric", None)
        if verifier is None:
            if rubric:
                raise EvalError(f"{task['id']}: rubric requires an agent or hybrid verifier")
            continue
        kind = verifier.get("type", "agent")
        cmd = ["{python}", ADAPTER, "verify", kind]
        if kind in ("agent", "hybrid"):
            judge = verifier.get("agent", "claude-code" if settings.get("agent") == "claude-code" else "codex")
            if judge not in ("codex", "claude-code"):
                raise EvalError("Agent verification currently supports codex and claude-code")
            rubric = rubric or verifier.get("rubric", "rubric.md")
            task["rubric"] = rubric
            model = verifier.get("model", result["model"])
            if not isinstance(model, str) or not model.strip():
                raise EvalError("verifier.model must be a nonempty string")
            task["judge"] = judge
            task["judge_model"] = model
            from .usage import usage_settings
            task["judge_usage"] = usage_settings({**mapping(verifier.get("usage", {}), "verifier usage"), "format": judge})
            if "metering" in task["judge_usage"]:
                raise EvalError("Built-in judge uses native usage logs; custom metering needs a custom verifier")
            cmd += ["--agent", judge, "--model", model, "--rubric", "{attempt_dir}/rubric.md",
                    "--usage", json.dumps(task["judge_usage"], ensure_ascii=False)]
        elif rubric:
            raise EvalError(f"{task['id']}: rubric requires an agent or hybrid verifier")
        if kind in ("script", "hybrid"):
            cmd += ["--", *script_command(verifier["command"], base)]
        task["verifier"] = cmd
    result["tasks"] = tasks
    return result


def executable(name, *, path=None):
    path = shutil.which(AGENTS[name], path=path)
    if not path:
        raise EvalError(f"Agent {name} is not installed or not on PATH ({AGENTS[name]})")
    return path


def preflight(manifest, selected=None):
    if "simple" not in manifest:
        return
    profile_env = manifest["simple"]["env"]
    missing = [key for key in manifest["simple"]["requires_env"] if not profile_env.get(key, os.environ.get(key))]
    if missing:
        raise EvalError(f"Missing runtime environment variables: {', '.join(missing)}")
    agents = {c["agent"] for c in manifest["candidates"]
              if "agent" in c and (selected is None or c["id"] in selected)}
    agents.update(t["judge"] for t in manifest["tasks"] if "judge" in t)
    for agent in sorted(agents):
        executable(agent, path=profile_env.get("PATH"))
    commands = [c["entry"] for c in manifest["candidates"]
                if "agent" not in c and (selected is None or c["id"] in selected)]
    commands.extend(t["verifier"][t["verifier"].index("--") + 1:] for t in manifest["tasks"]
                    if t["verifier"] and "--" in t["verifier"])
    for argv in commands:
        program = argv[0]
        if program == "{python}" or program.startswith(("{root}", "{config_dir}")):
            continue
        if not shutil.which(program, path=profile_env.get("PATH")):
            raise EvalError(f"Command executable not found: {program}")


def init_project(path, *, agent="codex", verifier="agent"):
    from .storage import write_text

    path = path.resolve()
    if path.exists() and (not path.is_dir() or any(path.iterdir())):
        raise EvalError(f"Project directory must be new or empty: {path}")
    if verifier not in ("agent", "script", "hybrid", "manual") or agent not in AGENTS:
        raise EvalError("Unknown project template or agent")
    template = Path(__file__).with_name("templates") / verifier
    shutil.copytree(template, path, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
    # Keep the checked-in template directly usable with Codex while permitting
    # init --agent to customize the same template without losing comments.
    config = path / "eval.yaml"
    judge = "codex" if agent == "opencode" else agent
    content = config.read_text(encoding="utf-8").replace("  baseline: codex\n", f"  baseline: {agent}\n")
    content = content.replace("  agent: codex\n", f"  agent: {judge}\n")
    content = content.replace("  #   agent: codex\n", f"  #   agent: {agent}\n")
    write_text(config, content)
    return path
