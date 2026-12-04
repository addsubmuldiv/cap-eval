from __future__ import annotations

import platform
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

import yaml

from .pricing import load_prices, validate_prices
from .storage import EvalError, copy_pinned, file_digest, json_digest, path_digest, read_json, write_json
from .usage import usage_settings


SCHEMA_VERSION = 1
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")


@dataclass(frozen=True)
class Plan:
    config_dir: Path
    manifest: dict
    sources: dict[Path, tuple[Path, str]]


class ConfigLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        keys = [self.construct_object(key, deep=deep) for key, _ in node.value
                if key.tag != "tag:yaml.org,2002:merge"]
        if len(set(keys)) != len(keys):
            raise EvalError("Configuration contains a duplicate mapping key")
        return super().construct_mapping(node, deep=deep)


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
            raise EvalError(f"Invalid {label} id: {identifier}")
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


def pinned_files(value, config_dir: Path, sources: dict) -> list[dict]:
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
        pinned = register_input(sources, entry, config_dir, Path("controls") / str(index), directory=False)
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


def load_tasks(config: dict, config_dir: Path, sources: dict) -> list[dict]:
    suite, base = task_documents(config, config_dir)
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
            "workspace": (register_input(sources, entry.get("workspace"), base, prefix / "workspace", directory=True)
                          if "workspace" in entry or not entry.get("simple") else None),
            "verifier": verifier,
            "verifier_files": command_files(verifier, config_dir),
            "environment": metadata(entry.get("environment", {}), f"{prefix} environment"),
        }
        if entry.get("simple"):
            if "rubric" in entry:
                task["rubric"] = register_input(sources, entry["rubric"], base, prefix / "rubric", directory=False)
                task["judge"] = entry["judge"]
                task["judge_model"] = entry["judge_model"]
                task["judge_usage"] = usage_settings(entry["judge_usage"])
        if backend == "benchflow":
            if verifier is not None:
                raise EvalError(f"{prefix} uses the verifier in its native BenchFlow task")
            task["benchflow_target"] = register_input(
                sources, entry.get("benchflow_target"), base, prefix / "benchflow-target", directory=True,
            )
        tasks.append(task)
    return tasks


def load_candidates(config: dict, config_dir: Path, backends: set[str]) -> list[dict]:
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
        if "benchflow" in backends:
            candidate["benchflow_agent"] = nonempty(entry.get("benchflow_agent"), f"{candidate_id} benchflow_agent")
        usage = {**default_usage, **usage_settings(entry.get("usage", {}))}
        if usage:
            candidate["usage"] = usage
        if config.get("simple") and "agent" in entry:
            candidate["agent"] = entry["agent"]
            for artifact in ("skill", "plugin"):
                if artifact in entry:
                    candidate[artifact + "_source"] = entry[artifact]
        candidates.append(candidate)
    return candidates


def load_plan(path: Path) -> Plan:
    from .simple import normalize

    path = path.resolve()
    config = normalize(load_mapping(path), path.parent)
    if type(config.get("schema_version")) is not int or config["schema_version"] != SCHEMA_VERSION:
        raise EvalError(f"schema_version must be {SCHEMA_VERSION}")
    sources = {}
    tasks = load_tasks(config, path.parent, sources)
    candidates = load_candidates(config, path.parent, {task["backend"] for task in tasks})
    for candidate in candidates:
        for artifact in ("skill", "plugin"):
            if artifact + "_source" in candidate:
                candidate[artifact] = register_input(sources, candidate.pop(artifact + "_source"), path.parent,
                                                     Path("candidates") / candidate["id"] / artifact, directory=True)
                candidate["artifact_ref"] += "@sha256:" + candidate[artifact]["sha256"]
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
    if "pinned_files" in config:
        manifest["pinned_files"] = pinned_files(config["pinned_files"], path.parent, sources)
    if "pricing" in config:
        manifest["pricing"] = load_prices(nonempty(config["pricing"], "pricing"), path.parent)
    if "simple" in config:
        manifest["simple"] = config["simple"]
    manifest["fingerprint"] = json_digest(manifest)
    return Plan(path.parent, manifest, sources)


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
    manifest_path = run_dir / "manifest.json"
    if manifest_path.exists():
        existing = load_manifest(run_dir)
        if existing["fingerprint"] != plan.manifest["fingerprint"]:
            raise EvalError("Run manifest differs from the current configuration or pinned inputs")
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
            copy_pinned(source, staged / destination, digest)
        staged.rename(inputs)
