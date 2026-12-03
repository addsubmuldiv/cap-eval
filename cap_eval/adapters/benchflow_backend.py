"""Run one pinned BenchFlow CLI trial and translate its native evidence."""

from __future__ import annotations

import json
from math import isfinite
import os
from pathlib import Path
import shutil
import subprocess
import time

from ..execution.trials import unknown_usage
from ..accounting.usage import cache_ttl, count, mapping, observation, reported_amount, route_usage, usage_result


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
    execution["backend_returncode"] = completed.returncode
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
    _native_timing(result, outcome)
    execution.update(_delivery(result))
    if count(result.get("n_skill_invocations")) is not None:
        outcome["activation"] = {"invocations": result["n_skill_invocations"], "source": "benchflow"}
    if result.get("verifier_isolation") == "separate":
        outcome["isolation"] = {"engine": "benchflow-docker", "verifier": "separate",
                                "benchflow": BENCHFLOW_VERSION, "task_digest": result.get("task_digest")}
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


def _delivery(result: dict) -> dict:
    if result.get("agent_timeout_info") or result.get("idle_timeout_info") or result.get("error_category") == "timeout":
        return {"status": "timeout", "returncode": None}
    if result.get("interrupted") or result.get("error") or result.get("error_category"):
        return {"status": "interrupted" if result.get("interrupted") else "agent_error", "returncode": None}
    if (result.get("agent_result") and "error" in result and result["error"] is None
            and mapping(result.get("timing")).get("agent_execution") is not None):
        return {"status": "completed", "returncode": None}
    return {"status": "unknown", "returncode": None}


def _native_timing(result: dict, record: dict) -> None:
    timing = mapping(result.get("timing"))
    for source, phase in (("agent_execution", "execution"), ("verifier", "verifier_execution")):
        value = timing.get(source)
        if type(value) in (float, int) and isfinite(value) and value >= 0:
            if not isinstance(record.get(phase), dict):
                record[phase] = {}
            record[phase]["duration_seconds"] = value


def restore_native_record(record: dict, directory: Path, settings: dict) -> None:
    execution = record.get("execution") or {}
    if execution.get("backend") != "benchflow" or "backend_returncode" in execution:
        return
    record["execution"] = {**execution, "backend_returncode": execution.get("returncode"), "status": "unknown", "returncode": None}
    results = list((directory / "benchflow" / _JOB_NAME).glob("*/result.json"))
    if len(results) != 1 or not results[0].resolve().is_relative_to(directory.resolve()):
        return
    native = _read_mapping(results[0])
    if not native or native.get("agent") != execution.get("agent"):
        return
    record["execution"] = {**execution, "backend_returncode": execution.get("returncode"), **_delivery(native)}
    _native_timing(native, record)
    if native.get("verifier_isolation") == "separate" and not record.get("isolation"):
        record["isolation"] = {"engine": "benchflow-docker", "verifier": "separate",
                               "benchflow": execution.get("benchflow_version"), "task_digest": native.get("task_digest")}
    if count(native.get("n_skill_invocations")) is not None:
        record["activation"] = {"invocations": native["n_skill_invocations"], "source": "benchflow"}
    usage = _trial_usage(native, _read_mapping(results[0].with_name("config.json")), execution["agent"])
    if usage["coverage"] != "unknown":
        record["usage"] = route_usage(usage, settings)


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

    metrics = mapping(result.get("final_metrics"))
    source = agent_result.get("usage_source")
    cost_source = agent_result.get("cost_source")
    kinds = {"billed": "billed", "provider_reported": "provider_reported", "provider": "provider_reported",
             "client_estimate": "client_estimate", "estimated": "client_estimate", "price_table": "client_estimate"}
    amounts = reported_amount(agent_result.get("cost_usd"), kinds.get(cost_source, "reported_unspecified"),
                              "USD", f"benchflow:{cost_source or 'unspecified'}")
    reported_models = config.get("reported_models")
    model = reported_models[0] if isinstance(reported_models, list) and reported_models else result.get("model")
    if (source in ("none", "unavailable", None) or not isinstance(model, str) or not model.strip()
            or isinstance(reported_models, list) and len(reported_models) > 1):
        usage = unknown_usage("BenchFlow did not attribute the observed tokens to a single model and source")
        return {**usage, **({"reported_amounts": amounts} if amounts else {})}
    total = count(metrics.get("total_prompt_tokens"))
    output = count(metrics.get("total_completion_tokens"))
    uncached = count(agent_result.get("n_input_tokens"))
    read = count(agent_result.get("n_cache_read_tokens"))
    write = count(agent_result.get("n_cache_write_tokens"))
    if write is None:
        write = count(agent_result.get("n_cache_creation_tokens"))
    parts = (uncached, read, write)
    native_output = count(agent_result.get("n_output_tokens"))
    conflict = (total is not None and (sum(n or 0 for n in parts) > total or
                None not in parts and sum(parts) != total)) or (
                None not in (output, native_output) and output != native_output)
    if conflict:
        uncached = read = write = None
    sample = observation(model, input_value=total if total is not None else uncached, inclusive=total is not None,
                         output=output if output is not None else native_output, cache_read=read, cache_write=write,
                         model_source="response" if reported_models else "request",
                         scope="session", cache_write_by_ttl=None if conflict else cache_ttl(
                             agent_result, {"5m": "n_cache_write_5m_tokens", "1h": "n_cache_write_1h_tokens"}))
    if total is not None and sample["uncached_input_tokens"] is None:
        sample["uncached_input_tokens"] = uncached
    return usage_result(f"benchflow:{source}", [sample], amounts=amounts,
                        complete=agent_result.get("usage_incomplete") is False and not conflict,
                        reason=agent_result.get("usage_incomplete_reason") or
                        "BenchFlow did not establish consistent coverage of every invocation")
