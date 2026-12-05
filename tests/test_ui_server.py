from __future__ import annotations

import json
from http.server import ThreadingHTTPServer
from pathlib import Path
import threading
import time
from contextlib import contextmanager
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from urllib.parse import urlencode

import pytest

from cap_eval.cli import create_parser
from cap_eval.execution.trials import Slot, record_identity
from cap_eval.planning.templates import init_project
from cap_eval.storage import read_json, write_json
from cap_eval.ui.server import UIState, make_handler


def _req(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict | str]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    with urlopen(req, timeout=10) as resp:
        raw = resp.read().decode("utf-8")
        ctype = resp.headers.get("Content-Type", "")
        if "application/json" in ctype:
            return resp.status, json.loads(raw)
        return resp.status, raw


@contextmanager
def _ui_server(project: Path):
    state = UIState(project, project / "eval.yaml", project / "runs")
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        yield base
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_ui_end_to_end_flow(tmp_path: Path) -> None:
    project = tmp_path / "demo"
    init_project(project, template="script")
    with _ui_server(project) as base:
        code, html = _req(f"{base}/")
        assert code == 200 and "CapEval" in html

        code, js = _req(f"{base}/static/app.js")
        assert code == 200 and "startEvaluationRun" in js

        code, ws = _req(f"{base}/api/workspace")
        assert code == 200 and ws["config_exists"] is True

        code, cfg = _req(f"{base}/api/project-config")
        assert code == 200 and len(cfg["discovered_tasks"]) >= 1

        code, chk = _req(f"{base}/api/project-config/check", method="POST", payload={})
        assert code == 200 and chk["ok"] is True

        code, put_res = _req(
            f"{base}/api/project-config",
            method="PUT",
            payload={"config": {**cfg["config"], "repeats": 1}},
        )
        assert code == 200 and put_res["saved"] is True and put_res["check"]["ok"] is True

        code, started = _req(f"{base}/api/run", method="POST", payload={})
        assert code == 200 and started["job_id"]

        job_data = None
        for _ in range(40):
            _, job_data = _req(f"{base}/api/run/{started['job_id']}")
            if job_data["status"] != "running":
                break
            time.sleep(0.25)
        assert job_data is not None and job_data["status"] == "done"
        assert job_data["progress"]["has_report"] is True

        _, run_detail = _req(f"{base}/api/runs/{started['run_id']}")
        assert run_detail["report"] is not None
        assert len(run_detail["report"]["matrix"]) >= 1

        first_task = run_detail["report"]["matrix"][0]["task_id"]
        first_cand = run_detail["report"]["candidates"][0]["id"]
        _, trial = _req(f"{base}/api/runs/{started['run_id']}/trial?task={first_task}&candidate={first_cand}&repeat=1")
        assert trial["record"] is not None and trial["record"]["verdict"] in ("pass", "fail")

def test_ui_checks_draft_before_writing_and_detects_external_changes(tmp_path: Path) -> None:
    project = tmp_path / "demo"
    init_project(project, template="script")
    path = project / "eval.yaml"
    original = path.read_bytes()
    with _ui_server(project) as base:
        _, current = _req(f"{base}/api/project-config")
        draft = {
            **current["config"], "repeats": 2,
            "candidates": [{**current["config"]["candidates"][0], "env": {"TEST_ARG": "has spaces"},
                            "command": ["{python}", "./workflow.py", "one argument"]}],
        }
        _, normalized = _req(f"{base}/api/project-config/draft", "POST", {"config": draft})
        _, roundtrip = _req(f"{base}/api/project-config/draft", "POST", {"yaml": normalized["yaml"]})
        assert roundtrip["config"] == draft
        assert path.read_bytes() == original

        invalid = {**current["config"], "tasks": {"directory": "./missing"}}
        _, rejected = _req(f"{base}/api/project-config", "PUT", {"config": invalid})
        assert not rejected["check"]["ok"]
        assert rejected["saved"] is False
        assert path.read_bytes() == original

        path.write_bytes(original + b"\n# Changed outside the browser\n")
        with pytest.raises(HTTPError) as conflict:
            _req(f"{base}/api/project-config", "PUT", {
                "yaml": current["yaml"], "revision": current["revision"],
            })
        assert conflict.value.code == 409
        assert path.read_bytes().endswith(b"# Changed outside the browser\n")


def _finished_job(base, job_id):
    for _ in range(60):
        _, job = _req(f"{base}/api/run/{job_id}")
        if job["status"] != "running":
            return job
        time.sleep(0.1)
    pytest.fail("UI run did not finish")


def test_ui_restores_job_and_distinguishes_missing_valid_judgments(tmp_path: Path) -> None:
    project = tmp_path / "demo"
    init_project(project, template="script")
    (project / "verify.py").write_text("print('no verdict')\n", encoding="utf-8")
    with _ui_server(project) as base:
        _, started = _req(f"{base}/api/run", "POST", {})
        _, workspace = _req(f"{base}/api/workspace")
        assert workspace["latest_job"]["job_id"] == started["job_id"]
        job = _finished_job(base, started["job_id"])
        assert job["exit_code"] == 2 and job["status"] == "error"
        assert job["progress"]["has_report"]


def test_ui_reads_historical_judgments_and_archived_evidence(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "demo"
    init_project(project, template="script")
    monkeypatch.setenv("CAP_EVAL_CONFIG", str(tmp_path / "profiles.yaml"))
    task = project / "tasks" / "count-words"
    (task / "actual.md").write_text("The original archived prompt.", encoding="utf-8")
    (task / "task.yaml").write_text("prompt: tasks/count-words/actual.md\n", encoding="utf-8")
    workflow = project / "workflow.py"
    workflow.write_text(workflow.read_text(encoding="utf-8") +
                        "\nfrom pathlib import Path\n"
                        "for n in range(25):\n"
                        "    Path(f'extra-{n:02d}.txt').write_text(f'artifact {n}', encoding='utf-8')\n", encoding="utf-8")
    with _ui_server(project) as base:
        _, profiles = _req(f"{base}/api/profiles")
        assert profiles["default_profile"] in profiles["profiles"]
        assert profiles["exists"] is False
        _, started = _req(f"{base}/api/run", "POST", {})
        job = _finished_job(base, started["job_id"])
        assert job["status"] == "done"
        run = f"{base}/api/runs/{job['run_id']}"
        trial = f"{run}/trial?task=count-words&candidate=workflow&repeat=1"
        run_dir = Path(job["run_dir"])
        attempt, = run_dir.glob("trials/count-words/workflow/1/attempt-*")
        record = read_json(attempt / "record.json")
        write_json(attempt / "record.json", {**record, "verdict": "pending"})
        _, pending = _req(trial)
        assert pending["record"]["verdict"] == "pending" and "can_judge" not in pending
        assert pending["prompt"] == "The original archived prompt."
        files = {file["path"] for file in pending["delivery_files"]}
        assert {f"extra-{n:02d}.txt" for n in range(25)} <= files
        _, preview = _req(f"{trial}&" + urlencode({"file": "extra-24.txt"}))
        assert preview["preview"] == "artifact 24"
        with pytest.raises(HTTPError) as removed:
            _req(f"{run}/judge", "POST", {})
        assert removed.value.code == 404
        manifest = read_json(run_dir / "manifest.json")
        identity = record_identity(manifest, Slot("count-words", "workflow", 1), 1)
        write_json(attempt / "judgment.json", {**identity, "verdict": "pass", "source": "manual",
                                               "reason": "An archived manual result", "evidence": []})
        _, decided = _req(trial)
        assert decided["record"]["verdict"] == "pass"
        assert decided["judgment"]["reason"] == "An archived manual result"


def test_cli_ui_subcommand_parses() -> None:
    parser = create_parser()
    args = parser.parse_args(["ui", ".", "--port", "9001", "--no-browser"])
    assert args.command == "ui"
    assert args.port == 9001
    assert args.no_browser is True
