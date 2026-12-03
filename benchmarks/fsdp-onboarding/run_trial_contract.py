"""External host-adapter contract for the FSDPTraining onboarding benchmark."""

from __future__ import annotations

import re

from cap_eval.storage import EvalError


ADAPTER_NAME = "fsdp-onboarding"
CONTROLS = (
    *(f"{name}.py" for name in (
        "run_trial", "run_trial_contract", "isolation", "workflow_tools", "inputs", "verify", "observe",
        "observer_support", "template_audit", "preflight", "prepare_cases", "recipe", "native_launch",
        "freeze", "weights", "reduce_checkpoint")),
    *(f"recipes/{name}" for name in ("matrix.yaml", "text.yaml", "minicpmv-full.yaml")),
    "../../cap_eval/sandbox/__init__.py", "../../cap_eval/sandbox/sandbox_network.py",
)
PASS_ENV = {
    "FSDP_EVAL_ROOT", "FSDP_MINDSPEED_SOURCE", "FSDP_CODEX_AUTH",
    "FSDP_CANDIDATE_DOCKER_IMAGE", "CAP_EVAL_HTTPS_PROXY", "HCCL_CONNECT_TIMEOUT",
}
CANDIDATE_ONLY_ENV = ("FSDP_CODEX_AUTH",)
CANDIDATE_HOME_DEFAULTS = {"FSDP_CODEX_AUTH": ".codex/auth.json"}
MANAGED_METERING = ()
HOST_SYSTEM_ENV = {}


def check_arguments(args: list[str], phase: str, candidate: dict | None = None) -> None:
    if not args or args[0] != phase or phase not in {"candidate", "verify"}:
        raise EvalError(f"Expected the built-in {ADAPTER_NAME} {phase} entry")
    if phase == "verify":
        if len(args) != 1:
            raise EvalError(f"Unexpected arguments to the built-in {ADAPTER_NAME} verifier")
        return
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
