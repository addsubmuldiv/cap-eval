"""Lightweight local HTTP server and REST API for CapEval Web UI."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from urllib.parse import parse_qs, unquote, urlparse
from uuid import uuid4
import webbrowser
import yaml

from ..execution.external import known_slot
from ..execution.trials import read_attempts
from ..planning.config import ConfigLoader, load_manifest, load_mapping
from ..planning.profiles import config_path as software_config_path, load_software, resolve_project_config, use_profile
from ..planning.quickstart import Check, preflight
from ..storage import EvalError, read_json, write_text

STATIC_DIR = Path(__file__).resolve().parent / "static"
ENV_KEY_NAMES = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
)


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
    lock: threading.Lock = field(default_factory=threading.Lock)

    def append_log(self, line: str) -> None:
        with self.lock:
            self.logs.append(line.rstrip("\r\n"))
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
        return result


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    pkg_root = str(Path(__file__).resolve().parents[2])
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{pkg_root}{os.pathsep}{existing}" if existing else pkg_root
    return env


class UIState:
    """Shared state for the local CapEval Web UI server."""

    def __init__(self, workspace: Path, config_path: Path, runs_root: Path):
        self.workspace = workspace.resolve()
        self.config_path = config_path.resolve()
        self.runs_root = runs_root.resolve()
        self.jobs: dict[str, RunJob] = {}
        self.jobs_lock = threading.Lock()
        self.config_lock = threading.Lock()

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
            summary = {"id": run_dir.name, "path": str(run_dir), "mtime": mtime, "has_report": report_file.is_file()}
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
            self.jobs[job_id] = job

        def _worker() -> None:
            code = 1
            try:
                source = _draft_file(config_path, config_yaml) if config_yaml is not None else nullcontext(config_path)
                with source as run_config:
                    cmd = [sys.executable, "-m", "cap_eval", "run", str(run_config), "-o", str(output_dir)]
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


def _scan_trial_progress(run_dir: Path) -> dict:
    """Inspect manifest.json and trials/ directory for live run progress."""
    manifest_file = run_dir / "manifest.json"
    if not manifest_file.is_file():
        return {"total": 0, "completed": 0, "trials": []}
    try:
        manifest = read_json(manifest_file)
    except Exception:
        return {"total": 0, "completed": 0, "trials": []}

    tasks = manifest.get("tasks", [])
    candidates = manifest.get("candidates", [])
    repeats = int(manifest.get("repeats", 1))
    total = len(tasks) * len(candidates) * repeats
    trials_dir = run_dir / "trials"
    trials_state = []
    completed = 0
    counts = {"pass": 0, "fail": 0, "pending": 0, "infra_error": 0, "verification_error": 0, "running": 0}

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
                        ver_file = latest / "verdict.json"
                        if rec_file.is_file():
                            try:
                                rec = read_json(rec_file)
                                verdict = rec.get("verdict")
                                reason = rec.get("reason")
                                status = verdict or "done"
                            except Exception:
                                status = "done"
                        elif ver_file.is_file():
                            try:
                                ver = read_json(ver_file)
                                verdict = ver.get("verdict")
                                reason = ver.get("reason")
                                status = verdict or "verifying"
                            except Exception:
                                status = "verifying"
                        else:
                            status = "running"
                if status in ("pass", "fail", "pending", "infra_error", "verification_error"):
                    completed += 1
                    counts[status] += 1
                elif status == "running":
                    counts["running"] += 1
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

    return {
        "total": total,
        "completed": completed,
        "counts": counts,
        "trials": trials_state,
        "leases": leases,
        "has_report": (run_dir / "report.json").is_file(),
    }


def _read_text_safe(path: Path, max_chars: int = 24000) -> str | None:
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8", errors="replace")
    if len(text) > max_chars:
        return "... (truncated) ...\n" + text[-max_chars:]
    return text


def _archived_file(directory: Path, name: str) -> Path | None:
    path = (directory / name).resolve()
    if path.is_relative_to(directory.resolve()) and path.is_file():
        return path
    return None


def _run_preflight(config_path: Path, profile: str | None = None) -> dict:
    from ..cli import machine_connections

    try:
        config, name, collection = resolve_project_config(load_mapping(config_path), config_path.parent, profile)
        with ExitStack() as stack:
            result = preflight(
                config,
                config_path.parent,
                probe_standard=True,
                config_path=config_path,
                connections=machine_connections(config, stack),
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
    return True, raw.decode("utf-8-sig"), sha256(raw).hexdigest()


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
                        "config_path": str(state.config_path),
                        "config_exists": state.config_path.is_file(),
                        "runs_root": str(state.runs_root),
                        "runs": state.discover_runs(),
                        "latest_job": state.latest_job(),
                    })
                    return

                if path == "/api/project-config":
                    exists, raw_yaml, revision = _config_snapshot(state.config_path)
                    config_error = None
                    try:
                        parsed_cfg = _parse_config(raw_yaml) if raw_yaml.strip() else {}
                    except (EvalError, yaml.YAMLError) as error:
                        parsed_cfg = {}
                        config_error = str(error)
                    tasks_dir = state.workspace / "tasks"
                    discovered_tasks = []
                    if isinstance(parsed_cfg, dict) and isinstance(parsed_cfg.get("tasks"), dict):
                        td = parsed_cfg["tasks"].get("directory")
                        if td:
                            tasks_dir = (state.config_path.parent / td).resolve()
                    if tasks_dir.is_dir():
                        for sub in sorted(tasks_dir.iterdir()):
                            if sub.is_dir() and (sub / "prompt.md").is_file():
                                discovered_tasks.append({
                                    "id": sub.name,
                                    "prompt_preview": (sub / "prompt.md").read_text(encoding="utf-8", errors="replace")[:400],
                                })
                    self._send_json({
                        "exists": exists,
                        "path": str(state.config_path),
                        "yaml": raw_yaml,
                        "config": parsed_cfg,
                        "revision": revision,
                        "config_error": config_error,
                        "discovered_tasks": discovered_tasks,
                    })
                    return

                if path == "/api/profiles":
                    cfg_path = software_config_path()
                    software, exists = load_software(cfg_path)
                    env_status = {key: bool(os.environ.get(key)) for key in ENV_KEY_NAMES}
                    self._send_json({
                        "path": str(cfg_path),
                        "exists": exists,
                        "default_profile": software.get("default_profile", "local-auto"),
                        "profiles": software.get("profiles", {}),
                        "env_keys": env_status,
                    })
                    return

                if path.startswith("/api/run/"):
                    job_id = unquote(path[len("/api/run/"):])
                    with state.jobs_lock:
                        job = state.jobs.get(job_id)
                    if not job:
                        self._send_json({"error": "Job not found"}, HTTPStatus.NOT_FOUND)
                        return
                    snapshot = job.snapshot(include_logs=True)
                    progress = _scan_trial_progress(job.run_dir)
                    self._send_json({**snapshot, "progress": progress})
                    return

                if path.startswith("/api/runs/"):
                    rest = path[len("/api/runs/"):]
                    if rest.endswith("/trial"):
                        run_id = unquote(rest[:-len("/trial")])
                        run_dir = state.resolve_run_dir(run_id)
                        task_id = query.get("task", [""])[0]
                        cand_id = query.get("candidate", [""])[0]
                        repeat = query.get("repeat", ["1"])[0]
                        slot_dir = (run_dir / "trials" / task_id / cand_id / str(repeat)).resolve()
                        if not slot_dir.is_relative_to(run_dir):
                            self._send_json({"error": "Invalid path"}, HTTPStatus.BAD_REQUEST)
                            return
                        attempt_dir = None
                        if slot_dir.is_dir():
                            attempts = sorted(
                                [d for d in slot_dir.iterdir() if d.is_dir() and d.name.startswith("attempt-")],
                                key=lambda p: p.name,
                            )
                            if attempts:
                                attempt_dir = attempts[-1]
                        manifest = load_manifest(run_dir) if (run_dir / "manifest.json").is_file() else None
                        prompt_name = f"tasks/{task_id}/prompt/prompt.md"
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
                            slot = known_slot(manifest, task_id, cand_id, int(repeat))
                            attempt = read_attempts(run_dir, manifest, slot)[-1]
                            judgment = attempt.record.get("judgment")
                            if judgment:
                                record = {**attempt.record, "verdict": attempt.verdict, "reason": judgment.get("reason")}
                        delivery_files = [{"path": f.relative_to(delivery).as_posix()} for f in sorted(delivery.rglob("*"))
                                          if f.is_file() and f.resolve().is_relative_to(delivery.resolve())] if delivery else []
                        self._send_json({
                            "task_id": task_id,
                            "candidate_id": cand_id,
                            "repeat": int(repeat),
                            "prompt": _read_text_safe(prompt_file) if prompt_file else None,
                            "record": record,
                            "verdict": judgment or (read_json(attempt_dir / "verdict.json") if attempt_dir and (attempt_dir / "verdict.json").is_file() else None),
                            "judgment": judgment,
                            "usage": (record or {}).get("usage") or (read_json(attempt_dir / "usage.json") if attempt_dir and (attempt_dir / "usage.json").is_file() else None),
                            "candidate_stdout": _read_text_safe(attempt_dir / "candidate.stdout.log") if attempt_dir else None,
                            "candidate_stderr": _read_text_safe(attempt_dir / "candidate.stderr.log") if attempt_dir else None,
                            "verifier_stdout": _read_text_safe(attempt_dir / "verifier.stdout.log") if attempt_dir else None,
                            "verifier_stderr": _read_text_safe(attempt_dir / "verifier.stderr.log") if attempt_dir else None,
                            "delivery_files": delivery_files,
                        })
                        return

                    run_id = unquote(rest)
                    run_dir = state.resolve_run_dir(run_id)
                    manifest = read_json(run_dir / "manifest.json") if (run_dir / "manifest.json").is_file() else None
                    report = read_json(run_dir / "report.json") if (run_dir / "report.json").is_file() else None
                    progress = _scan_trial_progress(run_dir)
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
            path = urlparse(self.path).path
            try:
                body = self._read_json_body()
                if path == "/api/project-config":
                    text, config = _config_draft(body)
                    revision = body.get("revision")
                    with state.config_lock:
                        if revision is not None and _config_snapshot(state.config_path)[2] != revision:
                            self._send_json({"error": "配置文件已从别处修改，请重新加载后再保存。"}, HTTPStatus.CONFLICT)
                            return
                        with _draft_file(state.config_path, text) as scratch:
                            check = _run_preflight(scratch)
                        current = _config_snapshot(state.config_path)
                        if revision is not None and current[2] != revision:
                            self._send_json({"error": "预检期间配置文件已从别处修改，请重新加载。"}, HTTPStatus.CONFLICT)
                            return
                        if check["ok"] and (not current[0] or current[1].replace("\r\n", "\n") != text.replace("\r\n", "\n")):
                            write_text(state.config_path, text)
                        _, saved_yaml, saved_revision = _config_snapshot(state.config_path)
                    self._send_json({
                        "saved": check["ok"], "path": str(state.config_path), "check": check,
                        "yaml": saved_yaml, "config": config, "revision": saved_revision,
                    })
                    return

                if path == "/api/profiles":
                    if "default_profile" in body:
                        name = use_profile(str(body["default_profile"]))
                    else:
                        name = load_software()[0]["default_profile"]
                    self._send_json({"saved": True, "default_profile": name})
                    return

                self.send_error(HTTPStatus.NOT_FOUND)
            except (EvalError, yaml.YAMLError, ValueError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            try:
                body = self._read_json_body()
                if path == "/api/project-config/draft":
                    text, config = _config_draft(body)
                    self._send_json({"yaml": text, "config": config})
                    return
                if path == "/api/project-config/check":
                    result = _run_preflight(state.config_path, body.get("profile"))
                    self._send_json(result)
                    return

                if path == "/api/run":
                    out_dir = Path(body["output_dir"]) if body.get("output_dir") else None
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
    server = ThreadingHTTPServer((host, port), make_handler(state))
    url = f"http://{host}:{server.server_port}/"
    print(f"CapEval Web UI running at {url}")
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
