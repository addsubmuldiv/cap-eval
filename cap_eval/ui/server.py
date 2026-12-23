"""Lightweight local HTTP server and REST API for CapEval Web UI."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
import json
import mimetypes
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
from urllib.parse import parse_qs, unquote, urlparse
from uuid import uuid4
import webbrowser
import yaml
from markdown_it import MarkdownIt

from ..accounting.evaluation_credentials import OPENAI_KEY_NAME, openai_key_path, read_saved_openai_key
from ..execution.external import known_slot
from ..execution.trials import ATTEMPT_NAME, Slot, read_attempts, read_usage, resource_waits
from ..planning.config import SAFE_ID, ConfigLoader, bounded_int, load_manifest, load_mapping, nonempty
from ..planning.profiles import (
    BUILTIN, config_path as software_config_path, load_software, resolve_project_config,
    save_software, software_lock, use_profile, validate_profile, validate_profile_name, validate_software,
)
from ..planning.quickstart import Check, preflight
from ..planning.project_config import BUDGETS, read_task_collection
from ..storage import EvalError, LockBusy, read_json, run_lock, write_json, write_text
from ..planning.report_metrics import report_agent_profile, windows_report_profile
from ..reporting.author import CONFIG as REPORT_AGENT_CONFIG, MAX_DRAFTS, REPORT_AGENT_STATUS
from ..reporting.report_credentials import save_report_key
from ..reporting.report_files import STANDARD_MARKDOWN
from ..reporting.report import trial_timing
from ..report_columns import overview_columns
from ..reporting.overview import metric_cell
from ..reporting.windows_agent import check_windows_report
from .config_assistant import suggest_config
from .live_events import display_live_line, summarize_model_requests
from .model_catalog import codex_models

STATIC_DIR = Path(__file__).resolve().parent / "static"
REPORT_MARKDOWN = MarkdownIt("js-default").disable("image")
ENV_KEY_NAMES = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
)
OPENAI_KEY_MAX_LENGTH = 512
PROFILE_FORM_FIELDS = {
    "harness", "model", "runtime", "credential_mode", "trusted_local_subscription", "image", "machines", "defaults", "report_agent",
    "multinode", "runner_location", "resource_wait_seconds", "resources", "permissions", "cache", "preflight",
}
TRIAL_LOG_STREAMS = (
    ("distributed.log", "分布式训练"),
    ("candidate.stdout.log", "候选"),
    ("candidate.stderr.log", "候选 stderr"),
    ("model-requests.jsonl", "候选模型请求"),
    ("verifier.stdout.log", "验收"),
    ("verifier.stderr.log", "验收 stderr"),
    ("review/reviewer.stdout.log", "验收 Agent"),
    ("review/reviewer.stderr.log", "验收 Agent stderr"),
    ("review/model-requests.jsonl", "验收模型请求"),
)


class UIHTTPServer(ThreadingHTTPServer):
    allow_reuse_port = False
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


@dataclass
class RunJob:
    """Tracks a background `cap-eval run` subprocess and its live output."""

    job_id: str
    config_path: Path
    run_dir: Path
    status: str = "running"
    exit_code: int | None = None
    logs: list[str] = field(default_factory=list)
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    finished_at: str | None = None
    log_updated_at: str | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def append_log(self, line: str) -> None:
        with self.lock:
            self.logs.append(line.rstrip("\r\n"))
            self.log_updated_at = datetime.now(timezone.utc).isoformat()
            if len(self.logs) > 400:
                self.logs = self.logs[-400:]

    def snapshot(self, *, include_logs: bool = False) -> dict:
        with self.lock:
            result = {
                "job_id": self.job_id, "run_id": self.run_dir.name, "run_dir": str(self.run_dir),
                "status": self.status, "exit_code": self.exit_code,
                "started_at": self.started_at, "finished_at": self.finished_at,
            }
            if include_logs:
                result["logs"] = list(self.logs)
                result["log_updated_at"] = self.log_updated_at
        return result


class RunInProgress(EvalError):
    def __init__(self, job: dict):
        super().__init__("已有评测正在运行，请在「运行进展」查看当前评测。")
        self.job = job


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    pkg_root = str(Path(__file__).resolve().parents[2])
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{pkg_root}{os.pathsep}{existing}" if existing else pkg_root
    return env


def _save_openai_key(key: str) -> None:
    path = openai_key_path()
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(dir=path.parent, prefix=".openai-", delete=False)
    scratch = Path(stream.name)
    try:
        with stream:
            stream.write(key.encode("ascii"))
        scratch.replace(path)
    finally:
        scratch.unlink(missing_ok=True)


class UIState:
    """Shared state for the local CapEval Web UI server."""

    def __init__(self, workspace: Path, config_path: Path, runs_root: Path):
        self.workspace = workspace.resolve()
        self.config_path = config_path.resolve()
        self.runs_root = runs_root.resolve()
        self.jobs: dict[str, RunJob] = {}
        self.jobs_lock = threading.Lock()
        self.report_retries: set[Path] = set()
        self.config_lock = threading.Lock()
        self.config_assistant_lock = threading.Lock()
        self.credential_lock = threading.Lock()
        self.openai_key_from_environment = bool(os.environ.get(OPENAI_KEY_NAME))

    def discover_runs(self) -> list[dict]:
        """Find run directories under runs_root (or if workspace itself is a run dir)."""
        candidates: list[Path] = []
        if (self.workspace / "manifest.json").is_file():
            candidates.append(self.workspace)
        for base in (self.runs_root, self.workspace / "runs"):
            if base.is_dir():
                for child in base.iterdir():
                    if child.is_dir() and ((child / "manifest.json").is_file() or (child / "report.json").is_file()):
                        if child.resolve() not in [c.resolve() for c in candidates]:
                            candidates.append(child)
        items = []
        for run_dir in candidates:
            report_file = run_dir / "report.json"
            manifest_file = run_dir / "manifest.json"
            mtime = (report_file if report_file.is_file() else manifest_file).stat().st_mtime
            summary = {"id": run_dir.name, "path": str(run_dir), "mtime": mtime, "has_report": report_file.is_file(),
                       "report_only": not manifest_file.is_file()}
            if report_file.is_file():
                try:
                    report = read_json(report_file)
                    summary["task_count"] = report.get("task_count", 0)
                    summary["repeats"] = report.get("repeats", 1)
                    summary["candidates"] = [
                        {
                            "id": c["id"],
                            "passed_runs": c.get("passed_runs", 0),
                            "valid_runs": c.get("valid_runs", 0),
                            "pending_runs": c.get("pending_runs", 0),
                        }
                        for c in report.get("candidates", [])
                    ]
                except Exception:
                    pass
            items.append(summary)
        items.sort(key=lambda x: x["mtime"], reverse=True)
        return items

    def resolve_run_dir(self, run_id: str) -> Path:
        for item in self.discover_runs():
            if item["id"] == run_id:
                return Path(item["path"]).resolve()
        direct = (self.runs_root / run_id).resolve()
        if direct.is_relative_to(self.runs_root) and direct.is_dir():
            return direct
        raise FileNotFoundError(f"Run directory not found: {run_id}")

    def latest_job(self) -> dict | None:
        with self.jobs_lock:
            snapshots = [job.snapshot() for job in reversed(tuple(self.jobs.values()))]
        return next((job for job in snapshots if job["status"] == "running"), snapshots[0] if snapshots else None)

    def report_status(self, run_dir: Path) -> dict:
        with self.jobs_lock:
            if run_dir in self.report_retries:
                return {"state": "running", "retrying": True}
        return _archive_report_status(run_dir)

    def retry_report(self, run_dir: Path) -> dict:
        running = {"state": "running", "retrying": True}
        with self.jobs_lock:
            if run_dir in self.report_retries:
                return running
            if _archive_report_status(run_dir).get("state") != "fallback":
                raise EvalError("生成失败或中断的 AI 报告才可以重试。请刷新归档状态。")
            config_file = _archived_file(run_dir, REPORT_AGENT_CONFIG)
            if config_file is None:
                raise EvalError("归档缺少报告 Agent 配置（report-agent.json），无法重试。")
            profile = report_agent_profile(read_json(config_file))
            timeout = (profile["timeout_seconds"] + 35 if profile.get("runtime") == "windows"
                       else MAX_DRAFTS * (profile["timeout"] + 30) + 35)
            self.report_retries.add(run_dir)

        def generate():
            try:
                subprocess.run([sys.executable, "-m", "cap_eval", "report", str(run_dir)],
                               env=_subprocess_env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, check=True, timeout=timeout)
            except (OSError, subprocess.SubprocessError):
                try:
                    with run_lock(run_dir):
                        if _read_report_status(run_dir).get("state") != "done":
                            write_json(run_dir / REPORT_AGENT_STATUS, {
                                "state": "fallback", "reason": "重新生成报告失败或超时。",
                            })
                except (EvalError, OSError):
                    pass  # Another process may be generating this report, or the archive was removed.
            finally:
                with self.jobs_lock:
                    self.report_retries.discard(run_dir)

        threading.Thread(target=generate, daemon=True).start()
        return running

    def start_run(
        self, config_path: Path, output_dir: Path | None = None, profile: str | None = None, *, config_yaml: str | None = None,
    ) -> RunJob:
        if config_yaml is None and not config_path.is_file():
            raise EvalError(f"Config file not found: {config_path}")
        if output_dir is None:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            output_dir = self.runs_root / f"{config_path.stem}-{stamp}-{uuid4().hex[:6]}"
        output_dir = output_dir.resolve()
        job_id = uuid4().hex[:10]
        job = RunJob(job_id=job_id, config_path=config_path, run_dir=output_dir)
        with self.jobs_lock:
            for existing in self.jobs.values():
                snapshot = existing.snapshot()
                if snapshot["status"] == "running":
                    raise RunInProgress(snapshot)
            self.jobs[job_id] = job

        def _worker() -> None:
            code = 1
            try:
                source = _draft_file(config_path, config_yaml) if config_yaml is not None else nullcontext(config_path)
                with source as run_config:
                    cmd = [sys.executable, "-u", "-m", "cap_eval", "run", str(run_config), "-o", str(output_dir)]
                    if profile:
                        cmd.extend(["--profile", profile])
                    with subprocess.Popen(
                        cmd, cwd=str(config_path.parent), env=_subprocess_env(), stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                    ) as proc:
                        assert proc.stdout is not None
                        for line in proc.stdout:
                            job.append_log(line)
                        code = proc.wait()
            except Exception as exc:
                job.append_log(f"Error: {exc}")
            finally:
                with job.lock:
                    job.exit_code = code
                    job.status = "done" if code == 0 else "error"
                    job.finished_at = datetime.now(timezone.utc).isoformat()

        threading.Thread(target=_worker, daemon=True).start()
        return job


def _read_report_status(run_dir: Path) -> dict:
    status_file = _archived_file(run_dir, REPORT_AGENT_STATUS)
    if status_file:
        try:
            status = read_json(status_file)
            if isinstance(status, dict):
                return status
        except EvalError:
            pass
    return {}


def _archive_report_status(run_dir: Path) -> dict:
    status = _read_report_status(run_dir)
    if status.get("state") != "running":
        return status
    # Every CLI writer holds the destination's run lock. An unlocked running
    # receipt means the writer ended without publishing a terminal state.
    try:
        with run_lock(run_dir, create=False):
            status = _read_report_status(run_dir)
    except FileNotFoundError:
        status = _read_report_status(run_dir)
    except LockBusy:
        return _read_report_status(run_dir)
    except (OSError, EvalError):
        return {"state": "unknown", "reason": "无法确认 AI 报告的生成状态，当前显示标准报告。"}
    if status.get("state") == "running":
        return {"state": "fallback", "reason": "上次 AI 报告生成已中断，可以重试。"}
    return status


def _scan_trial_progress(run_dir: Path, *, include_logs: bool = False, running: bool | None = None) -> dict:
    """Inspect manifest.json and trials/ directory for live run progress."""
    manifest_file = run_dir / "manifest.json"
    try:
        manifest = read_json(manifest_file) if manifest_file.is_file() else {}
    except (OSError, EvalError):
        manifest = {}

    tasks = manifest.get("tasks", [])
    candidates = manifest.get("candidates", [])
    repeats = int(manifest.get("repeats", 1))
    total = len(tasks) * len(candidates) * repeats
    trials_dir = run_dir / "trials"
    trials_state = []
    log_sources = []
    completed = 0
    counts = {"pass": 0, "fail": 0, "pending": 0, "infra_error": 0, "verification_error": 0,
              "running": 0, "interrupted": 0}
    blocked = {} if running else resource_waits(run_dir)

    archived_manifest = None
    for task in tasks:
        tid = task["id"]
        for cand in candidates:
            cid = cand["id"]
            for rep in range(1, repeats + 1):
                slot_dir = trials_dir / tid / cid / str(rep)
                status = "queued"
                verdict = None
                reason = None
                if slot_dir.is_dir():
                    attempts = sorted(
                        [d for d in slot_dir.iterdir() if d.is_dir() and d.name.startswith("attempt-")],
                        key=lambda p: p.name,
                    )
                    if attempts:
                        latest = attempts[-1]
                        rec_file = latest / "record.json"
                        if rec_file.is_file():
                            try:
                                rec = read_json(rec_file)
                                verdict = rec.get("verdict")
                                reason = rec.get("reason")
                                status = verdict or "done"
                            except Exception:
                                status = "done"
                            if verdict == "pending" and (latest / "judgment.json").is_file():
                                try:
                                    if archived_manifest is None:
                                        archived_manifest = load_manifest(run_dir)
                                    slot = known_slot(archived_manifest, tid, cid, rep)
                                    judged = next((item for item in read_attempts(run_dir, archived_manifest, slot)
                                                   if item.path == latest and item.record.get("judgment")), None)
                                    if judged:
                                        status = verdict = judged.verdict
                                        reason = judged.record["judgment"].get("reason")
                                except (EvalError, OSError, ValueError):
                                    pass  # An invalid archive judgment cannot override the recorded status.
                        else:
                            if running is None:
                                try:
                                    with run_lock(run_dir, create=False):
                                        running = False
                                except (FileNotFoundError, PermissionError):
                                    running = False
                                except (LockBusy, OSError, EvalError):
                                    running = True  # The archive may still have a writer.
                            if not running:
                                status = "interrupted"
                                reason = "试次已中断，没有写入判决。"
                            elif (latest / "verifier.stdout.log").is_file() or (latest / "review").is_dir():
                                status = "verifying"
                            else:
                                status = "running"
                        if include_logs:
                            log_sources.extend(_trial_log_sources(run_dir, latest, tid, cid, rep))
                if status in ("pass", "fail", "pending", "infra_error", "verification_error"):
                    completed += 1
                    counts[status] += 1
                elif status in ("running", "verifying"):
                    counts["running"] += 1
                elif status == "interrupted":
                    counts["interrupted"] += 1
                waiting = blocked.get(Slot(tid, cid, rep))
                if waiting and status in ("queued", "infra_error"):
                    status = "resource_timeout"
                    reason = waiting["reason"]
                trials_state.append({
                    "task_id": tid,
                    "candidate_id": cid,
                    "repeat": rep,
                    "status": status,
                    "verdict": verdict,
                    "reason": reason,
                })

    leases = None
    leases_file = run_dir / "resource-leases.json"
    if leases_file.is_file():
        try:
            leases = read_json(leases_file)
        except Exception:
            leases = None

    progress = {
        "total": total,
        "completed": completed,
        "counts": counts,
        "trials": trials_state,
        "leases": leases,
        "has_report": (run_dir / "report.json").is_file(),
    }
    try:
        progress["report_agent"] = read_json(run_dir / REPORT_AGENT_STATUS)
    except (OSError, EvalError):
        pass
    if include_logs:
        progress.update(_live_trial_logs(log_sources))
    return progress


def _trial_log_sources(run_dir: Path, attempt: Path, task: str, candidate: str, repeat: int) -> list:
    root = attempt.resolve()
    if not root.is_relative_to(run_dir.resolve()):
        return []
    traces = attempt / "mindspeed-codex-traces"
    streams = [(attempt / name, label) for name, label in TRIAL_LOG_STREAMS]
    streams += [(file, "Workflow Agent") for file in traces.glob("*.jsonl")]
    streams += [(file, "Workflow Agent stderr") for file in traces.glob("*.stderr.log")]
    for file in (attempt / "review" / "tools").glob("*/verifier.*.log"):
        streams.append((file, f"验收检查 {file.parent.name}"))
    sources = []
    for path, label in streams:
        try:
            if not path.resolve().is_relative_to(root) or not path.is_file():
                continue
            info = path.stat()
            if info.st_size:
                sources.append((info.st_mtime_ns, path, f"{task} / {candidate} / #{repeat} · {label}"))
        except OSError:
            continue
    return sources


def _read_file_tail(path: Path, limit: int) -> tuple[bytes, bool]:
    with path.open("rb") as stream:
        start = max(0, stream.seek(0, os.SEEK_END) - limit)
        stream.seek(start)
        return stream.read(limit), bool(start)


def _live_trial_logs(sources: list) -> dict:
    blocks = []
    updated = None
    for stamp, path, label in sorted(sources, key=lambda source: (source[0], source[2], source[1]))[-12:]:
        try:
            raw, truncated = _read_file_tail(path, 24000)
        except OSError:
            continue
        lines = raw.decode("utf-8", errors="replace").splitlines()
        if truncated:
            lines = lines[1:]
        if path.name == "model-requests.jsonl":
            preview = summarize_model_requests(lines)
        else:
            preview = [display_live_line(line.strip()) for line in lines if line.strip()]
        if visible := [line for line in preview if line]:
            blocks.append({"label": label, "lines": visible[-20:]})
            updated = datetime.fromtimestamp(stamp / 1_000_000_000, tz=timezone.utc).isoformat()
    return {"trial_logs": blocks, "trial_logs_updated_at": updated}


def _read_text_safe(path: Path, max_chars: int = 24000) -> str | None:
    try:
        # Four bytes cover any UTF-8 code point. Allow CRLF normalization too.
        raw, truncated = _read_file_tail(path, max_chars * 4)
    except (FileNotFoundError, IsADirectoryError):
        return None
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    if truncated or len(text) > max_chars:
        return "... (truncated) ...\n" + text[-max_chars:]
    return text


def _archived_file(directory: Path, name: str) -> Path | None:
    path = (directory / name).resolve()
    if path.is_relative_to(directory.resolve()) and path.is_file():
        return path
    return None


def _run_preflight(config_path: Path, profile: str | None = None, probe_devices=False) -> dict:
    from ..cli import machine_connections

    try:
        config, name, collection = resolve_project_config(load_mapping(config_path), config_path.parent, profile)
        with ExitStack() as stack:
            result = preflight(
                config,
                config_path.parent,
                probe_standard=True,
                probe_devices=probe_devices,
                config_path=config_path,
                connections=machine_connections(config, stack, interactive=False),
                profile_name=name,
                task_collection=collection,
            )
    except (EvalError, OSError, ValueError, subprocess.SubprocessError) as exc:
        result = Check()
        result.issue("config", exc)
    ok = result.plan is not None and not any(row["severity"] == "error" for row in result.issues)
    return {**result.summary(), "ok": ok, "profile": result.profile_name}


def _config_snapshot(path: Path) -> tuple[bool, str, str]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return False, "", "missing"
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise EvalError(f"{path.name} 不是有效的 UTF-8 文件，请转换为 UTF-8 后刷新页面。") from error
    return True, text, sha256(raw).hexdigest()


def _parse_config(text: str) -> dict:
    parsed = yaml.load(text, Loader=ConfigLoader)
    if not isinstance(parsed, dict) or any(not isinstance(key, str) for key in parsed):
        raise EvalError("YAML root must be a mapping with string keys")
    return parsed


def _config_draft(body: dict) -> tuple[str, dict]:
    if isinstance(body.get("yaml"), str):
        text = body["yaml"]
        return text, _parse_config(text)
    if isinstance(body.get("config"), dict):
        config = body["config"]
        return yaml.safe_dump(config, allow_unicode=True, sort_keys=False), config
    raise EvalError("Provide 'yaml' or 'config'")


def _task_editor_data(config: dict, base: Path) -> dict:
    spec = config.get("tasks", {"directory": "./tasks"})
    if not isinstance(spec, dict):
        return {"editable": False, "tasks": [], "issues": []}
    collection = read_task_collection({**config, "tasks": spec}, base, unified=True)
    return {
        "editable": "file" not in spec,
        "tasks": [{"id": row.id, "inherited_distributed": row.inherited_distributed} for row in collection.rows],
        "issues": collection.issues,
    }


def _software_snapshot(path: Path) -> tuple[dict, bool, str]:
    exists, text, revision = _config_snapshot(path)
    return (validate_software(_parse_config(text)) if exists else deepcopy(BUILTIN)), exists, revision


def _profiles_payload(path: Path, software: dict, exists: bool, revision: str) -> dict:
    extras = {}
    for name, profile in software["profiles"].items():
        options = {key: value for key, value in profile.items() if key not in PROFILE_FORM_FIELDS}
        extras[name] = yaml.safe_dump(options, sort_keys=False, allow_unicode=True) if options else ""
    return {
        **software, "path": str(path), "exists": exists, "revision": revision, "profile_extras": extras, "budget_defaults": BUDGETS,
        "env_keys": {key: bool(os.environ.get(key)) for key in ENV_KEY_NAMES},
    }


def _profile_draft(body: dict, name: str) -> dict:
    common = body.get("fields")
    extra_yaml = body.get("extras_yaml")
    if not isinstance(common, dict) or common.keys() - PROFILE_FORM_FIELDS or not isinstance(extra_yaml, str):
        raise EvalError("Profile 表单格式无效。")
    extras = _parse_config(extra_yaml) if extra_yaml.strip() else {}
    if overlap := extras.keys() & PROFILE_FORM_FIELDS:
        raise EvalError(f"请在表单中修改这些字段：{', '.join(sorted(overlap))}")
    if common.get("runner_location") == "local" and "usage" not in extras:
        extras["usage"] = {"metering": "codex-host-subscription"}
    profile = validate_profile({**common, **extras}, name)
    if "model" in profile:
        nonempty(profile["model"], f"{name}.model")
    if "machines" in profile:
        machines = profile["machines"]
        if not isinstance(machines, list) or not machines:
            raise EvalError(f"{name}.machines must be a nonempty list")
        for machine in machines:
            nonempty(machine, f"{name}.machines")
    for key, value in profile.get("defaults", {}).items():
        bounded_int(value, f"{name}.defaults.{key}", minimum=0 if key == "cards" else 1)
    if "resource_wait_seconds" in profile:
        bounded_int(profile["resource_wait_seconds"], f"{name}.resource_wait_seconds")
    return profile


@contextmanager
def _worker_password_updates(name, profile, previous, passwords):
    from ..sandbox.worker_ssh import save_worker_password

    if not isinstance(passwords, dict):
        raise EvalError("SSH 密码必须对应到具体训练机器。")
    workers = {row["ssh"]: row for row in profile.get("multinode", {}).get("workers", ()) if isinstance(row, dict)}
    old_refs = {row["ssh"]: row.get("ssh_credential_ref") for row in previous.get("multinode", {}).get("workers", ())
                if isinstance(row, dict)}
    if passwords.keys() - workers.keys():
        raise EvalError("SSH 密码必须对应到当前 Profile 中的训练机器。")
    for address, worker in workers.items():
        if address in passwords:
            worker["ssh_credential_ref"] = uuid4().hex
        elif worker.get("ssh_credential_ref") and worker["ssh_credential_ref"] != old_refs.get(address):
            raise EvalError("已保存的 SSH 密码只能用于原 Profile 中的同一登录地址。")
    validate_profile(profile, name)
    with ExitStack() as rollback:
        for address, password in passwords.items():
            path = save_worker_password(address, workers[address]["ssh_credential_ref"], password)
            rollback.callback(path.unlink, missing_ok=True)
        yield
        rollback.pop_all()


@contextmanager
def _draft_file(path: Path, text: str):
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=path.parent,
        prefix=".cap-eval-draft-", suffix=".yaml", delete=False,
    ) as stream:
        scratch = Path(stream.name)
        stream.write(text)
    try:
        yield scratch
    finally:
        scratch.unlink(missing_ok=True)


def make_handler(state: UIState):
    """Create an HTTP request handler bound to the given UIState."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _send_json(self, payload: object, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def _host_matches(self, names: set[str]) -> bool:
            hosts = self.headers.get_all("Host") or []
            if len(hosts) != 1:
                return False
            port = self.server.server_port
            allowed = {f"{name.lower()}:{port}" for name in names}
            if port == 80:
                allowed.update(name.lower() for name in names)
            return hosts[0].lower() in allowed

        def _local_address(self) -> bool:
            names = {"127.0.0.1", "localhost", "[::1]"}
            bound = ip_address(self.server.server_address[0])
            if bound.is_loopback:
                names.add(f"[{bound}]" if bound.version == 6 else str(bound))
            return ip_address(self.client_address[0]).is_loopback and self._host_matches(names)

        def _allow_read(self) -> bool:
            address = ip_address(self.connection.getsockname()[0])
            names = {f"[{address}]" if address.version == 6 else str(address), socket.gethostname()}
            if address.version == 6 and address.ipv4_mapped:
                names.add(str(address.ipv4_mapped))
            if binding := getattr(self.server, "capeval_bind_name", None):
                names.add(binding)
            origins = self.headers.get_all("Origin") or []
            if (self._local_address() or self._host_matches(names)) and (
                not origins or origins == [f"http://{self.headers.get('Host')}"]
            ):
                return True
            self._send_json({"error": "请通过 CapEval 启动时显示的地址或执行机的局域网地址访问。"},
                            HTTPStatus.FORBIDDEN)
            return False

        def _local_origin(self) -> bool:
            return self._local_address() and self.headers.get("Origin") == f"http://{self.headers.get('Host')}"

        def _allow_local_action(self) -> bool:
            if self._local_origin():
                return True
            authority = "[::1]" if self.server.address_family == socket.AF_INET6 else "127.0.0.1"
            self._send_json({"error": f"此地址为只读。请在 CapEval 启动端通过回环地址访问（例如 http://{authority}:{self.server.server_port}/）。"},
                            HTTPStatus.FORBIDDEN)
            return False

        def _save_local_credential(self) -> None:
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if self.headers.get_content_type() != "application/json" or not 0 < size <= 4096:
                    raise ValueError
                body = self._read_json_body()
                key = body.get("key") if isinstance(body, dict) else None
                if not isinstance(key, str):
                    raise ValueError
                key = key.strip()
                if not 0 < len(key) <= OPENAI_KEY_MAX_LENGTH or any(not "!" <= char <= "~" for char in key):
                    raise ValueError
            except ValueError:
                self._send_json({"error": "请输入有效格式的 OpenAI API Key。"}, HTTPStatus.BAD_REQUEST)
                return

            try:
                with state.credential_lock:
                    _save_openai_key(key)
                    if not state.openai_key_from_environment:
                        os.environ[OPENAI_KEY_NAME] = key
            except OSError:
                self._send_json({"error": "保存 API Key 失败，请检查服务的凭证目录是否可写。"},
                                HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            source = "environment" if state.openai_key_from_environment else "saved"
            self._send_json({"configured": True, "source": source})

        def _serve_static(self, rel_path: str) -> None:
            clean = rel_path.lstrip("/") or "index.html"
            target = (STATIC_DIR / clean).resolve()
            if not target.is_relative_to(STATIC_DIR.resolve()) or not target.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            mime, _ = mimetypes.guess_type(str(target))
            data = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            if not self._allow_read():
                return
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)

            try:
                if path == "/" or path.startswith("/static/"):
                    rel = "index.html" if path == "/" else path[len("/static/"):]
                    self._serve_static(rel)
                    return

                if path == "/api/workspace":
                    self._send_json({
                        "workspace": str(state.workspace),
                        "can_edit": self._local_address(),
                        "config_path": str(state.config_path),
                        "config_exists": state.config_path.is_file(),
                        "runs_root": str(state.runs_root),
                        "runs": state.discover_runs(),
                        "latest_job": state.latest_job(),
                    })
                    return

                if path == "/api/project-config":
                    try:
                        exists, raw_yaml, revision = _config_snapshot(state.config_path)
                    except EvalError as error:
                        self._send_json({"error": str(error)}, HTTPStatus.UNPROCESSABLE_ENTITY)
                        return
                    config_error = None
                    try:
                        parsed_cfg = _parse_config(raw_yaml) if raw_yaml.strip() else {}
                    except (EvalError, yaml.YAMLError) as error:
                        parsed_cfg = {}
                        config_error = str(error)
                    self._send_json({
                        "exists": exists,
                        "path": str(state.config_path),
                        "yaml": raw_yaml,
                        "config": parsed_cfg,
                        "revision": revision,
                        "config_error": config_error,
                        "task_editor": _task_editor_data(parsed_cfg, state.config_path.parent),
                    })
                    return

                if path == "/api/profiles":
                    cfg_path = software_config_path()
                    self._send_json(_profiles_payload(cfg_path, *_software_snapshot(cfg_path)))
                    return

                if path.startswith("/api/run/"):
                    job_id = unquote(path[len("/api/run/"):])
                    with state.jobs_lock:
                        job = state.jobs.get(job_id)
                    if not job:
                        self._send_json({"error": "Job not found"}, HTTPStatus.NOT_FOUND)
                        return
                    snapshot = job.snapshot(include_logs=True)
                    progress = _scan_trial_progress(job.run_dir, include_logs=True, running=snapshot["status"] == "running")
                    self._send_json({**snapshot, "progress": progress})
                    return

                if path.startswith("/api/runs/"):
                    rest = path[len("/api/runs/"):]
                    if rest.endswith("/standard-report"):
                        run_dir = state.resolve_run_dir(unquote(rest[:-len("/standard-report")]))
                        report_file = _archived_file(run_dir, STANDARD_MARKDOWN) or _archived_file(run_dir, "report-latest.md")
                        if report_file is None:
                            raise FileNotFoundError("标准报告尚未生成。")
                        self._send_json({"html": REPORT_MARKDOWN.render(report_file.read_text(encoding="utf-8"))})
                        return
                    if rest.endswith("/report-status"):
                        run_dir = state.resolve_run_dir(unquote(rest[:-len("/report-status")]))
                        self._send_json(state.report_status(run_dir))
                        return
                    if rest.endswith("/ai-report"):
                        run_dir = state.resolve_run_dir(unquote(rest[:-len("/ai-report")]))
                        status_file = _archived_file(run_dir, REPORT_AGENT_STATUS)
                        status = read_json(status_file) if status_file else {}
                        name = status.get("markdown")
                        report_file = None
                        if status.get("state") == "done" and isinstance(name, str):
                            if re.fullmatch(r"report(?:-[1-9][0-9]*)?\.md", name):
                                report_file = _archived_file(run_dir, name)
                        if report_file is None:
                            raise FileNotFoundError("AI 报告尚未生成。")
                        html = REPORT_MARKDOWN.render(report_file.read_text(encoding="utf-8"))
                        self._send_json({"html": html})
                        return
                    if rest.endswith("/markdown"):
                        run_dir = state.resolve_run_dir(unquote(rest[:-len("/markdown")]))
                        report_file = _archived_file(run_dir, "report-latest.md")
                        if report_file is None:
                            raise FileNotFoundError("Markdown 报告尚未生成。")
                        data = report_file.read_bytes()
                        self.send_response(HTTPStatus.OK)
                        self.send_header("Content-Type", "text/plain; charset=utf-8")
                        self.send_header("X-Content-Type-Options", "nosniff")
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                        return
                    if rest.endswith("/trial"):
                        run_id = unquote(rest[:-len("/trial")])
                        run_dir = state.resolve_run_dir(run_id)
                        task_id = query.get("task", [""])[0]
                        cand_id = query.get("candidate", [""])[0]
                        repeat_text = query.get("repeat", ["1"])[0]
                        attempt_name = query.get("attempt", [None])[0]
                        if (not SAFE_ID.fullmatch(task_id) or not SAFE_ID.fullmatch(cand_id)
                                or not re.fullmatch(r"[1-9][0-9]{0,8}", repeat_text)
                                or (attempt_name is not None and not ATTEMPT_NAME.fullmatch(attempt_name))):
                            self._send_json({"error": "题目、候选、轮次或尝试编号无效。"}, HTTPStatus.BAD_REQUEST)
                            return
                        repeat = int(repeat_text)
                        manifest = load_manifest(run_dir) if (run_dir / "manifest.json").is_file() else None
                        if manifest is not None:
                            try:
                                slot = known_slot(manifest, task_id, cand_id, repeat)
                            except EvalError as exc:
                                raise FileNotFoundError("试次归档不存在。") from exc
                        slot_dir = (run_dir / "trials" / task_id / cand_id / str(repeat)).resolve()
                        if not slot_dir.is_relative_to(run_dir / "trials"):
                            self._send_json({"error": "Invalid path"}, HTTPStatus.BAD_REQUEST)
                            return
                        attempt_dir = None
                        if attempt_name is not None:
                            selected_attempt = slot_dir / attempt_name
                            if not selected_attempt.is_dir() or not selected_attempt.resolve().is_relative_to(slot_dir):
                                raise FileNotFoundError("试次归档不存在。")
                            attempt_dir = selected_attempt
                        elif slot_dir.is_dir():
                            attempts = sorted(
                                [d for d in slot_dir.iterdir() if ATTEMPT_NAME.fullmatch(d.name) and d.is_dir()
                                 and d.resolve().is_relative_to(slot_dir)],
                                key=lambda p: int(p.name.removeprefix("attempt-")),
                            )
                            if attempts:
                                attempt_dir = attempts[-1]
                        prompt_name = f"tasks/{task_id}/prompt/prompt.md"
                        task = None
                        if manifest is not None:
                            task = next((task for task in manifest["tasks"] if task["id"] == task_id), None)
                            prompt_name = (task or {}).get("prompt", {}).get("path")
                        prompt_file = _archived_file(run_dir / "inputs", prompt_name) if prompt_name else None
                        delivery = None
                        if attempt_dir and attempt_dir.resolve().is_relative_to(run_dir):
                            delivery = attempt_dir / "delivery"
                            if not delivery.is_dir():
                                delivery = attempt_dir / "workspace"
                            if not delivery.resolve().is_relative_to(attempt_dir.resolve()):
                                delivery = None
                        if preview := query.get("file", [None])[0]:
                            file = _archived_file(delivery, preview) if delivery else None
                            if file is None:
                                self._send_json({"error": "交付物文件不存在。"}, HTTPStatus.NOT_FOUND)
                            else:
                                with file.open("rb") as stream:
                                    raw = stream.read(8001)
                                preview_text = raw[:8000].decode("utf-8", errors="replace")
                                if len(raw) > 8000:
                                    preview_text += "\n…（预览已截断，完整文件见运行归档）"
                                self._send_json({"preview": preview_text})
                            return
                        record_path = attempt_dir / "record.json" if attempt_dir else None
                        record = read_json(record_path) if record_path and record_path.is_file() else None
                        judgment = None
                        if manifest is not None and record and (attempt_dir / "judgment.json").is_file():
                            attempt = next(item for item in read_attempts(run_dir, manifest, slot)
                                           if item.path.name == attempt_dir.name)
                            judgment = attempt.record.get("judgment")
                            if judgment:
                                record = {**attempt.record, "verdict": attempt.verdict, "reason": judgment.get("reason")}
                        usage = (record or {}).get("usage")
                        if usage is None and attempt_dir and (usage_path := _archived_file(attempt_dir, "usage.json")):
                            usage = read_usage(usage_path)
                            candidate = next((row for row in manifest["candidates"] if row["id"] == cand_id), {}) if manifest else {}
                            settings = candidate.get("usage", {})
                            if task and (task.get("sandbox") or (settings.get("metering") and not task.get("adapter"))) and (
                                journal := _archived_file(attempt_dir, "model-requests.jsonl")
                            ):
                                from ..accounting.metering import recover_open_ledger
                                usage = recover_open_ledger(journal, usage)
                        delivery_files = [{"path": f.relative_to(delivery).as_posix()} for f in sorted(delivery.rglob("*"))
                                          if f.is_file() and f.resolve().is_relative_to(delivery.resolve())] if delivery else []
                        def trial_log(name: str) -> str | None:
                            file = _archived_file(attempt_dir, name) if attempt_dir else None
                            return _read_text_safe(file) if file else None

                        self._send_json({
                            "task_id": task_id,
                            "candidate_id": cand_id,
                            "repeat": repeat,
                            "prompt": _read_text_safe(prompt_file) if prompt_file else None,
                            "record": record,
                            "timing": trial_timing(record) if record else None,
                            "verdict": judgment or (read_json(attempt_dir / "verdict.json") if attempt_dir and (attempt_dir / "verdict.json").is_file() else None),
                            "judgment": judgment,
                            "usage": usage,
                            "candidate_stdout": trial_log("candidate.stdout.log"),
                            "candidate_stderr": trial_log("candidate.stderr.log"),
                            "verifier_stdout": trial_log("verifier.stdout.log"),
                            "verifier_stderr": trial_log("verifier.stderr.log"),
                            "reviewer_stdout": trial_log("review/reviewer.stdout.log"),
                            "reviewer_stderr": trial_log("review/reviewer.stderr.log"),
                            "distributed_log": trial_log("distributed.log"),
                            "runner_error": trial_log("runner-error.log"),
                            "delivery_files": delivery_files,
                        })
                        return

                    run_id = unquote(rest)
                    run_dir = state.resolve_run_dir(run_id)
                    manifest = read_json(run_dir / "manifest.json") if (run_dir / "manifest.json").is_file() else None
                    report = read_json(run_dir / "report.json") if (run_dir / "report.json").is_file() else None
                    if report and report.get("metric_layouts"):
                        labels, layouts = overview_columns(report["metric_layouts"])
                        report["metric_columns"] = labels
                        for row in report["matrix"]:
                            columns = layouts.get(row["task_id"], {})
                            for result in row["results"].values():
                                result["metric_cells"] = {
                                    label: metric_cell(result.get("metrics", {}), parts)
                                    for label, parts in columns.items()
                                }
                    progress = _scan_trial_progress(run_dir)
                    progress["report_agent"] = state.report_status(run_dir)
                    self._send_json({
                        "id": run_dir.name,
                        "path": str(run_dir),
                        "manifest": manifest,
                        "report": report,
                        "progress": progress,
                    })
                    return

                self.send_error(HTTPStatus.NOT_FOUND)
            except FileNotFoundError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_PUT(self) -> None:  # noqa: N802
            if not self._allow_local_action():
                return
            path = urlparse(self.path).path
            try:
                body = self._read_json_body()
                if path == "/api/project-config":
                    text, config = _config_draft(body)
                    revision = body.get("revision")
                    check_requested = body.get("preflight", True)
                    if not isinstance(check_requested, bool):
                        raise EvalError("preflight must be a boolean")
                    with state.config_lock:
                        if revision is not None and _config_snapshot(state.config_path)[2] != revision:
                            self._send_json({"error": "配置文件已从别处修改，请重新加载后再保存。"}, HTTPStatus.CONFLICT)
                            return
                        check = None
                        if check_requested:
                            with _draft_file(state.config_path, text) as scratch:
                                check = _run_preflight(scratch)
                        current = _config_snapshot(state.config_path)
                        if revision is not None and current[2] != revision:
                            self._send_json({"error": "预检期间配置文件已从别处修改，请重新加载。"}, HTTPStatus.CONFLICT)
                            return
                        saved = check is None or check["ok"]
                        if saved and (not current[0] or current[1].replace("\r\n", "\n") != text.replace("\r\n", "\n")):
                            write_text(state.config_path, text, preserve_mode=True)
                        _, saved_yaml, saved_revision = _config_snapshot(state.config_path)
                    self._send_json({
                        "saved": saved, "path": str(state.config_path), "check": check,
                        "yaml": saved_yaml, "config": config, "revision": saved_revision,
                        "task_editor": _task_editor_data(config, state.config_path.parent),
                    })
                    return

                if path == "/api/test-profile":
                    from ..cli import profile_preflight, check_passed
                    name = str(body.get("name", ""))
                    validate_profile_name(name)
                    result = profile_preflight(name, software_config_path(), interactive=False)
                    self._send_json({"ok": check_passed(result), "issues": result.issues, "runtime": result.runtime_probes})
                    return

                if path == "/api/profiles":
                    if "default_profile" in body:
                        name = use_profile(str(body["default_profile"]))
                    else:
                        name = load_software()[0]["default_profile"]
                    self._send_json({"saved": True, "default_profile": name})
                    return

                if path.startswith("/api/profiles/"):
                    name = unquote(path.removeprefix("/api/profiles/"))
                    validate_profile_name(name)
                    create = body.get("create")
                    if type(create) is not bool:
                        raise EvalError("请选择新建或编辑 Profile。")
                    profile = _profile_draft(body, name)
                    if "report_key" in body and profile.get("report_agent", {}).get("credential_mode") != "api":
                        raise EvalError("请先选择报告服务 API 凭证方式。")
                    cfg_path = software_config_path()
                    with software_lock(cfg_path):
                        software, exists, revision = _software_snapshot(cfg_path)
                        if body.get("revision") != revision:
                            self._send_json({"error": "Profile 配置已更新，请关闭管理窗口，重新打开后再编辑。"}, HTTPStatus.CONFLICT)
                            return
                        if create == (name in software["profiles"]):
                            error = f"Profile {name} 已存在。" if create else f"Profile {name} 已不存在。"
                            self._send_json({"error": error}, HTTPStatus.CONFLICT)
                            return
                        previous = software["profiles"].get(name, {})
                        with _worker_password_updates(name, profile, previous, body.get("ssh_passwords", {})):
                            if "report_key" in body:
                                with state.credential_lock:
                                    save_report_key(profile["report_agent"]["provider"], body["report_key"])
                            software["profiles"][name] = profile
                            save_software(cfg_path, software, exists=exists)
                        self._send_json(_profiles_payload(cfg_path, *_software_snapshot(cfg_path)))
                    return

                self.send_error(HTTPStatus.NOT_FOUND)
            except (EvalError, yaml.YAMLError, ValueError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_POST(self) -> None:  # noqa: N802
            if not self._allow_local_action():
                return
            path = urlparse(self.path).path
            if path == "/api/credentials/openai":
                self._save_local_credential()
                return
            try:
                body = self._read_json_body()
                if path == "/api/model-catalog/codex":
                    try:
                        models = codex_models(state.workspace)
                    except EvalError as exc:
                        self._send_json({"error": str(exc)}, HTTPStatus.SERVICE_UNAVAILABLE)
                        return
                    self._send_json({"models": models})
                    return

                if path == "/api/project-config/assist":
                    if not state.config_assistant_lock.acquire(blocking=False):
                        self._send_json({"error": "配置助手正在生成另一份草稿。"}, HTTPStatus.CONFLICT)
                        return
                    try:
                        if isinstance(body.get("yaml"), str) and not body["yaml"].strip():
                            body = {**body, "yaml": "{}"}
                        _, base = _config_draft(body)
                        config, changes, questions = suggest_config(state.config_path.parent, base, body.get("request", ""))
                        text, _ = _config_draft({"config": config})
                        with _draft_file(state.config_path, text) as scratch:
                            check = _run_preflight(scratch)
                        self._send_json({
                            "yaml": text, "config": config, "changes": changes,
                            "questions": questions, "check": check,
                            "task_editor": _task_editor_data(config, state.config_path.parent),
                        })
                    finally:
                        state.config_assistant_lock.release()
                    return
                if path == "/api/project-config/draft":
                    text, config = _config_draft(body)
                    self._send_json({"yaml": text, "config": config,
                                     "task_editor": _task_editor_data(config, state.config_path.parent)})
                    return
                if path == "/api/project-config/tasks":
                    _, config = _config_draft(body)
                    self._send_json(_task_editor_data(config, state.config_path.parent))
                    return
                if path == "/api/project-config/check":
                    probe_devices = body.get("probe_devices") is True
                    if "config" in body or "yaml" in body:
                        text, _ = _config_draft(body)
                        with _draft_file(state.config_path, text) as draft:
                            result = _run_preflight(draft, body.get("profile"), probe_devices)
                    else:
                        result = _run_preflight(state.config_path, body.get("profile"), probe_devices)
                    self._send_json(result)
                    return

                if path == "/api/report-agent/check":
                    profile = windows_report_profile(body.get("profile"))
                    self._send_json(check_windows_report(profile))
                    return

                if path.startswith("/api/runs/") and path.endswith("/retry-report"):
                    run_id = unquote(path[len("/api/runs/"):-len("/retry-report")])
                    try:
                        run_dir = state.resolve_run_dir(run_id)
                    except FileNotFoundError:
                        self._send_json({"error": f"找不到归档 {run_id}。"}, HTTPStatus.NOT_FOUND)
                        return
                    if not (run_dir / "report.json").is_file():
                        raise EvalError("评测结果尚未生成。")
                    latest = state.latest_job()
                    if latest and latest["status"] == "running":
                        self._send_json({"error": "请等待当前评测结束再重新生成报告。"}, HTTPStatus.CONFLICT)
                        return
                    self._send_json(state.retry_report(run_dir), HTTPStatus.ACCEPTED)
                    return

                if path == "/api/run":
                    out_dir = None
                    if body.get("output_dir"):
                        if not isinstance(body["output_dir"], str):
                            raise EvalError("输出目录必须是路径字符串。")
                        out_dir = (state.runs_root / body["output_dir"]).resolve()
                        if out_dir.parent != state.runs_root:
                            raise EvalError("网页评测的输出目录必须是归档目录下的直接子目录。")
                    with state.config_lock:
                        exists, text, revision = _config_snapshot(state.config_path)
                        if not exists:
                            raise EvalError(f"Config file not found: {state.config_path}")
                        if body.get("revision", revision) != revision:
                            self._send_json({"error": "配置在启动评测前被修改，请重新加载后再试。"}, HTTPStatus.CONFLICT)
                            return
                        job = state.start_run(state.config_path, output_dir=out_dir, profile=body.get("profile"), config_yaml=text)
                    self._send_json(job.snapshot())
                    return

                self.send_error(HTTPStatus.NOT_FOUND)
            except subprocess.TimeoutExpired:
                self._send_json({"error": "重新生成报告超时。"}, HTTPStatus.GATEWAY_TIMEOUT)
            except RunInProgress as exc:
                self._send_json({"error": str(exc), "active_job": exc.job}, HTTPStatus.CONFLICT)
            except (EvalError, KeyError, ValueError, yaml.YAMLError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    return Handler


def serve_ui(
    workspace: Path,
    *,
    config_path: Path | None = None,
    runs_root: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 18765,
    open_browser: bool = True,
) -> None:
    """Start the local CapEval Web UI server and block until interrupted."""
    ws = workspace.resolve()
    cfg = (config_path or (ws / "eval.yaml")).resolve()
    runs = (runs_root or (ws / "runs")).resolve()
    state = UIState(ws, cfg, runs)
    server_type = UIHTTPServer
    if ":" in host:
        class IPv6Server(UIHTTPServer):
            address_family = socket.AF_INET6

        server_type = IPv6Server
    server = server_type((host, port), make_handler(state))
    server.capeval_bind_name = f"[{host}]" if ":" in host else host
    if not state.openai_key_from_environment:
        try:
            if key := read_saved_openai_key():
                os.environ[OPENAI_KEY_NAME] = key
        except (EvalError, OSError, ValueError):
            print("Could not read the saved OpenAI API key.")
    address = server.server_address[0]
    authority = {"0.0.0.0": "127.0.0.1", "::": "[::1]"}.get(address)
    if authority is None:
        authority = f"[{address}]" if ":" in address else address
    url = f"http://{authority}:{server.server_port}/"
    print(f"CapEval Web UI running at {url}")
    if not ip_address(address).is_loopback:
        print("Editing requires a loopback address on the CapEval host. Other addresses are read-only.")
    print(f"Workspace: {ws}")
    print("Press Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping CapEval Web UI...")
    finally:
        server.server_close()
