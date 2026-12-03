"""External host-adapter contract for the remote SSH-Docker A2 benchmark."""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from cap_eval.storage import EvalError, path_digest


ADAPTER_NAME = "a2"
CONTROLS = (
    "a2_adapter_contract.py",
    "a2-host.sh",
    "a2_container.py",
    "a2_runtime.py",
    "../benchmarks/a2/verify.py",
    "../benchmarks/a2/submission_worker.py",
    "../benchmarks/a2/workflow.sh",
    "../cap_eval/__init__.py",
    "../cap_eval/sandbox/__init__.py",
    "../cap_eval/sandbox/sandbox_network.py",
    "../cap_eval/accounting/__init__.py",
    "../cap_eval/accounting/metering.py",
    "../cap_eval/accounting/relay_protocols.py",
    "../cap_eval/accounting/usage.py",
)
PASS_ENV = {
    "CAP_EVAL_A2_TARGET", "CAP_EVAL_A2_ROOT", "CAP_EVAL_A2_DEVICE", "CAP_EVAL_A2_SSH_PORT",
    "CAP_EVAL_A2_RELAY_PORT", "CAP_EVAL_A2_IMAGE", "CAP_EVAL_A2_CODEX_AUTH", "SSH_AUTH_SOCK",
    "ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
}
CANDIDATE_ONLY_ENV = ("CAP_EVAL_A2_CODEX_AUTH",)
CANDIDATE_HOME_DEFAULTS = {}
MANAGED_METERING = ("anthropic-relay",)
HOST_SYSTEM_ENV = {"nt": ("ProgramData",)}


def check_arguments(args: list[str], phase: str, candidate: dict | None = None) -> None:
    if not args or args[0] != phase or phase not in {"candidate", "verify"}:
        raise EvalError(f"Expected the built-in {ADAPTER_NAME} {phase} entry")
    if phase == "verify":
        if len(args) != 1:
            raise EvalError(f"Unexpected arguments to the built-in {ADAPTER_NAME} verifier")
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


def validate_task(task: dict, config_dir: Path, script_dir: Path) -> None:
    fixture = (script_dir / "../benchmarks/a2/fixture").resolve()
    if task.get("workspace", {}).get("sha256") != path_digest(fixture):
        raise EvalError("The A2 adapter's declared workspace must match the staged reference fixture")
