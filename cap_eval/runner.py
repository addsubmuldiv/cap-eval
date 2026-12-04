from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import traceback
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from .config import Plan, expand_root
from .metering import local_metering
from .native_usage import read_native_usage
from .storage import EvalError, copy_pinned, file_digest, now, read_json, write_json, write_text
from .trials import (
    VERDICTS, Slot, attempt_path, candidate_usage, evidence_list, next_attempt, read_attempts, read_usage,
    record_identity, slots, validate_usage,
)
from .usage import route_usage
from .windows_job import WindowsJob


@dataclass(frozen=True)
class ExecutionContext:
    config_dir: Path
    attempt_dir: Path
    workspace: Path
    prompt: Path
    model: str
    slot: Slot
    inputs: Path | None = None
    runtime_env: dict | None = None


def stop_tree(process: subprocess.Popen, job: WindowsJob | None) -> None:
    if job is not None:
        job.close()
    elif os.name != "nt":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif process.poll() is None:
        taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
        try:
            subprocess.run(
                [str(taskkill), "/pid", str(process.pid), "/t", "/f"], timeout=5,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        if process.poll() is None:
            process.kill()


def phase_paths(context: ExecutionContext, phase: str) -> tuple[Path, Path]:
    attempt = context.attempt_dir
    if phase == "verifier":
        return attempt / "verifier-usage.json", attempt / "verdict.json"
    return attempt / "usage.json", attempt / "candidate-verdict.json"


def expand_command(argv: list[str], context: ExecutionContext, usage: Path, verdict: Path) -> list[str]:
    replacements = {
        "{workspace}": context.workspace, "{prompt}": context.prompt,
        "{attempt_dir}": context.attempt_dir, "{usage}": usage, "{verdict}": verdict,
    }
    expanded = []
    for argument in argv:
        argument = sys.executable if argument == "{python}" else expand_root(argument, context.config_dir)
        for marker, value in replacements.items():
            argument = argument.replace(marker, str(value))
        expanded.append(argument)
    return expanded


def child_env(context: ExecutionContext, usage: Path, verdict: Path, timeout: int, phase: str) -> dict:
    return {
        **os.environ,
        **(context.runtime_env or {}),
        "CAP_EVAL_ROOT": str(context.config_dir),
        "CAP_EVAL_WORKSPACE": str(context.workspace),
        "CAP_EVAL_PROMPT_FILE": str(context.prompt),
        "CAP_EVAL_ATTEMPT_DIR": str(context.attempt_dir),
        "CAP_EVAL_USAGE_FILE": str(usage),
        "CAP_EVAL_VERDICT_FILE": str(verdict),
        "CAP_EVAL_MODEL": context.model,
        "CAP_EVAL_TASK_ID": context.slot.task_id,
        "CAP_EVAL_CANDIDATE_ID": context.slot.candidate_id,
        "CAP_EVAL_REPEAT": str(context.slot.repeat),
        "CAP_EVAL_TIMEOUT_SECONDS": str(timeout),
        "CAP_EVAL_PHASE": phase,
    }


def check_command_inputs(files: list[dict], config_dir: Path) -> None:
    for file in files:
        path = config_dir / file["path"]
        if not path.is_file() or file_digest(path) != file["sha256"]:
            raise EvalError(f"Pinned command file changed: {path}")


def run_command(
    argv: list[str], files: list[dict], context: ExecutionContext, phase: str, timeout: int,
    *, meter: dict | None = None,
) -> dict:
    started = time.monotonic()
    usage, verdict = phase_paths(context, phase)
    expanded = expand_command(argv, context, usage, verdict)
    outcome = {"argv": expanded, "status": "exited", "returncode": None}
    directory = context.attempt_dir
    try:
        check_command_inputs(files, context.config_dir)
        with (
            (directory / f"{phase}.stdout.log").open("xb") as stdout,
            (directory / f"{phase}.stderr.log").open("xb") as stderr,
            ExitStack() as resources,
        ):
            options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
            env = child_env(context, usage, verdict, timeout, phase)
            if meter and meter.get("metering") == "anthropic-relay":
                env = resources.enter_context(local_metering(env, directory, usage, provider=meter.get("provider")))
            process = subprocess.Popen(
                expanded, cwd=context.workspace, env=env,
                stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, **options,
            )
            job = None
            try:
                if os.name == "nt":
                    try:
                        job = WindowsJob(int(process._handle))
                    except (AttributeError, OSError) as exc:
                        outcome["process_tree_control_error"] = str(exc)
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                outcome["status"] = "timeout"
            finally:
                stop_tree(process, job)
                process.wait()
            outcome["returncode"] = process.returncode
    except (OSError, EvalError, subprocess.SubprocessError, ValueError) as exc:
        outcome.update(status="start_error", reason=str(exc))
    outcome["duration_seconds"] = round(time.monotonic() - started, 3)
    return outcome


def collect_verdict(execution: dict, verdict_path: Path) -> dict:
    if execution["status"] != "exited":
        return {"verdict": "infra_error", "reason": execution.get("reason", "Verifier timed out")}
    try:
        reported = read_json(verdict_path)
    except EvalError as exc:
        return {"verdict": "infra_error", "reason": str(exc)}
    if not isinstance(reported, dict) or reported.get("verdict") not in ("pass", "fail", "infra_error"):
        return {"verdict": "infra_error", "reason": "Verifier must write pass, fail, or infra_error"}
    if reported["verdict"] != "infra_error":
        expected_codes = (0, 1) if reported["verdict"] == "fail" else (0,)
        if execution["returncode"] not in expected_codes:
            return {"verdict": "infra_error", "reason": f"Verifier exited with code {execution['returncode']}"}
    return reported


def attempt_evidence(path: Path) -> list[str]:
    return sorted(entry.name for entry in path.iterdir() if entry.name != "candidate-verdict.json")


def command_trial(manifest: dict, task: dict, candidate: dict, context: ExecutionContext) -> dict:
    controls = manifest.get("pinned_files", [])
    settings = candidate.get("usage", {})
    for artifact in ("skill", "plugin"):
        if artifact in candidate:
            pinned = candidate[artifact]
            copy_pinned(context.inputs / pinned["path"], context.attempt_dir / artifact, pinned["sha256"])
    execution = run_command(
        candidate["entry"], candidate["entry_files"] + controls, context, "candidate", manifest["timeout_seconds"],
        meter=settings,
    )
    usage = candidate_usage(
        context.attempt_dir, ("unknown-model" if "simple" in manifest and manifest["model"] == "default"
                              else manifest["model"]), settings,
        partial=execution["status"] != "exited",
    )
    result = {"usage": usage, "execution": execution}
    if execution["status"] == "start_error" or (execution["returncode"] == 70 and execution["status"] == "exited"):
        return {**result, "verdict": "infra_error", "reason": execution.get("reason", "Candidate reported an infrastructure error")}
    if task["verifier"] is None:
        return {**result, "verdict": "pending", "reason": "Manual judgment required"}

    if "simple" in manifest and (not context.prompt.is_file() or file_digest(context.prompt) != task["prompt"]["sha256"]):
        return {**result, "verdict": "infra_error", "reason": "Candidate modified the frozen task prompt"}
    verifier_usage, verdict_path = phase_paths(context, "verifier")
    verifier_usage.unlink(missing_ok=True)
    verdict_path.unlink(missing_ok=True)
    (context.attempt_dir / "verifier-script-usage.json").unlink(missing_ok=True)
    if "rubric" in task:
        rubric = task["rubric"]
        copy_pinned(context.inputs / rubric["path"], context.attempt_dir / "rubric.md", rubric["sha256"])
    verifier_execution = run_command(
        task["verifier"], task["verifier_files"] + controls, context, "verifier", manifest["verifier_timeout_seconds"],
    )
    verification = collect_verdict(verifier_execution, verdict_path)
    measured = read_usage(verifier_usage) if verifier_usage.exists() else None
    if measured is None and "judge" in task:
        log = context.attempt_dir / "verifier-agent.jsonl"
        if log.is_file():
            try:
                settings = dict(task["judge_usage"])
                if task["judge_model"] != "default":
                    settings.setdefault("model", task["judge_model"])
                measured = validate_usage(read_native_usage(log, settings, partial=True))
            except (EvalError, OSError, ValueError):
                pass
    script_usage = context.attempt_dir / "verifier-script-usage.json"
    return {
        **result,
        "verdict": verification["verdict"],
        "reason": verification.get("reason"),
        "verification": verification,
        "verifier_execution": verifier_execution,
        "verifier_usage": measured,
        **({"verifier_script_usage": read_usage(script_usage)} if script_usage.exists() else {}),
    }


def prepare_attempt(run_dir: Path, directory: Path, task: dict, plan: Plan, slot: Slot) -> ExecutionContext:
    paths = {}
    for key in ("workspace", "prompt", "benchflow_target"):
        if key in task:
            pinned = task[key]
            destination = directory / key
            if key == "workspace" and pinned is None:
                destination.mkdir()
                paths[key] = destination
                continue
            if key == "prompt":
                destination /= Path(pinned["path"]).name
            copy_pinned(run_dir / "inputs" / pinned["path"], destination, pinned["sha256"])
            paths[key] = destination
    return ExecutionContext(plan.config_dir, directory, paths["workspace"], paths["prompt"], plan.manifest["model"], slot,
                            run_dir / "inputs", plan.manifest.get("simple", {}).get("env"))


def benchflow_trial(manifest: dict, task: dict, candidate: dict, context: ExecutionContext) -> dict:
    from .benchflow_backend import run_benchflow

    native_task = {
        **task,
        "workspace": str(context.workspace),
        "prompt": str(context.prompt),
        "benchflow_target": str(context.attempt_dir / "benchflow_target"),
    }
    result = run_benchflow(
        task=native_task, candidate=candidate, attempt_dir=context.attempt_dir, model=context.model,
        timeout_seconds=manifest["timeout_seconds"], config_dir=context.config_dir,
    )
    if not isinstance(result, dict) or result.get("verdict") not in VERDICTS:
        raise EvalError("BenchFlow returned an invalid result")
    result["usage"] = route_usage(validate_usage(result.get("usage")), candidate.get("usage", {}))
    if result.get("verifier_usage") is not None:
        validate_usage(result["verifier_usage"])
    result["evidence"] = evidence_list(result.get("evidence", []))
    return result


def run_attempt(run_dir: Path, plan: Plan, slot: Slot, number: int, task: dict, candidate: dict) -> dict:
    directory = attempt_path(run_dir, slot, number)
    directory.mkdir(parents=True)
    started_at = now()
    try:
        context = prepare_attempt(run_dir, directory, task, plan, slot)
        trial = benchflow_trial if task["backend"] == "benchflow" else command_trial
        result = trial(plan.manifest, task, candidate, context)
    except Exception as exc:
        write_text(directory / "runner-error.log", traceback.format_exc())
        result = {
            "verdict": "infra_error", "reason": str(exc),
            "usage": candidate_usage(directory, plan.manifest["model"], candidate.get("usage", {}), partial=True),
        }
    record = {
        **result,
        **record_identity(plan.manifest, slot, number),
        "source": "run",
        "started_at": started_at,
        "finished_at": now(),
        "evidence": list(dict.fromkeys([*result.get("evidence", []), *attempt_evidence(directory)])),
    }
    write_json(directory / "record.json", record)
    return record


def run_trials(run_dir: Path, plan: Plan, *, retry_infra: bool = False,
               only_candidates: set[str] | None = None, progress: bool = False) -> None:
    manifest = plan.manifest
    tasks = {task["id"]: task for task in manifest["tasks"]}
    candidates = {candidate["id"]: candidate for candidate in manifest["candidates"]}
    selected = set(candidates) if only_candidates is None else only_candidates
    if unknown := selected - candidates.keys():
        raise EvalError(f"Candidates outside the run plan: {', '.join(sorted(unknown))}")
    for slot in slots(manifest):
        if slot.candidate_id not in selected:
            continue
        attempts = read_attempts(run_dir, manifest, slot, finalize_interrupted=True)
        if attempts and attempts[-1].verdict != "infra_error":
            continue
        number = next_attempt(attempts)
        allowance = max(0, 1 + manifest["infra_retries"] - len(attempts))
        if retry_infra and attempts:
            allowance = max(allowance, 1)
        for offset in range(allowance):
            if progress:
                print(f"[run] {slot.task_id} / {slot.candidate_id} / repeat {slot.repeat} / attempt {number + offset}", flush=True)
            result = run_attempt(run_dir, plan, slot, number + offset, tasks[slot.task_id], candidates[slot.candidate_id])
            if progress:
                print(f"[{result['verdict']}] {slot.task_id} / {slot.candidate_id}", flush=True)
            if result["verdict"] != "infra_error":
                break
