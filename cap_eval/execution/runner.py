from __future__ import annotations

import os
import re
import signal
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from uuid import uuid4

from ..planning.config import Plan, expand_root
from ..native_harness import AUTH_FILES, CODEX_NAMESPACE_ERROR, codex_namespace_denied, skill_installation, subscription_file
from .harness import skill_activation
from ..accounting.metering import local_metering
from ..accounting.native_usage import codex_session_usage, read_events
from ..metrics import checked_verdict_metrics
from ..storage import EvalError, copy_pinned, file_digest, now, read_json, write_json, write_text
from .trials import (
    VERDICTS, Slot, attempt_path, candidate_usage, evidence_list, next_attempt, read_attempts, read_usage,
    execution_order, incomplete_usage, interrupted_usage, record_identity, unstarted_usage, update_resource_waits,
)
from ..accounting.usage import route_usage, validate_usage
from ..sandbox.windows_job import WindowsJob


@dataclass(frozen=True)
class ExecutionContext:
    config_dir: Path
    attempt_dir: Path
    workspace: Path
    prompt: Path
    model: str
    slot: Slot
    artifact: Path | None = None
    candidate: dict | None = None
    cache_key: str | None = None
    progress: Callable | None = None
    inputs: Path | None = None


def stop_tree(process: subprocess.Popen, job: WindowsJob | None) -> None:
    if job is not None:
        job.close()
    elif os.name != "nt":
        try:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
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
    if context.artifact:
        replacements["{artifact}"] = context.artifact
    expanded = []
    for argument in argv:
        if argument == "{prompt_text}" and "workflow_input" in (context.candidate or {}):
            expanded.append(context.prompt.read_text(encoding="utf-8-sig"))
            continue
        argument = sys.executable if argument == "{python}" else expand_root(argument, context.config_dir)
        for marker, value in replacements.items():
            argument = argument.replace(marker, str(value))
        expanded.append(argument)
    return expanded


def child_env(
    context: ExecutionContext, usage: Path, verdict: Path, timeout: int, phase: str, pass_env=(),
    *, candidate_only_env=(), candidate_home_defaults=None, host_system_env=None, home=None,
) -> dict:
    system = ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE", "LANG", "LC_ALL",
              "PYTHONUNBUFFERED", "PYTHONIOENCODING",
              "LD_LIBRARY_PATH", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")
    allowed = {key.upper() for key in (*system, *pass_env)} - {"CAP_EVAL_DIAGNOSTICS_FILE"}
    inherited = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    for key in (host_system_env or {}).get(os.name, ()):
        if key in os.environ:
            inherited[key] = os.environ[key]
    if phase in ("verifier", "reviewer"):
        blocked = {key.upper() for key in candidate_only_env}
        inherited = {k: v for k, v in inherited.items()
                     if not k.upper().startswith(("ANTHROPIC_", "OPENAI_", "GOOGLE_", "GEMINI_"))
                     and k.upper() not in blocked}
    if phase == "candidate":
        for key, relative in (candidate_home_defaults or {}).items():
            if key in pass_env and key not in inherited:
                inherited[key] = str(Path.home() / relative)
    home = home or context.attempt_dir / f"{phase}-home"
    dirs = {"HOME": home, "USERPROFILE": home, "CODEX_HOME": home / ".codex",
            "CLAUDE_CONFIG_DIR": home / ".claude", "XDG_CONFIG_HOME": home / ".config",
            "XDG_CACHE_HOME": home / ".cache", "XDG_STATE_HOME": home / ".local/state",
            "XDG_DATA_HOME": home / ".local/share", "APPDATA": home / "AppData/Roaming",
            "LOCALAPPDATA": home / "AppData/Local", "TMPDIR": home / "tmp", "TEMP": home / "tmp", "TMP": home / "tmp"}
    for path in set(dirs.values()):
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return {
        **inherited, **{key: str(path) for key, path in dirs.items()},
        "CAP_EVAL_ROOT": str(context.config_dir),
        "CAP_EVAL_WORKSPACE": str(context.workspace),
        "CAP_EVAL_PROMPT_FILE": str(context.prompt),
        "CAP_EVAL_ATTEMPT_DIR": str(context.attempt_dir),
        "CAP_EVAL_USAGE_FILE": str(usage),
        **({"CAP_EVAL_DIAGNOSTICS_FILE": str(context.attempt_dir / "candidate-diagnostics.json")}
           if phase == "candidate" else {}),
        "CAP_EVAL_VERDICT_FILE": str(verdict),
        "CAP_EVAL_MODEL": context.model,
        "CAP_EVAL_TASK_ID": context.slot.task_id,
        "CAP_EVAL_CANDIDATE_ID": context.slot.candidate_id,
        "CAP_EVAL_REPEAT": str(context.slot.repeat),
        "CAP_EVAL_TIMEOUT_SECONDS": str(timeout),
        "CAP_EVAL_PHASE": phase,
        **({"CAP_EVAL_ARTIFACT": str(context.artifact)} if context.artifact and phase == "candidate" else {}),
    }


def check_command_inputs(files: list[dict], config_dir: Path) -> None:
    for file in files:
        path = config_dir / file["path"]
        if not path.is_file() or file_digest(path) != file["sha256"]:
            raise EvalError(f"Pinned command file changed: {path}")


def run_command(
    argv: list[str], files: list[dict], context: ExecutionContext, phase: str, timeout: int,
    *, meter: dict | None = None, pass_env=(), capture=None, overhead=0, adapter=None, review_skills=(), temporary_home=False,
    training_group=None,
) -> dict:
    started = time.monotonic()
    usage, verdict = phase_paths(context, phase)
    expanded = expand_command(argv, context, usage, verdict)
    if training_group and expanded[0] in ("python3", "python"):
        expanded[0] = sys.executable
    if phase in ("candidate", "reviewer") and (context.candidate or {}).get("prompt_stdin"):
        if executable := shutil.which(expanded[0]):
            expanded[0] = str(Path(executable).resolve())
    adapter_options = {"managed_metering": (), "candidate_only_env": (), "candidate_home_defaults": {}, "host_system_env": {}}
    if adapter:
        from ..adapters.adapter_contract import adapter_runtime_options, contract_path, trusted_adapter_argv
        script = Path(expanded[1]) if len(expanded) > 1 else None
        expanded = trusted_adapter_argv(adapter, expanded)
        if script is not None and contract_path(script).is_file():
            adapter_options = adapter_runtime_options(script)
    outcome = {"argv": expanded, "status": "exited", "returncode": None}
    if phase == "candidate":
        outcome["candidate_started"] = False
    directory = context.attempt_dir
    try:
        check_command_inputs(files, context.config_dir)
        with (
            (directory / f"{phase}.stdout.log").open("xb") as stdout,
            (directory / f"{phase}.stderr.log").open("xb") as stderr,
            ExitStack() as resources,
        ):
            options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
            candidate = getattr(context, "candidate", None) or {}
            subscription = training_group is not None or (
                phase in ("candidate", "reviewer") and candidate.get("credential_mode") == "subscription")
            home = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix="capeval-auth-"))) if subscription or temporary_home else None
            env = child_env(
                context, usage, verdict, timeout, phase, pass_env,
                candidate_only_env=adapter_options["candidate_only_env"],
                candidate_home_defaults=adapter_options["candidate_home_defaults"],
                host_system_env=adapter_options["host_system_env"],
                home=home,
            )
            if phase == "candidate":
                env.update({name: expand_command([value], context, usage, verdict)[0]
                            for name, value in candidate.get("workflow_input", {}).get("env", {}).items()})
            if subscription:
                harness = "codex" if training_group else candidate["harness"]
                auth = subscription_file(harness)
                if auth is None:
                    raise EvalError(f"{harness} subscription credentials are unavailable.")
                _, home_env, _, filename = AUTH_FILES[harness]
                shutil.copyfile(auth, Path(env[home_env]) / filename)
            if training_group:
                from ..sandbox.local_runner import local_tools
                env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
                tools = resources.enter_context(local_tools(context, training_group, timeout, env))
                outcome["isolation"] = {"engine": "local-process", "training": "ssh-docker", "home": "per-phase"}
                if candidate.get("prompt_stdin"):
                    env.pop("MINDSPEED_EXECUTOR_TOKEN", None)
                    env.pop("MINDSPEED_GATE_EXECUTOR", None)
                    with context.prompt.open("a", encoding="utf-8") as stream:
                        stream.write("\n" + env["MINDSPEED_AGENT_CONTEXT"] + "\n")
            if phase == "candidate" and context.artifact and not adapter:
                target = skill_installation(context.candidate or {}, context.artifact, Path(env["HOME"]), local=True)
                if target is not None:
                    shutil.copytree(context.artifact, target)
                    outcome["skill_installation"] = {"harness": context.candidate["harness"], "name": target.name,
                                                     "path": str(target), "method": "copy", "trigger_status": "unknown"}
            if phase == "reviewer":
                for artifact, skill in review_skills:
                    target = skill_installation(skill, artifact, Path(env["HOME"]), local=True)
                    if target is not None:
                        shutil.copytree(artifact, target)
            protocol = (meter or {}).get("metering")
            if protocol and (not adapter or protocol in adapter_options["managed_metering"]):
                keys = {"anthropic-relay": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"),
                        "openai-relay": ("OPENAI_API_KEY", "OPENAI_BASE_URL"),
                        "gemini-relay": ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GEMINI_BASE_URL", "GOOGLE_GEMINI_BASE_URL")}
                env.update({key: os.environ[key] for key in keys[protocol] if key in os.environ})
                # Host adapters that declare managed_metering operate their own relay and ledger.
                if not adapter:
                    env = resources.enter_context(local_metering(env, directory, usage, protocol=protocol,
                                                  provider=meter.get("provider"), model_aliases=meter.get("model_aliases"),
                                                  capture=capture, cache_key=context.cache_key))
                    if candidate.get("prompt_stdin") and candidate.get("harness") == "codex" and protocol == "openai-relay":
                        from ..sandbox.sandbox_network import fixed_codex_relay
                        expanded = fixed_codex_relay(expanded, env["OPENAI_BASE_URL"])
                        outcome["argv"] = expanded
            stdin = subprocess.DEVNULL
            if ((phase in ("candidate", "reviewer") and candidate.get("prompt_stdin"))
                    or (phase == "candidate" and candidate.get("workflow_input", {}).get("stdin") == "prompt")):
                stdin = resources.enter_context(context.prompt.open("rb"))
            process = subprocess.Popen(
                expanded, cwd=context.workspace, env=env,
                stdin=stdin, stdout=stdout, stderr=stderr, **options,
            )
            if phase == "candidate":
                outcome["candidate_started"] = True
            job = None
            try:
                if os.name == "nt":
                    try:
                        job = WindowsJob(int(process._handle))
                    except (AttributeError, OSError) as exc:
                        outcome["process_tree_control_error"] = str(exc)
                process.wait(timeout=timeout + overhead)
            except subprocess.TimeoutExpired:
                outcome["status"] = "timeout"
            finally:
                stop_tree(process, job)
                process.wait()
            outcome["returncode"] = process.returncode
            if training_group and tools.error:
                outcome["phase_infra_error"] = tools.error
            if (phase == "candidate" and candidate.get("prompt_stdin") and candidate.get("harness") == "codex"
                    and not protocol):
                try:
                    measured = codex_session_usage(
                        Path(stdout.name), Path(env["CODEX_HOME"]), meter or {},
                        partial=outcome["status"] != "exited" or process.returncode != 0,
                    )
                    if measured is not None:
                        outcome["codex_session_usage"] = validate_usage(measured)
                except (EvalError, OSError, ValueError, TypeError, RecursionError):
                    # A missing or unusable session log leaves stdout as the source of usage.
                    pass
    except (OSError, EvalError, subprocess.SubprocessError, ValueError) as exc:
        if outcome["returncode"] is not None or outcome["status"] == "timeout":
            if training_group:
                outcome["delivery_error"] = f"Remote workspace recovery or cleanup failed: {exc}"
            outcome.setdefault("cleanup_error", str(exc))
        else:
            outcome.update(status="start_error", reason=str(exc))
    outcome["duration_seconds"] = round(time.monotonic() - started, 3)
    return outcome


def collect_verdict(execution: dict, verdict_path: Path) -> dict:
    if execution["status"] != "exited":
        return {"verdict": "verification_error", "reason": execution.get("reason") or f"Verifier {execution['status']}; no verdict"}
    code = execution.get("returncode")
    if not verdict_path.is_file():
        reason = execution.get("receipt_error") or execution.get("post_execution_error")
        return {"verdict": "verification_error",
                "reason": reason or f"Verifier exited with code {code}; expected verdict.json was not written"}
    try:
        reported = read_json(verdict_path)
    except EvalError as exc:
        return {"verdict": "verification_error", "reason": f"Verifier exited with code {code}; no valid verdict.json: {exc}"}
    if not isinstance(reported, dict) or reported.get("verdict") not in ("pass", "fail", "infra_error"):
        return {"verdict": "verification_error", "reason": f"Verifier exited with code {code}; verdict.json must contain pass, fail, or infra_error"}
    if reported["verdict"] != "infra_error":
        expected_codes = (0, 1) if reported["verdict"] == "fail" else (0,)
        if code not in expected_codes:
            return {"verdict": "verification_error", "reason": f"Verifier exited with code {code}; inconsistent verdict.json"}
    return checked_verdict_metrics(reported)


def incomplete_native_candidate(execution, log):
    if execution["status"] != "exited" or execution["returncode"] != 0:
        return True
    events, _ = read_events(log)
    return any(event.get("type") == "turn.failed"
               or (event.get("type") == "result" and event.get("is_error") is True) for event in events)


def attempt_evidence(path: Path) -> list[str]:
    return sorted(entry.name for entry in path.iterdir() if entry.name != "candidate-verdict.json")


def codex_startup_failure(path: Path) -> str | None:
    """Recognize startup failures from Codex events, preserving partial deliveries for grading."""
    try:
        events, truncated = read_events(path)
    except OSError:
        return None
    if truncated:
        return None
    blocked = False
    work_started = False
    startup_error = None
    for event in events:
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "turn.failed":
            error = event.get("error")
            startup_error = "Codex 启动后未开始执行任务。请检查模型、服务可用性和候选日志。"
            if isinstance(error, dict):
                message = str(error.get("message", ""))
                auth_failed = (error.get("code") in ("invalid_api_key", "authentication_error")
                               or str(error.get("status", "")) == "401"
                               or bool(re.search(r"\b(?:HTTP(?:/\d\.\d)?|status(?: code)?)\s*[:=]?\s*401\b|\b401\s+Unauthorized\b",
                                                 message, re.IGNORECASE)))
                if auth_failed:
                    startup_error = "Codex 认证失败，未开始执行任务。请检查评测 Profile 使用的凭证。"
        if kind in ("item.started", "item.updated", "item.completed", "turn.completed"):
            work_started = True
        if kind != "item.completed":
            continue
        item = event.get("item")
        if not isinstance(item, dict):
            continue
        if item.get("type") == "file_change" and item.get("status") == "completed" and item.get("changes"):
            return None
        if item.get("type") != "command_execution":
            continue
        output = item.get("aggregated_output")
        if not (item.get("exit_code") not in (0, None) and isinstance(output, str)
                and codex_namespace_denied(output)):
            return None
        blocked = True
    if startup_error and not work_started:
        return startup_error
    return CODEX_NAMESPACE_ERROR if blocked else None


def command_trial(manifest: dict, task: dict, candidate: dict, context: ExecutionContext) -> dict:
    controls = [*manifest.get("pinned_files", []), *task.get("pinned_files", [])]
    settings = candidate.get("usage", {})
    sandbox = task.get("sandbox")
    capture = {}
    def execute(argv, files, phase, timeout):
        meter = settings if phase == "candidate" else None
        if progress := getattr(context, "progress", None):
            progress("phase", slot=context.slot, phase=phase,
                     host=(sandbox or {}).get("host", "local"),
                     devices=(sandbox or {}).get("_card_keys", (sandbox or {}).get("devices", [])))
        if sandbox:
            from ..sandbox.command_sandbox import run_docker_phase
            check_command_inputs(controls, context.config_dir)
            if phase == "candidate" and manifest.get("quickstart", {}).get("runner_location") == "local":
                group = sandbox.get("_distributed")
                if not group or group.spec["backend"] != "ssh-docker":
                    raise EvalError("Local Runner requires an active SSH training lease")
                return run_command(argv, files, context, phase, timeout, training_group=group)
            extra = {"cache_key": context.cache_key} if context.cache_key and meter is not None else {}
            phase_sandbox = sandbox
            if manifest.get("quickstart"):
                phase_sandbox = {**sandbox, "network": "relay" if settings.get("metering") else "none"}
            return run_docker_phase(argv, files, context, phase, timeout, sandbox=phase_sandbox, artifact=context.artifact,
                                    meter=meter, pass_env=manifest.get("pass_env", ()),
                                    capture=capture if meter is not None else None, **extra)
        return run_command(argv, files + controls, context, phase, timeout, meter=meter,
                           pass_env=manifest.get("pass_env", ()), capture=capture if meter is not None else None, adapter=task.get("adapter"),
                           overhead=manifest.get("adapter_overhead_seconds", 0) if phase == "candidate" and task.get("adapter") else 0)

    execution = execute(candidate["entry"], candidate["entry_files"], "candidate",
                        task.get("timeout_seconds", manifest["timeout_seconds"]))
    session_usage = execution.pop("codex_session_usage", None)
    from ..diagnostics import candidate_diagnostics
    candidate_diagnostics(context.attempt_dir / "candidate-diagnostics.json", execution)
    if task.get("adapter"):
        execution["duration_scope"] = "adapter_wall"
    timing_file = context.attempt_dir / "candidate-timing.json"
    phases = read_json(timing_file) if task.get("adapter") and timing_file.is_file() else {}
    for key in ("setup_seconds", "agent_wall_seconds", "teardown_seconds"):
        value = phases.get(key)
        if type(value) in (int, float) and 0 <= value < float("inf"):
            execution[key] = value
    partial = execution["status"] != "exited"
    if execution.get("candidate_started") is False and not capture.get("requests"):
        usage = unstarted_usage()
    elif capture:
        usage = {**route_usage(validate_usage(capture), settings),
                 "provenance": "native_cli" if capture.get("source") == "native_cli" else "host_relay"}
        if partial:
            usage = incomplete_usage(usage)
        try:
            write_json(context.attempt_dir / "usage.json", usage)
        except OSError as error:
            execution["usage_error"] = str(error)
    elif session_usage is not None:
        usage = session_usage
    else:
        codex_error = candidate.get("harness") == "codex" and execution.get("returncode") != 0
        usage = candidate_usage(context.attempt_dir, context.model, settings, partial=partial or codex_error,
                                trusted_file=bool(task.get("adapter")), docker=bool(sandbox))
    if sandbox:
        isolation = {"engine": "docker", **execution.get("isolation", {})}
    else:
        isolation = {"engine": "local-process", "home": "per-phase", "filesystem": "host", "network": "host"}
    result = {"usage": usage, "execution": execution, "isolation": isolation}
    installation = execution.get("skill_installation")
    if task.get("adapter") and (context.attempt_dir / "skill-installation.json").is_file():
        installation = read_json(context.attempt_dir / "skill-installation.json")
    if installation:
        result["activation"] = skill_activation(installation, execution["argv"], context.attempt_dir / "candidate.stdout.log")
    reported_infra_error = (task.get("adapter") and not candidate.get("prompt_stdin")
                            and execution["status"] == "exited" and execution["returncode"] == 70)
    startup_failure = None
    if candidate.get("harness") == "codex" and execution["status"] == "exited":
        startup_failure = codex_startup_failure(context.attempt_dir / "candidate.stdout.log")
    delivery_error = execution.get("delivery_error")
    phase_error = execution.get("phase_infra_error")
    if execution.get("cleanup_error") and execution.get("returncode") is None and execution.get("candidate_started") is not False:
        delivery_error = delivery_error or "Candidate container shutdown could not be confirmed"
    if execution["status"] == "start_error" or reported_infra_error or startup_failure or delivery_error or phase_error:
        execution.setdefault("failure_phase", "delivery")
        if startup_failure or delivery_error or phase_error:
            execution.setdefault("reason", phase_error or startup_failure or delivery_error)
        receipt = context.attempt_dir / "candidate-verdict.json"
        detail = read_json(receipt) if task.get("adapter") and receipt.is_file() else {}
        return {**result, "verdict": "infra_error", "reason": execution.get("reason") or detail.get("reason") or
                "Candidate reported an infrastructure error"}
    if task["verifier"] is None and not task.get("reviewer"):
        return {**result, "verdict": "verification_error", "reason": "No automatic verifier is configured"}

    verifier_usage, verdict_path = phase_paths(context, "verifier")
    verifier_usage.unlink(missing_ok=True)
    verdict_path.unlink(missing_ok=True)
    timeout = task.get("verifier_timeout_seconds", manifest["verifier_timeout_seconds"])
    if task.get("reviewer"):
        from .reviewer import run_reviewer
        if progress := getattr(context, "progress", None):
            progress("phase", slot=context.slot, phase="verifier", host=(sandbox or {}).get("host", "local"),
                     devices=(sandbox or {}).get("_card_keys", (sandbox or {}).get("devices", [])))
        verification, verifier_execution, review_usage = run_reviewer(task, context, timeout, execution.get("isolation", {}))
        if task["reviewer"].get("runtime") == "local":
            isolation["verifier"] = "trusted-local-process"
        write_json(verdict_path, verification)
        if review_usage is not None:
            write_json(verifier_usage, review_usage)
    else:
        verifier_execution = execute(task["verifier"], task["verifier_files"], "verifier", timeout)
        verification = collect_verdict(verifier_execution, verdict_path)
    phase_error = verifier_execution.get("phase_infra_error")
    if phase_error or ((sandbox or {}).get("_distributed") and verifier_execution["status"] == "start_error"):
        return {**result, "verdict": "infra_error", "reason": phase_error or verifier_execution.get("reason"),
                "verifier_execution": verifier_execution}
    if execution.get("isolation", {}).get("training") == "ssh-docker":
        isolation = {**execution["isolation"], "verifier": "separate-container",
                     "verifier_image": sandbox["image"]}
    elif sandbox and execution.get("isolation") and verifier_execution.get("isolation"):
        isolation = {"engine": "docker", "image": sandbox["image"], "network": execution["isolation"]["network"],
                     "verifier": "separate-container", "home": "per-phase"}
        for key in ("internet", "web_search", "host_mode", "remote_host_sha256", "devices", "mounts", "init_shell"):
            if (value := execution["isolation"].get(key)) is not None:
                isolation[key] = value
        isolation["forwarded_env"] = execution["isolation"].get("forwarded_env", [])
        candidate_host = execution["isolation"].get("docker_host")
        verifier_host = verifier_execution["isolation"].get("docker_host")
        if candidate_host and verifier_host:
            if candidate_host != verifier_host:
                return {**result, "verdict": "infra_error", "reason": "Docker host changed between candidate and verifier",
                        "verifier_execution": verifier_execution}
            isolation["docker_host"] = candidate_host
    elif task.get("adapter"):
        isolation = verification.get("isolation") or isolation
    return {
        **result,
        "verdict": verification["verdict"],
        "reason": verification.get("reason"),
        "verification": verification,
        "isolation": isolation,
        "verifier_execution": verifier_execution,
        "verifier_usage": read_usage(verifier_usage) if verifier_usage.exists() else None,
    }


def prepare_attempt(run_dir: Path, directory: Path, task: dict, plan: Plan, slot: Slot, candidate: dict,
                    progress=None) -> ExecutionContext:
    paths = {}
    for key in ("workspace", "prompt", "benchflow_target"):
        if key in task:
            pinned = task[key]
            destination = directory / key
            if key == "prompt":
                destination /= Path(pinned["path"]).name
            copy_pinned(run_dir / "inputs" / pinned["path"], destination, pinned["sha256"])
            paths[key] = destination
    prompt = paths["prompt"]
    cache_key = None
    if plan.manifest.get("cache_policy") == "trial_prefix":
        cache_key = f"capeval-{uuid4().hex}"
        original = prompt.read_text(encoding="utf-8-sig")
        prompt.write_text(f"[CapEval trial {cache_key.removeprefix('capeval-')}]\n" + original, encoding="utf-8")
    if suffix := candidate.get("prompt_suffix"):
        with prompt.open("a", encoding="utf-8") as stream:
            stream.write("\n" + suffix + "\n")
    if task.get("distributed"):
        with prompt.open("a", encoding="utf-8") as stream:
            stream.write("\nFor this trial, use `capeval-job env` to inspect your training nodes. "
                         "Submit a distributed command from the workspace with `capeval-job run -- COMMAND [ARGS...]`.\n")
    if name := candidate.get("workflow_input", {}).get("prompt_file"):
        target = paths["workspace"] / name
        target.parent.mkdir(parents=True, exist_ok=True)
        # Never overwrite a task fixture. The task workspace was copied from checked inputs.
        with prompt.open("rb") as source, target.open("xb") as destination:
            shutil.copyfileobj(source, destination)
    artifact = None
    if pin := candidate.get("artifact"):
        artifact = directory / "artifact"
        copy_pinned(run_dir / "inputs" / pin["path"], artifact, pin["sha256"])
    return ExecutionContext(plan.config_dir, directory, paths["workspace"], prompt,
                            candidate.get("model", plan.manifest["model"]), slot, artifact, candidate, cache_key, progress,
                            run_dir / "inputs")


def benchflow_trial(manifest: dict, task: dict, candidate: dict, context: ExecutionContext) -> dict:
    from ..adapters.benchflow_backend import run_benchflow

    native_task = {
        **task,
        "workspace": str(context.workspace),
        "prompt": str(context.prompt),
        "benchflow_target": str(context.attempt_dir / "benchflow_target"),
    }
    result = run_benchflow(
        task=native_task, candidate=candidate, attempt_dir=context.attempt_dir, model=context.model,
        timeout_seconds=task.get("timeout_seconds", manifest["timeout_seconds"]), config_dir=context.config_dir,
    )
    if not isinstance(result, dict) or result.get("verdict") not in VERDICTS:
        raise EvalError("BenchFlow returned an invalid result")
    result["usage"] = route_usage(validate_usage(result.get("usage")), candidate.get("usage", {}))
    if result.get("verifier_usage") is not None:
        validate_usage(result["verifier_usage"])
    result["evidence"] = evidence_list(result.get("evidence", []))
    return result


def run_attempt(run_dir: Path, plan: Plan, slot: Slot, number: int, task: dict, candidate: dict, jobs=1, progress=None,
                *, lease=None, distributed=None, allocation_error=None) -> dict:
    directory = attempt_path(run_dir, slot, number)
    directory.mkdir(parents=True)
    started_at = now()
    dispatching = False
    preflighting = False
    try:
        if allocation_error is not None:
            raise allocation_error
        preflighting = True
        if lease is not None:
            from ..sandbox.resource_pool import selected_sandbox, verify_visible
            sandbox = selected_sandbox(task["sandbox"], lease)
            verify_visible(lease, sandbox)
            task = {**task, "sandbox": sandbox}
        if task.get("sandbox"):
            from ..sandbox import runtime_defaults as policy
            sandbox = task["sandbox"]
            if policy.enabled(sandbox):
                sandbox, receipt = policy.inspect_runtime(sandbox, scratch=directory)
                write_json(directory / "runtime-preflight.json", receipt)
                task = {**task, "sandbox": sandbox}
            if distributed is not None:
                distributed.runtime_policy = policy.options(sandbox)
        preflighting = False
        if distributed is not None:
            node_type = "simulated" if task["distributed"]["backend"] == "local-docker" else "SSH training"
            task = {**task, "sandbox": {**task["sandbox"], "_distributed": distributed}}
            write_text(directory / "distributed.log", f"[lease] Reserved {node_type} nodes: {', '.join(distributed.nodes)}\n")
        context = prepare_attempt(run_dir, directory, task, plan, slot, candidate, progress)
        if distributed is not None and (prepare := getattr(distributed, "prepare", None)):
            prepare(context)
        prompt_digest = file_digest(context.prompt)
        trial = benchflow_trial if task["backend"] == "benchflow" else command_trial
        dispatching = True
        result = trial(plan.manifest, task, candidate, context)
        if task["backend"] == "benchflow":
            result["benchflow_target_sha256"] = task["benchflow_target"]["sha256"]
        else:
            result["prompt_sha256"] = prompt_digest
            effective = directory / "effective-prompt.txt"
            if task.get("adapter") and effective.is_file():
                result["effective_prompt_sha256"] = file_digest(effective)
    except Exception as exc:
        write_text(directory / "runner-error.log", traceback.format_exc())
        result = {
            "verdict": "infra_error", "reason": str(exc),
            "usage": (interrupted_usage(directory, plan.manifest, task, candidate)
                      if dispatching else unstarted_usage()),
        }
        if not dispatching:
            result["execution"] = {"status": "start_error", "candidate_started": False}
            if preflighting:
                result["execution"]["failure_phase"] = "preflight"
                write_json(directory / "runtime-preflight.json", {"ok": False, "error": str(exc)})
    record = {
        **result,
        **record_identity(plan.manifest, slot, number),
        "source": "run",
        "execution_id": uuid4().hex,
        "jobs": jobs,
        "started_at": started_at,
        "finished_at": now(),
        "evidence": list(dict.fromkeys([*result.get("evidence", []), *attempt_evidence(directory)])),
    }
    if lease is not None:
        record["resource_allocation"] = lease.receipt()
    if distributed is not None:
        record["distributed_allocation"] = distributed.receipt()
        try:
            distributed.release()
            status = f"Released all {node_type} nodes"
        except (EvalError, OSError, subprocess.SubprocessError) as exc:
            status = f"Distributed cleanup is pending: {exc}"
            record["cleanup_error"] = status
        with (directory / "distributed.log").open("a", encoding="utf-8") as stream:
            stream.write(f"[lease] {status}\n")
        if "distributed.log" not in record["evidence"]:
            record["evidence"].append("distributed.log")
    write_json(directory / "record.json", record)
    return record


def run_trials(run_dir: Path, plan: Plan, *, retry_infra: bool = False, only=(), jobs=1, progress=None,
               resource_pool=None, worker_connections=None) -> list[dict]:
    manifest = plan.manifest
    tasks = {task["id"]: task for task in manifest["tasks"]}
    candidates = {candidate["id"]: candidate for candidate in manifest["candidates"]}
    blocked = []
    rescheduled = set()
    distributed_tasks = any(task.get("distributed") for task in tasks.values())
    if distributed_tasks:
        from ..sandbox.distributed import recover, wait_for_group
        recover(run_dir, worker_connections)

    def run_slot(slot):
        attempts = read_attempts(run_dir, manifest, slot, finalize_interrupted=True)
        if attempts and attempts[-1].verdict != "infra_error":
            if progress:
                progress("slot_finished", verdict=attempts[-1].verdict, reused=True)
            return
        number = next_attempt(attempts)
        allowance = max(0, 1 + manifest["infra_retries"] - len(attempts))
        if retry_infra and attempts:
            allowance = max(allowance, 1)
        verdict = attempts[-1].verdict if attempts else "missing"
        task = tasks[slot.task_id]
        if task.get("distributed") and (address := task.get("sandbox", {}).get("host")):
            controller = (worker_connections or {}).get(address)
            if controller is not None and not isinstance(controller, Exception):
                task = {**task, "sandbox": {**task["sandbox"], "_host": controller}}
        for offset in range(allowance):
            if progress and number + offset > 1:
                progress("retry", slot=slot)
            group = None
            allocation_error = None
            if spec := task.get("distributed"):
                rescheduled.add(slot)
                logical_nodes = spec["backend"] == "local-docker"
                unit = "simulated node(s)" if logical_nodes else "SSH training node(s)"
                try:
                    group = wait_for_group(spec, run_dir, lambda: progress("waiting", slot=slot, cards=spec["nodes"],
                                                                        resource_unit=unit) if progress else None,
                                           connections=worker_connections)
                except (EvalError, OSError, subprocess.SubprocessError) as exc:
                    allocation_error = exc
                if group is None and allocation_error is None:
                    blocked.append({"task": slot.task_id, "candidate": slot.candidate_id, "repeat": slot.repeat,
                                    "cards": spec["nodes"], "resource_unit": unit,
                                    "reason": f"Could not reserve the complete training group before the deadline."})
                    break
            try:
                result = run_attempt(run_dir, plan, slot, number + offset, task, candidates[slot.candidate_id],
                                     jobs, progress, distributed=group, allocation_error=allocation_error)
            except BaseException as error:
                if group is not None and group.path.exists():
                    try:
                        group.release()
                    except (EvalError, OSError, subprocess.SubprocessError) as cleanup_error:
                        error.add_note(f"Distributed cleanup is pending: {cleanup_error}")
                raise
            verdict = result["verdict"]
            if verdict != "infra_error" or (group is not None and group.path.exists()):
                break
        if progress:
            progress("slot_finished", verdict=verdict, reused=not allowance and bool(attempts))

    pending = [slot for slot in execution_order(manifest) if not only or slot.candidate_id in only]
    if progress:
        progress("start", total=len(pending))
    if resource_pool is not None:
        from .dynamic import run_dynamic_trials
        return run_dynamic_trials(run_dir, plan, pending, tasks, candidates, run_attempt, resource_pool,
                                  retry_infra=retry_infra, jobs=jobs, progress=progress)
    if jobs == 1:
        for slot in pending:
            run_slot(slot)
    else:
        run_parallel_slots(pending, tasks, jobs, run_slot)
    if distributed_tasks:
        update_resource_waits(run_dir, rescheduled, blocked)
    return blocked


def run_parallel_slots(pending, tasks, jobs, run_slot):
    active = {}
    resource_groups = {key: frozenset(task.get("resources", ())) for key, task in tasks.items()}
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        while pending or active:
            for slot in list(pending):
                resources = resource_groups[slot.task_id]
                if len(active) == jobs:
                    break
                if any(resources & held for held in active.values()):
                    continue
                active[pool.submit(run_slot, slot)] = resources
                pending.remove(slot)
            done, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in done:
                del active[future]
                future.result()
