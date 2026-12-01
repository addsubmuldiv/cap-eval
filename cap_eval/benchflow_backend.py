"""Run one pinned BenchFlow CLI trial and translate its native evidence."""

from __future__ import annotations

import json
from math import isfinite
import os
from pathlib import Path
import shutil
import subprocess
import time

from .trials import unknown_usage


BENCHFLOW_VERSION = "0.9.3"
_CONTROLS = {"oracle", "nop"}
_JOB_NAME = "cap-eval"
_TRIAL_EVIDENCE = (
    "config.json",
    "result.json",
    "verifier/reward.txt",
    "verifier/reward.json",
    "verifier/test-stdout.txt",
    "verifier/test-stderr.txt",
    "verifier-sandbox/verifier-sandbox.json",
    "trajectory/acp_trajectory.jsonl",
    "trajectory/provider_requests.jsonl",
    "evidence/manifest.json",
    "evidence/workspace",
)


def run_benchflow(
    *,
    task: dict,
    candidate: dict,
    attempt_dir: Path,
    model: str,
    timeout_seconds: int,
    config_dir: Path,
) -> dict:
    """Run an independent verifier in Docker using a single local task package."""
    attempt_dir = attempt_dir.resolve()
    target = (config_dir / task["benchflow_target"]).resolve()
    agent = candidate["benchflow_agent"]
    execution = {"backend": "benchflow", "agent": agent, "agent_timeout_seconds": timeout_seconds}
    outcome = {
        "verdict": "infra_error",
        "execution": execution,
        "usage": unknown_usage("No BenchFlow trial usage was available"),
        "evidence": [],
    }

    if not any((target / name).is_file() for name in ("task.md", "task.toml")):
        return outcome | {"reason": f"BenchFlow needs a single local task package: {target}"}

    configured_bin = os.environ.get("CAP_EVAL_BENCHFLOW_BIN")
    executable = shutil.which(configured_bin) if configured_bin else (
        shutil.which("benchflow") or shutil.which("bench")
    )
    if not executable:
        return outcome | {"reason": f"BenchFlow {BENCHFLOW_VERSION} CLI not found; check CAP_EVAL_BENCHFLOW_BIN or PATH"}
    try:
        version = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return outcome | {"reason": f"BenchFlow version check failed: {exc}"}
    detected_version = version.stdout.strip()
    if version.returncode or detected_version != f"benchflow {BENCHFLOW_VERSION}":
        return outcome | {"reason": f"Expected BenchFlow {BENCHFLOW_VERSION}, got {detected_version or 'no version'}"}
    execution["benchflow_version"] = BENCHFLOW_VERSION

    jobs_dir = attempt_dir / "benchflow"
    stdout_path = attempt_dir / "benchflow.stdout.log"
    stderr_path = attempt_dir / "benchflow.stderr.log"
    argv = [
        executable, "run", str(target),
        "--agent", agent,
        "--sandbox", "docker",
        "--concurrency", "1",
        "--retry-attempts", "0",
        "--verifier-sandbox", "separate",
        "--freeze-workspace",
        "--jobs-dir", str(jobs_dir),
        "--job", _JOB_NAME,
        "--config-override", json.dumps({"agent": {"timeout_sec": timeout_seconds}}),
    ]
    if agent not in _CONTROLS:
        argv.extend(["--model", model])

    try:
        # A fresh jobs directory makes each CapEval attempt its own native job.
        # BenchFlow applies the candidate limit separately from setup and grading.
        jobs_dir.mkdir()
        started = time.monotonic()
        with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
            completed = subprocess.run(
                argv,
                cwd=attempt_dir,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                check=False,
            )
    except OSError as exc:
        outcome["evidence"] = _evidence_paths(attempt_dir, stdout_path, stderr_path)
        return outcome | {"reason": f"BenchFlow launch failed: {exc}"}

    execution["backend_wall_seconds"] = round(time.monotonic() - started, 3)
    execution["returncode"] = completed.returncode
    job_dir = jobs_dir / _JOB_NAME
    outcome["evidence"] = _evidence_paths(
        attempt_dir, stdout_path, stderr_path, job_dir / "evaluation.json", job_dir / "summary.json"
    )
    results = sorted(job_dir.glob("*/result.json"))
    if len(results) != 1:
        return outcome | {"reason": f"Expected one BenchFlow trial result, found {len(results)}"}

    trial_dir = results[0].parent
    outcome["evidence"].extend(_evidence_paths(
        attempt_dir, *(trial_dir / name for name in _TRIAL_EVIDENCE)
    ))
    result = _read_mapping(results[0])
    if not result or result.get("task_name") != target.name:
        return outcome | {"reason": "BenchFlow result is unreadable or identifies another task"}

    outcome["usage"] = _trial_usage(result, _read_mapping(trial_dir / "config.json"), agent)
    execution.update(
        error_category=result.get("error_category"),
        verifier_error_category=result.get("verifier_error_category"),
        verifier_isolation=result.get("verifier_isolation"),
    )
    timing = result.get("timing") or {}
    if isinstance(timing, dict):
        for key, target in (("agent_execution", execution), ("verifier", outcome.setdefault("verifier_execution", {}))):
            value = timing.get(key)
            if type(value) in (float, int) and isfinite(value) and value >= 0:
                target["duration_seconds"] = value
    if result.get("verifier_isolation") == "separate":
        outcome["isolation"] = {"engine": "benchflow-docker", "verifier": "separate"}
    verdict, reason = _trial_verdict(result, trial_dir)
    return outcome | {"verdict": verdict, "reason": reason}


def _evidence_paths(attempt_dir: Path, *paths: Path) -> list[str]:
    return [
        path.relative_to(attempt_dir).as_posix()
        for path in paths
        if path.exists() and path.resolve().is_relative_to(attempt_dir)
    ]


def _read_mapping(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _trial_verdict(result: dict, trial_dir: Path) -> tuple[str, str]:
    if result.get("interrupted") is True:
        return "infra_error", "BenchFlow trial was interrupted"
    if result.get("verifier_isolation") != "separate":
        return "infra_error", "BenchFlow did not confirm separate verifier isolation"
    if result.get("verifier_error") or result.get("verifier_timeout_info"):
        return "infra_error", "BenchFlow verifier did not complete successfully"

    rewards = result.get("rewards")
    reward = rewards.get("reward") if isinstance(rewards, dict) else None
    if type(reward) not in (int, float) or not 0 <= reward <= 1:
        return "infra_error", "BenchFlow did not record a reward in [0, 1]"

    # BenchFlow can synthesize zero when test.sh crashes or never writes a score.
    # Require agreement with a reward actually written by the independent verifier.
    reward_json = _read_mapping(trial_dir / "verifier" / "reward.json")
    written = reward_json.get("reward")
    if written is None:
        try:
            written = float((trial_dir / "verifier" / "reward.txt").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return "infra_error", "BenchFlow did not save a verifier-authored reward"
    if type(written) not in (int, float) or written != reward:
        return "infra_error", "BenchFlow trial and verifier rewards disagree"
    return ("pass" if reward == 1 else "fail"), f"BenchFlow verifier reward {reward:g}"


def _trial_usage(result: dict, config: dict, agent: str) -> dict:
    agent_result = result.get("agent_result")
    agent_result = agent_result if isinstance(agent_result, dict) else {}
    if (
        agent in _CONTROLS
        and agent in (result.get("agent"), result.get("agent_name"))
        and agent_result.get("no_usage_reason") == "no_model_call"
    ):
        return {"coverage": "complete", "source": "benchflow:no_model_call", "by_model": {}}

    metrics = result.get("final_metrics")
    if not isinstance(metrics, dict):
        return unknown_usage("BenchFlow did not report final metrics")
    # The ATIF prompt total already includes cache reads and writes.
    tokens = {
        "input_tokens": metrics.get("total_prompt_tokens"),
        "output_tokens": metrics.get("total_completion_tokens"),
    }
    if any(type(count) is not int or count < 0 for count in tokens.values()):
        return unknown_usage("BenchFlow did not report both token counts")

    source = agent_result.get("usage_source")
    if source in ("none", "unavailable", None):
        return unknown_usage("BenchFlow did not identify a token usage source")

    reported_models = config.get("reported_models")
    if isinstance(reported_models, list) and len(reported_models) > 1:
        return unknown_usage("BenchFlow reported aggregate tokens for multiple models")
    model = reported_models[0] if isinstance(reported_models, list) and reported_models else result.get("model")
    if not isinstance(model, str) or not model.strip():
        return unknown_usage("BenchFlow did not identify the model for the token counts")
    return {
        "coverage": "partial",
        "source": f"benchflow:{source}",
        "by_model": {model: tokens},
        "reason": agent_result.get("usage_incomplete_reason") or (
            "BenchFlow trial totals do not establish coverage of every model invocation"
        ),
    }
