"""Bind trusted host execution to CapEval's distributed adapter code and launch contract."""

from __future__ import annotations

from importlib import metadata
import os
from pathlib import Path, PurePosixPath
import re
import runpy
import sys

if __name__ == "__main__" and not __package__:
    # The runner starts this exact installed file with python -I; its cwd is a task fixture.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "cap_eval"

from .storage import EvalError, checked_mode, file_digest, path_digest


ENTRIES = {"a2": Path("scripts/a2_adapter.py"), "fsdp-onboarding": Path("benchmarks/fsdp-onboarding/run_trial.py")}
DATA = Path("share/cap-eval/adapters")
CONTROLS = {
    "a2": ("benchmarks/a2/verify.py", "benchmarks/a2/submission_worker.py", "benchmarks/a2/workflow.sh",
           "scripts/a2-host.sh", "scripts/a2_container.py", "scripts/a2_runtime.py", "cap_eval/__init__.py", "cap_eval/sandbox_network.py",
           "cap_eval/metering.py", "cap_eval/relay_protocols.py", "cap_eval/usage.py"),
    "fsdp-onboarding": (
        *(f"benchmarks/fsdp-onboarding/{name}.py" for name in (
            "run_trial", "isolation", "workflow_tools", "inputs", "verify", "observe", "observer_support",
            "template_audit", "preflight", "prepare_cases", "recipe", "native_launch", "freeze", "weights", "reduce_checkpoint")),
        *(f"benchmarks/fsdp-onboarding/recipes/{name}" for name in ("matrix.yaml", "text.yaml", "minicpmv-full.yaml")),
        "cap_eval/sandbox_network.py",
    ),
}
PASS_ENV = {
    "a2": {"CAP_EVAL_A2_TARGET", "CAP_EVAL_A2_ROOT", "CAP_EVAL_A2_DEVICE", "CAP_EVAL_A2_SSH_PORT",
           "CAP_EVAL_A2_RELAY_PORT", "CAP_EVAL_A2_IMAGE", "CAP_EVAL_A2_CODEX_AUTH", "SSH_AUTH_SOCK",
           "ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"},
    "fsdp-onboarding": {"FSDP_EVAL_ROOT", "FSDP_MINDSPEED_SOURCE", "FSDP_CODEX_AUTH",
                        "FSDP_CANDIDATE_DOCKER_IMAGE", "CAP_EVAL_HTTPS_PROXY", "HCCL_CONNECT_TIMEOUT"},
}


def reference_root() -> Path:
    """Use files owned by this module's wheel, or the source tree this module belongs to."""
    module = Path(__file__).resolve()
    source_root = module.parents[1]
    try:
        dist = metadata.distribution("cap-eval")
    except metadata.PackageNotFoundError:
        dist = None
    files = {str(p).replace("\\", "/"): p for p in (dist.files or ())} if dist else {}
    module_file = files.get("cap_eval/adapter_contract.py")
    if module_file and Path(dist.locate_file(module_file)).resolve() == module:
        anchor = DATA / "scripts/a2_adapter.py"
        record = next((p for key, p in files.items() if key.endswith(anchor.as_posix())), None)
        if record is not None:
            # pip --target remaps the wheel data scheme into its target directory.
            for path in (Path(dist.locate_file(record)), source_root / anchor):
                if path.is_file():
                    return path.resolve().parents[1]
        raise EvalError("The installed cap-eval wheel lacks its trusted host adapter resources")
    if (source_root / "pyproject.toml").is_file() and all((source_root / script).is_file() for script in ENTRIES.values()):
        return source_root
    raise EvalError("Cannot locate the trusted host adapter sources for this cap-eval installation")


def check_arguments(name, args, phase, candidate=None):
    if not args or args[0] != phase or phase not in {"candidate", "verify"}:
        raise EvalError(f"Expected the built-in {name} {phase} entry")
    if phase == "verify":
        if len(args) != 1:
            raise EvalError(f"Unexpected arguments to the built-in {name} verifier")
        return
    if name == "fsdp-onboarding":
        if candidate and candidate.get("usage", {}).get("metering"):
            raise EvalError("FSDP meters Codex through its native usage records. Remove usage.metering for this candidate.")
        kinds = {"raw": "native", "skill": "skill", "workflow": "workflow"}
        if len(args) != 2 or args[1] not in kinds:
            raise EvalError("Invalid FSDP candidate entry")
        if candidate and candidate.get("kind", kinds[args[1]]) != kinds[args[1]]:
            raise EvalError("The FSDP candidate kind differs from the selected adapter action")
        if candidate and candidate.get("artifact"):
            if args[1] != "skill" or candidate.get("kind") != "skill" or candidate.get("harness") != "codex":
                raise EvalError("The FSDP adapter installs local artifacts only for a Codex Skill candidate")
        elif candidate and args[1] == "skill" and not re.fullmatch(r"Ascend/FSDPTraining@[0-9a-f]{40}", candidate["artifact_ref"]):
            raise EvalError("The FSDP Skill requires its complete source commit or a frozen local artifact")
        return
    if candidate and candidate.get("artifact"):
        raise EvalError("The A2 adapter stages frozen Git recipes or uses a CLI installed in its runtime image; use sandbox for local artifacts")
    # Only the argv following '--' is a user command. The A2 controller executes it inside Docker.
    end = args.index("--") if "--" in args else len(args)
    allowed = {"--sandbox": {"docker"}, "--gateway": {"native", "anthropic-relay"},
               "--workflow": {"mindspeed", "cannbot"}}
    selected = {}
    options = iter(args[1:end])
    for option in options:
        key, equals, value = option.partition("=")
        if not equals:
            value = next(options, None)
        if key in selected or value not in allowed.get(key, ()):
            raise EvalError("The trusted A2 adapter requires its Docker launch contract")
        selected[key] = value
    if end < len(args):
        if end + 1 >= len(args) or not args[end + 1] or "--workflow" in selected:
            raise EvalError("A2 candidate requires one workflow or container command")
    elif "--workflow" not in selected and candidate and candidate["id"] not in allowed["--workflow"]:
        raise EvalError("A2 candidate requires one workflow or container command")
    elif end == len(args) and candidate and candidate.get("kind", "workflow") != "workflow":
        raise EvalError("A built-in A2 workflow must be declared as kind: workflow")
    if candidate and (meter := candidate.get("usage", {}).get("metering")):
        claude = end == len(args) or PurePosixPath(args[end + 1]).name == "claude"
        gateway = selected.get("--gateway", "anthropic-relay" if claude else "native")
        if meter != "anthropic-relay" or meter != gateway:
            raise EvalError("A2 usage.metering must match its Anthropic relay. For --gateway native, use native CLI usage.")


def regular_file(path: Path) -> Path:
    lexical = Path(os.path.abspath(path))
    try:
        if lexical.resolve(strict=True) != lexical or not lexical.is_file():
            raise EvalError(f"Expected an ordinary host adapter file: {path}")
        checked_mode(lexical)
    except OSError as error:
        raise EvalError(f"Missing host adapter file: {path}") from error
    return lexical


def matching_source(actual: Path, official: Path):
    actual, official = regular_file(actual), regular_file(official)
    if actual == official or file_digest(actual) == file_digest(official):
        return
    # Python applies universal newlines. Official Windows checkouts can have CRLF Python files.
    if actual.suffix == official.suffix == ".py" and (
        actual.read_bytes().replace(b"\r\n", b"\n") == official.read_bytes().replace(b"\r\n", b"\n")
    ):
        return
    raise EvalError(f"Host adapter file differs from the installed CapEval version: {actual}")


def validate_adapter(name, candidates, task, config_dir):
    if name not in ENTRIES:
        raise EvalError(f"Unknown trusted host adapter: {name}")
    reference = reference_root()
    entry = ENTRIES[name]
    checkout = None
    for candidate in [None, *candidates]:
        phase = "candidate" if candidate is not None else "verify"
        argv = candidate["entry"] if candidate is not None else task["verifier"]
        if (not isinstance(argv, list) or len(argv) < 3 or argv[0] not in ("{python}", sys.executable)
                or not all(isinstance(arg, str) for arg in argv)):
            raise EvalError(f"The built-in {name} adapter requires the CapEval Python interpreter and script")
        command = Path(argv[1].replace("{root}", str(config_dir)).replace("{config_dir}", str(config_dir)))
        if not command.is_absolute():
            raise EvalError(f"The {name} entry must refer to its actual adapter script")
        script = regular_file(command)
        base = script.parents[len(entry.parts) - 1] if len(script.parents) >= len(entry.parts) else None
        if base is None or script != base / entry or checkout is not None and checkout != base:
            raise EvalError(f"All {name} entries must use its built-in script in one checkout")
        if checkout is None:
            checkout = base
            matching_source(script, reference / entry)
        check_arguments(name, argv[2:], phase, candidate)

    if set(task.get("pass_env", [])) - PASS_ENV[name]:
        raise EvalError(f"Unrecognized environment passthrough for the trusted {name} adapter")
    pins = {Path(os.path.abspath(config_dir / pin["path"])): pin["sha256"] for pin in task.get("pinned_files", [])}
    for control in CONTROLS[name]:
        official = regular_file(reference / control)
        actual = regular_file(checkout / control)
        if pins.get(actual) != file_digest(actual):
            raise EvalError(f"The {name} adapter requires its pinned control: {control}")
        matching_source(actual, official)
    if name == "a2":
        fixture = Path("benchmarks/a2/fixture")
        for filename in ("bias_relu.py", "bias_relu.json"):
            matching_source(checkout / fixture / filename, reference / fixture / filename)
        if task.get("workspace", {}).get("sha256") != path_digest(checkout / fixture):
            raise EvalError("The A2 adapter's declared workspace must match the staged reference fixture")


def trusted_adapter_argv(name, expanded_argv):
    if name not in ENTRIES or len(expanded_argv) < 3 or expanded_argv[0] != sys.executable:
        raise EvalError("Invalid trusted host adapter invocation")
    args = expanded_argv[2:]
    check_arguments(name, args, args[0])
    return [sys.executable, "-I", str(Path(__file__).resolve()), name, *args]


def main():
    if not sys.flags.isolated or len(sys.argv) < 3 or sys.argv[1] not in ENTRIES:
        raise SystemExit("Use the isolated CapEval host adapter launcher")
    name, *args = sys.argv[1:]
    check_arguments(name, args, args[0])
    script = reference_root() / ENTRIES[name]
    sys.path.insert(0, str(script.parent))
    sys.argv = [str(script), *args]
    runpy.run_path(str(script), run_name="__main__")


if __name__ == "__main__":
    main()
