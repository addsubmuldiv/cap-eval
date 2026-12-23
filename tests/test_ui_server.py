from __future__ import annotations

import json
import os
from http.server import ThreadingHTTPServer
from pathlib import Path
import threading
import time
from contextlib import contextmanager
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit

import pytest

from cap_eval.cli import create_parser
from cap_eval.execution.trials import Slot, record_identity
from cap_eval.planning.profiles import load_software
from cap_eval.planning.templates import init_project
from cap_eval.storage import read_json, write_json
from cap_eval.ui import config_assistant
from cap_eval.ui.server import UIState, make_handler


def _req(url: str, method: str = "GET", payload: dict | None = None,
         *, origin: str | None = "same-origin") -> tuple[int, dict | str]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    if origin == "same-origin":
        origin = f"http://{urlsplit(url).netloc}" if method in ("PUT", "POST") else None
    if origin is not None:
        headers["Origin"] = origin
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
        assert code == 200 and ws["config_exists"] is True and ws["can_edit"] is True

        code, cfg = _req(f"{base}/api/project-config")
        assert code == 200 and len(cfg["task_editor"]["tasks"]) >= 1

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
        assert trial["timing"]["candidate_seconds"] >= 0
        assert trial["timing"]["verifier_seconds"] >= 0
        route = f"{base}/api/runs/{started['run_id']}/trial?task={first_task}&candidate={first_cand}"
        with pytest.raises(HTTPError) as invalid:
            _req(f"{route}&repeat=x")
        assert invalid.value.code == 400
        with pytest.raises(HTTPError) as missing:
            _req(f"{route}&repeat=999")
        assert missing.value.code == 404


def test_archive_reads_require_a_local_or_bound_host_and_compatible_origin(tmp_path):
    with _ui_server(tmp_path) as base:
        for header in [{"Host": f"unrelated.invalid:{urlsplit(base).port}"},
                       {"Origin": "https://unrelated.invalid"}]:
            with pytest.raises(HTTPError) as error:
                urlopen(Request(f"{base}/api/project-config", headers=header), timeout=5)
            assert error.value.code == 403
        assert _req(f"{base}/api/workspace")[0] == 200


def test_unrecorded_archive_attempt_is_interrupted_without_a_writer(tmp_path):
    from cap_eval.storage import run_lock
    from cap_eval.ui.server import _scan_trial_progress

    write_json(tmp_path / "manifest.json", {"tasks": [{"id": "one"}], "candidates": [{"id": "test"}], "repeats": 1})
    (tmp_path / "trials" / "one" / "test" / "1" / "attempt-0001").mkdir(parents=True)
    with run_lock(tmp_path):
        assert _scan_trial_progress(tmp_path)["counts"]["running"] == 1
    assert _scan_trial_progress(tmp_path)["counts"]["interrupted"] == 1


def test_run_and_configuration_actions_require_local_origin(tmp_path):
    project = tmp_path / "demo"
    init_project(project, template="script")
    original = (project / "eval.yaml").read_bytes()
    with _ui_server(project) as base:
        for method, route in [("POST", "/api/run"), ("PUT", "/api/project-config"), ("PUT", "/api/profiles")]:
            for origin in (None, "https://example.invalid"):
                with pytest.raises(HTTPError) as rejected:
                    _req(base + route, method, {}, origin=origin)
                assert rejected.value.code == 403
        assert _req(base + "/api/workspace")[1]["latest_job"] is None
    assert (project / "eval.yaml").read_bytes() == original


def test_resource_wait_timeout_is_visible_without_a_verdict(tmp_path):
    from cap_eval.ui.server import _scan_trial_progress

    write_json(tmp_path / "manifest.json", {"tasks": [{"id": "t"}], "candidates": [{"id": "c"}], "repeats": 1})
    write_json(tmp_path / "resource-wait.json", {"blocked": [
        {"task": "t", "candidate": "c", "repeat": 1, "cards": 8, "reason": "Wait deadline expired."},
    ]})
    progress = _scan_trial_progress(tmp_path)
    assert progress["trials"][0]["status"] == "resource_timeout"
    assert progress["trials"][0]["verdict"] is None
    assert progress["counts"]["fail"] == 0
    assert _scan_trial_progress(tmp_path, running=True)["trials"][0]["status"] == "queued"


def test_archive_report_status_handles_a_read_only_or_missing_lock(tmp_path):
    import stat

    run = tmp_path / "runs" / "archived"
    run.mkdir(parents=True)
    write_json(run / "report.json", {"matrix": [], "task_count": 0})
    write_json(run / "report-agent-status.json", {"state": "running"})
    (run / "report-standard.md").write_text("# Standard report", encoding="utf-8")
    lock = run / ".lock"
    with _ui_server(tmp_path) as base:
        endpoint = base + "/api/runs/archived"
        assert _req(endpoint + "/report-status")[1]["state"] == "fallback"
        assert not lock.exists()

        lock.write_bytes(b"\0")
        lock.chmod(stat.S_IREAD)
        try:
            _, archive = _req(endpoint)
            assert archive["report"]["task_count"] == 0
            if os.name == "nt":
                assert archive["progress"]["report_agent"]["state"] == "unknown"
            assert "Standard report" in _req(endpoint + "/standard-report")[1]["html"]
        finally:
            lock.chmod(stat.S_IREAD | stat.S_IWRITE)


def test_archive_detail_returns_all_metric_columns_in_markdown_order(tmp_path):
    run = tmp_path / "runs" / "custom"
    run.mkdir(parents=True)
    keys = [f"metric_{i}" for i in range(6)]
    layout = {"metric_order": keys + ["before", "after"], "metric_display": {"after": {"unit": "s"}},
              "report_columns": [{"pair": ["before", "after"], "label": "耗时变化", "format": ".2f"}]}
    report = {"metric_layouts": {"train": layout}, "matrix": [
        {"task_id": "train", "results": {"raw": {"metrics": {"after": 1.5, keys[-1]: 0}}}},
    ]}
    write_json(run / "report.json", report)
    with _ui_server(tmp_path) as base:
        _, detail = _req(base + "/api/runs/custom")
    assert detail["report"]["metric_columns"] == ["耗时变化", *keys]
    cells = detail["report"]["matrix"][0]["results"]["raw"]["metric_cells"]
    assert cells["耗时变化"] == "— → 1.50s"
    assert cells[keys[0]] == "—" and cells[keys[-1]] == "0"
    assert read_json(run / "report.json") == report


def test_ui_discovers_inherited_multinode_and_allows_a_single_node_override(tmp_path):
    task = tmp_path / "tasks" / "model-adapt"
    task.mkdir(parents=True)
    (task / "prompt.md").write_text("Adapt the checkpoint", encoding="utf-8")
    (task / "task.yaml").write_text(
        "distributed: {nodes: 2, devices_per_node: 1, accelerator: simulated}\n", encoding="utf-8"
    )
    config = {"tasks": {"directory": "./tasks", "entries": {"model-adapt": {"distributed": None}}}}
    with _ui_server(tmp_path) as base:
        code, result = _req(f"{base}/api/project-config/tasks", "POST", {"config": config})
    assert code == 200 and result["editable"]
    assert result["tasks"] == [{"id": "model-adapt", "inherited_distributed": {
        "nodes": 2, "devices_per_node": 1, "accelerator": "simulated",
    }}]
    assert not (tmp_path / "eval.yaml").exists()


def test_ui_can_save_without_preflight_but_a_failed_run_still_stops_before_trials(tmp_path, monkeypatch):
    from cap_eval.ui import server

    project = tmp_path / "demo"
    init_project(project, template="script")
    monkeypatch.setattr(server, "_run_preflight", lambda *_: pytest.fail("Saving alone must not run preflight"))
    with _ui_server(project) as base:
        endpoint = f"{base}/api/project-config"
        initial = _req(endpoint)[1]
        draft = {**initial["config"], "tasks": {"directory": "./missing-tasks"}}
        _, result = _req(endpoint, "PUT", {"config": draft, "revision": initial["revision"], "preflight": False})
        assert result["saved"] and result["check"] is None
        assert _req(endpoint)[1]["config"]["tasks"] == draft["tasks"]
        _, run = _req(f"{base}/api/run", "POST", {"revision": result["revision"]})
        job = _finished_job(base, run["job_id"])
        assert job["status"] == "error"
        assert "missing-tasks" in "\n".join(job["logs"])
        assert not (Path(run["run_dir"]) / "manifest.json").exists()


def test_trial_log_tail_keeps_utf8_characters_and_only_reads_a_bounded_suffix(tmp_path):
    from cap_eval.ui.server import _read_file_tail, _read_text_safe

    log = tmp_path / "distributed.log"
    log.write_bytes(("旧记录\n" * 100_000 + "验收结果😀\r\n").encode("utf-8"))
    tail, truncated = _read_file_tail(log, 16)
    assert truncated and len(tail) == 16
    assert _read_text_safe(log, max_chars=6) == "... (truncated) ...\n验收结果😀\n"


def test_ui_saves_multinode_as_a_profile_form_field(tmp_path, monkeypatch):
    monkeypatch.setenv("CAP_EVAL_CONFIG", str(tmp_path / "profiles.yaml"))
    pool = {"backend": "local-docker", "worker_image": "training:cpu", "workers": ["sim-a", "sim-b"]}
    with _ui_server(tmp_path) as base:
        _, initial = _req(f"{base}/api/profiles")
        _, saved = _req(f"{base}/api/profiles/simulation", "PUT", {
            "create": True, "revision": initial["revision"], "extras_yaml": "cache_policy: trial_prefix\n",
            "fields": {"runtime": "docker", "image": "agent:local", "multinode": pool},
        })
    assert saved["profiles"]["simulation"]["multinode"] == pool
    assert "multinode" not in saved["profile_extras"]["simulation"]
    assert "cache_policy" in saved["profile_extras"]["simulation"]


def test_ui_saves_ssh_training_nodes_ports_and_mounts(tmp_path, monkeypatch):
    monkeypatch.setenv("CAP_EVAL_CONFIG", str(tmp_path / "profiles.yaml"))
    pool = {"backend": "ssh-docker", "worker_image": "training:gpu", "rendezvous_port": 29500,
            "workers": [{"ssh": "ssh://trainer-a", "train_address": "10.10.0.11"},
                        {"ssh": "ssh://trainer-b", "train_address": "10.10.0.12"}],
            "mounts": [{"source": "/shared/models", "target": "/models", "readonly": True}]}
    with _ui_server(tmp_path) as base:
        _, initial = _req(f"{base}/api/profiles")
        _, saved = _req(f"{base}/api/profiles/ssh-training", "PUT", {
            "create": True, "revision": initial["revision"], "extras_yaml": "",
            "fields": {"runtime": "docker", "image": "agent:local", "multinode": pool},
        })
    assert saved["profiles"]["ssh-training"]["multinode"] == pool


def test_worker_passwords_are_local_and_saved_outside_profiles(tmp_path, monkeypatch):
    monkeypatch.setenv("CAP_EVAL_CONFIG", str(tmp_path / "profiles.yaml"))
    monkeypatch.setenv("CAP_EVAL_SECRETS_DIR", str(tmp_path / "secrets"))
    workers = [{"ssh": f"ssh://tester@10.10.0.{i}", "train_address": f"10.10.0.{i}"} for i in (1, 2)]
    passwords = {row["ssh"]: f" secret-test-marker-{i} " for i, row in enumerate(workers)}
    (tmp_path / "eval.yaml").write_text("profile: password-training\n", encoding="utf-8")
    with _ui_server(tmp_path) as base:
        _, initial = _req(f"{base}/api/profiles")
        endpoint = f"{base}/api/profiles/password-training"
        pool = {"backend": "ssh-docker", "worker_image": "training:cpu", "workers": workers}
        body = {"create": True, "revision": initial["revision"], "extras_yaml": "", "ssh_passwords": passwords,
                "fields": {"runtime": "docker", "image": "agent:local", "multinode": pool}}
        with pytest.raises(HTTPError) as remote:
            _req(endpoint, "PUT", body, origin="http://foreign.example")
        assert remote.value.code == 403 and not (tmp_path / "secrets").exists()
        _, saved = _req(endpoint, "PUT", body, origin=base)
        assert "secret-test-marker" not in json.dumps(saved)
        assert "secret-test-marker" not in (tmp_path / "profiles.yaml").read_text(encoding="utf-8")
        profile = saved["profiles"]["password-training"]
        from cap_eval.sandbox.worker_ssh import SavedWorkerSSH, password_path
        for row in profile["multinode"]["workers"]:
            options = SavedWorkerSSH(row).host.ssh_options()
            assert "-F" not in options and "-p" not in options
            path = password_path(row["ssh"], row["ssh_credential_ref"])
            assert path.read_text(encoding="utf-8") == passwords[row["ssh"]]
        _, updated = _req(endpoint, "PUT", {"create": False, "revision": saved["revision"],
                         "extras_yaml": "", "fields": profile}, origin=base)
        assert updated["profiles"]["password-training"] == profile
        for path in ("/api/run", "/api/project-config/check"):
            with pytest.raises(HTTPError) as rejected:
                _req(base + path, "POST", {}, origin="http://foreign.example")
            assert rejected.value.code == 403
    assert not (tmp_path / "runs").exists()


def test_ui_renders_the_standard_report_as_safe_inline_html(tmp_path):
    archive = tmp_path / "runs" / "completed"
    archive.mkdir(parents=True)
    write_json(archive / "report.json", {})
    (archive / "report-latest.md").write_text("# Standard report\n\n| Task | Result |\n|---|---|\n| Census | PASS |\n\n<script>alert(1)</script>",
                                              encoding="utf-8")
    with _ui_server(tmp_path) as base:
        _, report = _req(f"{base}/api/runs/completed/standard-report")
        _, original = _req(f"{base}/api/runs/completed/markdown")
    assert "<h1>Standard report</h1>" in report["html"]
    assert "<td>Census</td>" in report["html"] and "<script>" not in report["html"]
    assert original.startswith("# Standard report")

def test_ui_renders_completed_ai_markdown_from_the_selected_archive(tmp_path: Path) -> None:
    run = tmp_path / "runs" / "example"
    run.mkdir(parents=True)
    status = run / "report-agent-status.json"
    standard = "# 标准报告\n"
    (run / "report-latest.md").write_bytes(standard.encode("utf-8"))
    (run / "report-2.md").write_text(
        "## AI 报告摘要\n\n- 候选通过验收。\n\n| 候选 | 结果 |\n| --- | --- |\n| Agent | PASS |\n\n"
        "```text\nexample\n```\n\n<script>test()</script>\n\n"
        "[不安全的链接](javascript:alert%281%29) ![外链图片](https://example.com/image.png)\n",
        encoding="utf-8",
    )
    with _ui_server(tmp_path) as base:
        url = f"{base}/api/runs/example"
        for state in ("running", "fallback"):
            write_json(status, {"state": state, "markdown": "report-2.md"})
            with pytest.raises(HTTPError) as error:
                _req(f"{url}/ai-report")
            assert error.value.code == 404

        write_json(status, {"state": "done", "markdown": "report-2.md"})
        _, preview = _req(f"{url}/ai-report")
        html = preview["html"]
        assert "<h2>AI 报告摘要</h2>" in html
        assert "<li>候选通过验收。</li>" in html
        assert "<table>" in html and "<td>PASS</td>" in html
        assert '<pre><code class="language-text">' in html
        assert "&lt;script&gt;" in html and "<script>" not in html
        assert "<img" not in html and 'href="javascript:' not in html
        assert _req(f"{url}/markdown")[1] == standard

        write_json(status, {"state": "done", "markdown": "../../report-2.md"})
        with pytest.raises(HTTPError) as error:
            _req(f"{url}/ai-report")
        assert error.value.code == 404


def test_config_assistant_reviews_unsaved_draft_and_preflights_without_saving(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "demo"
    init_project(project, template="script")
    monkeypatch.setenv("CAP_EVAL_CONFIG", str(tmp_path / "profiles.yaml"))
    source = project / "eval.yaml"
    original = source.read_bytes()
    calls = []

    artifact = project / "workflow-assets"
    artifact.mkdir()
    (artifact / "plugin.yaml").touch()
    (project / "discover_contract.py").write_text(
        'from os import environ\n'
        'from pathlib import Path\n'
        'artifact = Path(environ["CAP_EVAL_ARTIFACT"])\n'
        'plugin = artifact / "plugin.yaml"\n'
        'raise RuntimeError("source-only-fixture-value")\n',
        encoding="utf-8",
    )

    def generate(prompt, schema):
        calls.append(prompt)
        assert "cap-eval-config Skill" in prompt and "任务" in prompt
        assert "未保存的候选" in prompt and "workflow.py" in prompt
        context = json.loads(prompt.rsplit("\n", 1)[-1])
        contracts = context["python_contracts"]
        assert contracts["discover_contract.py"]["artifact_directories"] == ["workflow-assets"]
        assert contracts["verify.py"]["writes_verdict_json"] is True
        assert "source-only-fixture-value" not in prompt
        assert "private-fixture-key" not in prompt
        assert "edits" in schema["properties"]
        return {"edits": [{"path": "/repeats", "operation": "set", "value_json": "2"}], "questions": []}

    monkeypatch.setattr(config_assistant, "generate_windows_config", generate)
    with _ui_server(project) as base:
        _, saved = _req(f"{base}/api/project-config")
        config = saved["config"]
        config["candidates"][0]["artifact_ref"] = "未保存的候选"
        payload = {"config": config, "request": "这个任务运行两轮"}
        url = f"{base}/api/project-config/assist"
        with pytest.raises(HTTPError) as remote:
            _req(url, "POST", payload, origin="https://example.com")
        assert remote.value.code == 403
        assert not calls

        _, draft = _req(url, "POST", payload, origin=base)
        assert draft["check"]["ok"]
        assert draft["config"] == {**config, "repeats": 2}
        previous_repeats = str(config["repeats"]) if "repeats" in config else None
        assert draft["changes"] == [{"field": "repeats", "before": previous_repeats, "after": "2"}]
        assert "repeats: 2" in draft["yaml"]

        payload["config"]["candidates"][0]["environment"] = {"OPENAI_API_KEY": "private-fixture-key"}
        def propose_profile(prompt, schema):
            assert "private-fixture-key" not in prompt
            return {"edits": [{"path": "/profile", "operation": "set", "value_json": '"other"'}], "questions": []}

        monkeypatch.setattr(config_assistant, "generate_windows_config", propose_profile)
        with pytest.raises(HTTPError) as blocked:
            _req(url, "POST", payload, origin=base)
        assert blocked.value.code == 400

        _, workspace = _req(f"{base}/api/workspace")
        assert workspace["latest_job"] is None
    assert source.read_bytes() == original
    assert not list(project.glob(".cap-eval-draft-*.yaml"))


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


def test_ui_streams_trial_output_and_prevents_duplicate_runs(tmp_path: Path) -> None:
    project = tmp_path / "demo"
    init_project(project, template="script")
    release = tmp_path / "release"
    workflow = project / "workflow.py"
    workflow.write_text(
        workflow.read_text(encoding="utf-8")
        + "\nimport time\n"
        + "print('candidate live output')\n"
        + "print('{\"type\":\"item.started\",\"item\":{\"type\":\"command_execution\",\"command\":\"hidden command\"}}')\n"
        + "print('{\"type\":\"item.started\",\"item\":{\"type\":\"command_execution\",\"command\":\"python -m pytest tests/test_report.py\"}}')\n"
        + "print('{\"type\":\"item.completed\",\"item\":{\"type\":\"command_execution\",\"command\":\"python -m pytest tests/test_report.py\",\"exit_code\":0}}')\n"
        + "print('{\"type\":\"item.completed\",\"item\":{\"type\":\"file_change\",\"changes\":[{\"path\":\"/workspace/cap_eval/report.py\",\"kind\":\"update\"}]}}')\n"
        + f"for _ in range(150):\n    if Path({str(release)!r}).exists():\n        break\n    time.sleep(0.1)\n",
        encoding="utf-8",
    )
    with _ui_server(project) as base:
        _, started = _req(f"{base}/api/run", "POST", {})
        job_url = f"{base}/api/run/{started['job_id']}"
        try:
            with pytest.raises(HTTPError) as conflict:
                _req(f"{base}/api/run", "POST", {"profile": "other"})
            assert conflict.value.code == 409
            payload = json.load(conflict.value)
            assert "已有评测正在运行" in payload["error"]
            assert payload["active_job"]["job_id"] == started["job_id"]
            assert _req(f"{base}/api/workspace")[1]["latest_job"]["job_id"] == started["job_id"]
            for _ in range(80):
                _, job = _req(job_url)
                progress = job["progress"]
                lines = [line for log in progress.get("trial_logs", []) for line in log["lines"]]
                if "candidate live output" in lines and "已更新文件 · cap_eval/report.py" in lines:
                    break
                time.sleep(0.1)
            else:
                pytest.fail("candidate output did not reach the API while running")
            assert "hidden command" not in "\n".join(lines)
            assert "正在运行测试 · tests/test_report.py" in lines
            assert "测试命令通过 · tests/test_report.py" in lines
            assert progress["trial_logs_updated_at"]
            trial = next(t for t in progress["trials"] if t["candidate_id"] == "workflow" and t["status"] == "running")
            attempt = Path(job["run_dir"]) / "trials" / trial["task_id"] / "workflow" / str(trial["repeat"]) / "attempt-0001"
            ledger = attempt / "model-requests.jsonl"
            ledger.write_text(
                '{"request":1,"model":"fixture-model","http_status":200,"complete":true,"duration_seconds":1.25,'
                '"provider_request_id":"private-id"}\n'
                '{"request":2,"model":"fixture-model","http_status":200,"complete":true,"duration_seconds":2}\n'
                '{"request":3,"http_status":429,"duration_seconds":3}\n'
                '{"request":4,"model":"unfinished',
                encoding="utf-8",
            )
            _, updated = _req(job_url)
            assert updated["status"] == "running"
            assert updated["progress"]["trial_logs_updated_at"] >= progress["trial_logs_updated_at"]
            model_log = next(log for log in updated["progress"]["trial_logs"] if log["label"].endswith("候选模型请求"))
            assert model_log["lines"] == [
                "模型连接正常 · fixture-model · 最近成功响应 #2",
                "模型请求 #3 · 服务限流（HTTP 429）",
            ]
        finally:
            release.touch()
        assert _finished_job(base, started["job_id"])["status"] == "done"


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
        _, live = _req(f"{base}/api/run/{job['job_id']}")
        workflow = next(slot for slot in live["progress"]["trials"] if slot["candidate_id"] == "workflow")
        assert (workflow["verdict"], workflow["reason"]) == ("pass", "An archived manual result")

        later_attempt = attempt.with_name("attempt-0002")
        later_attempt.mkdir()
        write_json(later_attempt / "record.json", {**record, **record_identity(manifest, Slot("count-words", "workflow", 1), 2),
                                                   "verdict": "fail"})
        _, latest = _req(trial)
        assert latest["record"]["verdict"] == "fail"
        _, cited = _req(f"{trial}&attempt={attempt.name}")
        assert cited["record"]["verdict"] == "pass"
        assert cited["judgment"]["reason"] == "An archived manual result"


def test_ui_creates_and_edits_profiles_without_changing_default(tmp_path, monkeypatch) -> None:
    profile_path = tmp_path / "profiles.yaml"
    monkeypatch.setenv("CAP_EVAL_CONFIG", str(profile_path))
    with _ui_server(tmp_path) as base:
        _, initial = _req(f"{base}/api/profiles")
        endpoint = f"{base}/api/profiles/team-docker"
        draft = {
            "create": True, "revision": initial["revision"],
            "fields": {"runtime": "docker", "image": "cap-eval:dev", "machines": ["local", "ssh://eval-host"],
                       "harness": "codex", "credential_mode": "api", "defaults": {"cards": 1}},
            "extras_yaml": "reviewer: {model: review-model}\ncache_policy: trial_prefix\n",
        }
        with pytest.raises(HTTPError) as invalid:
            _req(endpoint, "PUT", {**draft, "fields": {**draft["fields"], "image": ""}})
        assert invalid.value.code == 400 and not profile_path.exists()

        _, created = _req(endpoint, "PUT", draft)
        assert created["default_profile"] == initial["default_profile"]
        assert created["profiles"]["local-codex"] == initial["profiles"]["local-codex"]
        assert created["profiles"]["team-docker"]["reviewer"] == {"model": "review-model"}
        assert created["profiles"]["team-docker"]["machines"] == ["local", "ssh://eval-host"]

        update = {**draft, "create": False, "revision": created["revision"],
                  "fields": {**draft["fields"], "model": "project-model", "defaults": {"cards": 2}},
                  "extras_yaml": created["profile_extras"]["team-docker"]}
        _, updated = _req(endpoint, "PUT", update)
        config, exists = load_software()
        assert exists and config["profiles"] == updated["profiles"]
        assert config["profiles"]["team-docker"] == {
            **update["fields"], "reviewer": {"model": "review-model"}, "cache_policy": "trial_prefix",
        }
        original = profile_path.read_bytes()
        with pytest.raises(HTTPError) as stale:
            _req(endpoint, "PUT", update)
        assert stale.value.code == 409
        with pytest.raises(HTTPError) as duplicate:
            _req(endpoint, "PUT", {**update, "revision": updated["revision"], "create": True})
        assert duplicate.value.code == 409 and profile_path.read_bytes() == original


def test_ui_saves_openai_key_for_checks_without_returning_it(tmp_path, monkeypatch) -> None:
    from cap_eval.ui import server

    profile_path = tmp_path / "profiles.yaml"
    secret_dir = tmp_path / "credentials"
    key_file = secret_dir / "openai-api-key"
    key = "fixture-openai-credential"
    monkeypatch.setenv("CAP_EVAL_CONFIG", str(profile_path))
    monkeypatch.setenv("CAP_EVAL_SECRETS_DIR", str(secret_dir))
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setattr(server, "_run_preflight", lambda *_: {"ok": bool(os.environ.get("OPENAI_API_KEY"))})
    with _ui_server(tmp_path) as base:
        endpoint = f"{base}/api/credentials/openai"
        for origin in (None, "https://other.example"):
            with pytest.raises(HTTPError) as denied:
                _req(endpoint, "POST", {"key": key}, origin=origin)
            assert denied.value.code == 403
        assert _req(f"{base}/api/project-config/check", "POST", {}) == (200, {"ok": False})
        assert not key_file.exists()

        assert _req(endpoint, "POST", {"key": key}, origin=base) == (200, {"configured": True, "source": "saved"})
        assert key_file.read_text(encoding="ascii") == key
        if os.name == "posix":
            assert key_file.stat().st_mode & 0o077 == 0
        _, profiles = _req(f"{base}/api/profiles")
        assert profiles["env_keys"]["OPENAI_API_KEY"] is True
        assert key not in json.dumps(profiles)
        assert not profile_path.exists()
        assert _req(f"{base}/api/project-config/check", "POST", {}) == (200, {"ok": True})

        invalid_key = "fixture-invalid\ncredential"
        with pytest.raises(HTTPError) as invalid:
            _req(endpoint, "POST", {"key": invalid_key}, origin=base)
        assert invalid.value.code == 400
        assert "fixture-invalid" not in invalid.value.read().decode("utf-8")
        assert key_file.read_text(encoding="ascii") == key


def test_ui_key_save_keeps_explicit_environment_key_active(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CAP_EVAL_SECRETS_DIR", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "explicit-fixture")
    with _ui_server(tmp_path) as base:
        result = _req(f"{base}/api/credentials/openai", "POST", {"key": "saved-fixture"}, origin=base)
        assert result == (200, {"configured": True, "source": "environment"})
    assert (tmp_path / "openai-api-key").read_text(encoding="ascii") == "saved-fixture"
    assert os.environ["OPENAI_API_KEY"] == "explicit-fixture"


def test_ui_server_starts_with_explicit_key_even_if_a_key_was_saved(tmp_path, monkeypatch):
    from cap_eval.ui import server

    monkeypatch.setenv("CAP_EVAL_SECRETS_DIR", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "explicit-fixture")
    (tmp_path / "openai-api-key").write_text("saved-fixture", encoding="ascii")
    observed = []

    class TestServer:
        server_port = 18765
        server_address = ("127.0.0.1", 18765)

        def __init__(self, *_):
            pass

        def serve_forever(self):
            observed.append(os.environ.get("OPENAI_API_KEY"))

        def server_close(self):
            pass

    monkeypatch.setattr(server, "UIHTTPServer", TestServer)
    server.serve_ui(tmp_path, open_browser=False)
    assert observed == ["explicit-fixture"]


def test_ui_lists_local_codex_models_and_exposes_retryable_errors(tmp_path, monkeypatch) -> None:
    from cap_eval.storage import EvalError
    from cap_eval.ui import server

    models = [{"id": "codex-test", "name": "Codex Test"}]
    monkeypatch.setattr(server, "codex_models", lambda workspace: models if workspace == tmp_path else [])
    with _ui_server(tmp_path) as base:
        endpoint = f"{base}/api/model-catalog/codex"
        assert _req(endpoint, "POST") == (200, {"models": models})

        def unavailable(workspace):
            raise EvalError("Codex model catalog timed out")

        monkeypatch.setattr(server, "codex_models", unavailable)
        with pytest.raises(HTTPError) as unavailable_response:
            _req(endpoint, "POST")
        assert unavailable_response.value.code == 503
        assert json.load(unavailable_response.value)["error"] == "Codex model catalog timed out"


def test_cli_ui_subcommand_parses() -> None:
    parser = create_parser()
    args = parser.parse_args(["ui", ".", "--port", "9001", "--no-browser"])
    assert args.command == "ui"
    assert args.port == 9001
    assert args.no_browser is True


def test_invalid_encoding_and_web_run_output_boundary(tmp_path):
    config = tmp_path / "eval.yaml"
    config.write_bytes(b"invalid: \xff")
    with _ui_server(tmp_path) as base:
        with pytest.raises(HTTPError) as invalid:
            _req(base + "/api/project-config")
        assert invalid.value.code == 422 and "UTF-8" in invalid.value.read().decode()
        with pytest.raises(HTTPError) as outside:
            _req(base + "/api/run", "POST", {"output_dir": str(tmp_path / "outside")})
        assert outside.value.code == 400
        assert not (tmp_path / "outside").exists()
        assert config.read_bytes() == b"invalid: \xff"


def test_report_retry_returns_before_generation_and_reuses_inflight_job(tmp_path, monkeypatch):
    from cap_eval.storage import run_lock
    from cap_eval.ui import server

    run = tmp_path / "runs" / "archived"
    run.mkdir(parents=True)
    write_json(run / "report.json", {})
    write_json(run / "report-agent-status.json", {"state": "running"})
    finish = threading.Event()
    calls = []

    def generate(*args, **kwargs):
        calls.append(args)
        assert finish.wait(timeout=5)
        write_json(run / "report-agent-status.json", {"state": "done", "markdown": "report-2.md"})

    monkeypatch.setattr(server.subprocess, "run", generate)
    with _ui_server(tmp_path) as base:
        endpoint = base + "/api/runs/archived"
        with pytest.raises(HTTPError) as missing_run:
            _req(base + "/api/runs/absent/retry-report", "POST", {})
        assert missing_run.value.code == 404
        with run_lock(run):
            assert _req(endpoint + "/report-status")[1]["state"] == "running"
            with pytest.raises(HTTPError) as in_progress:
                _req(endpoint + "/retry-report", "POST", {})
            assert in_progress.value.code == 400 and "生成失败或中断" in in_progress.value.read().decode()
        assert _req(endpoint)[1]["progress"]["report_agent"]["state"] == "fallback"
        with pytest.raises(HTTPError) as missing_profile:
            _req(endpoint + "/retry-report", "POST", {})
        assert missing_profile.value.code == 400 and "缺少报告 Agent 配置" in missing_profile.value.read().decode()
        write_json(run / "report-agent.json", {"runtime": "windows", "agent": "codex"})
        try:
            for _ in range(2):
                code, status = _req(endpoint + "/retry-report", "POST", {})
                assert code == 202 and status["retrying"]
            assert _req(endpoint + "/report-status")[1]["state"] == "running"
            assert _req(endpoint)[1]["progress"]["report_agent"]["retrying"]
        finally:
            finish.set()
        for _ in range(100):
            if _req(endpoint + "/report-status")[1]["state"] == "done":
                break
            time.sleep(.02)
        assert _req(endpoint + "/report-status")[1]["state"] == "done" and len(calls) == 1


def test_profile_runtime_check_uses_saved_settings_without_ssh_prompts(tmp_path, monkeypatch):
    from cap_eval import cli
    from cap_eval.planning.quickstart import Check

    def fake_preflight(name, path, *, interactive):
        assert name == "ascend" and interactive is False
        result = Check()
        result.issue("container", "cache directory is read-only")
        return result

    monkeypatch.setattr(cli, "profile_preflight", fake_preflight)
    with _ui_server(tmp_path) as base:
        code, result = _req(base + "/api/test-profile", method="PUT", payload={"name": "ascend"})
        assert code == 200 and not result["ok"]
        assert result["issues"][0]["field"] == "container"
