import json
import subprocess
import sys
import time
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from cap_eval.cli import machine_connections
from cap_eval.planning import quickstart
from cap_eval.sandbox import workspace_delta as delta
from cap_eval.sandbox.codex_executor import workspace_request
from cap_eval.sandbox.local_runner import Session, WorkspaceIndex
from cap_eval.storage import EvalError
from cap_eval.sandbox.resource_pool import Host, HostStatus


@pytest.mark.parametrize("location", ["local", "container"])
def test_ssh_controller_reuses_worker_without_local_docker(tmp_path, monkeypatch, location):
    task = tmp_path / "tasks" / "demo"
    (task / "workspace").mkdir(parents=True)
    (task / "task.yaml").write_text("distributed: {nodes: 2, devices_per_node: 0, accelerator: cpu}")
    (task / "prompt.md").write_text("Run the test.")
    for script in ("workflow.py", "verify.py"):
        (tmp_path / script).write_text("pass")
    workers = [{"ssh": f"ssh://user@host{i}", "ssh_credential_ref": str(i) * 32,
                "train_address": f"10.0.0.{i}"} for i in (1, 2)]
    controller = workers[0]["ssh"]
    config = {
        "runner_location": location,
        "model": "gpt-6-sol", "image": "agent:latest", "machines": [controller],
        "usage": {"billing": "subscription", "metering": "codex-host-subscription"},
        "multinode": {"backend": "ssh-docker", "worker_image": "training:latest", "workers": workers},
        "tasks": {"directory": "./tasks"},
        "candidates": [{"id": "run", "kind": "workflow", "command": ["python3", "./workflow.py", "{prompt}"]}],
        "verifier": {"kind": "script", "path": "./verify.py"},
    }
    image = "sha256:" + "a" * 64
    monkeypatch.setattr(quickstart, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(quickstart, "inspect_image", lambda *_: pytest.fail("local image lookup"))
    with ExitStack() as stack:
        connections = machine_connections(config, stack, interactive=False)
        host = connections[controller]
        assert host is connections[controller, workers[0]["ssh_credential_ref"]]
        monkeypatch.setattr(type(host), "docker", lambda self, argv: image)
        monkeypatch.setattr(Host, "probe_container", lambda self, *args: "python3")
        monkeypatch.setattr("cap_eval.sandbox.distributed_ssh.probe_host",
                            lambda h, *a, **k: HostStatus(h, image, (), ("python3",), h.address))
        check = quickstart.preflight(config, tmp_path, profile_name=None, credentials=False, connections=connections)
        plan = check.require_plan().manifest
        assert plan["tasks"][0]["sandbox"]["host"] == controller
        assert "scheduler" not in plan["quickstart"]
        assert plan["quickstart"].get("runner_location", "container") == location


def test_workspace_sync_rejects_stale_files_and_escape(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    (src / "old").write_bytes(b"old")
    before = delta.manifest(src)
    delta.apply(dst, delta.diff(src, {}, before))
    (src / "old").unlink()
    (src / "train.sh").write_bytes(b"echo ok")
    (src / "train.sh").chmod(0o755)
    after = delta.manifest(src)
    delta.apply(dst, delta.diff(src, before, after))
    assert not (dst / "old").exists()
    assert delta.manifest(dst) == after
    (dst / "train.sh").write_bytes(b"stale")
    with pytest.raises(ValueError, match="changed"):
        delta.apply(dst, delta.diff(src, after, after))
    for name in ("../secret", "C:/private", "/model", "a/../../b"):
        with pytest.raises(ValueError):
            delta.checked(dst, name)


def test_translate_workspace_only_in_exec_server_paths():
    root = "file:///D:/run%201/workspace"
    fields = {"cwd": root, "paths": [root + "/x", root + "-other", "file:///tmp/x"],
              "argv": ["echo", root], "contents": root}
    reply = json.loads(workspace_request(json.dumps({"params": fields}).encode(), root))["params"]
    assert reply == {**fields, "cwd": "file:///workspace",
                     "paths": ["file:///workspace/x", root + "-other", "file:///tmp/x"]}


def test_git_sync_index_is_independent_and_reuses_content(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    repo = root / "target"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    script = repo / "train file.py"
    script.write_text("aaa")
    subprocess.run(["git", "-C", str(repo), "add", script.name], check=True)
    staged = (repo / ".git/index").read_bytes()
    (repo / ".gitignore").write_text("*.json")
    report = repo / "ignored.json"
    report.write_text("{}")
    index = WorkspaceIndex(root, tmp_path / "sync.git")
    before = delta.manifest(root, {}, index)
    assert "target/ignored.json" in before
    opened = []
    original = type(root).open

    def record(path, *args, **kwargs):
        opened.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(type(root), "open", record)
    assert delta.manifest(root, before, index) == before
    assert script not in opened and report not in opened
    script.write_text("bbb")
    report.unlink()
    (root / "new.json").write_text("{}")
    after = delta.manifest(root, before, index)
    assert after == delta.manifest(root, before)
    assert after["target/train file.py"] != before["target/train file.py"]
    assert "target/ignored.json" not in after and "new.json" in after
    assert (repo / ".git/index").read_bytes() == staged


def test_remote_code_stays_remote_until_delivery(tmp_path):
    repo = tmp_path / "target"
    (repo / ".git").mkdir(parents=True)
    (repo / "config.json").write_text("{}")
    (repo / "train.py").write_text("pass")
    (tmp_path / "report.json").write_text("{}")
    remote = delta.manifest(tmp_path)
    assert set(dict(delta.reports(tmp_path, remote))) == {"report.json"}
    local = {"runner.log": ["local", 0o644]}
    assert delta.merge({}, local, remote) == {**local, **remote}
    with pytest.raises(ValueError, match="Conflicting"):
        delta.merge(remote, {**remote, "target/train.py": ["local", 0o644]}, {})


def test_session_delivery_rejects_drift_and_can_retry(tmp_path):
    root, remote = tmp_path / "workspace", tmp_path / "primary"
    root.mkdir()
    remote.mkdir()
    (root / "source.py").write_text("base")
    session = Session(SimpleNamespace(workspace=root, artifact=None, attempt_dir=tmp_path),
                      None, [object()], time.monotonic() + 60, tmp_path / "sync.git")

    def transfer(worker, request):
        result = subprocess.run([sys.executable, "-I", "-c", session.sync], cwd=remote,
                                input=json.dumps(request), text=True, capture_output=True)
        if result.returncode:
            raise EvalError(result.stderr)
        return json.loads(result.stdout)

    session.transfer = transfer
    session.publish()
    (root / "source.py").write_text("stale")
    with pytest.raises(EvalError, match="Unexpected local edit"):
        session.finish()
    (root / "source.py").write_text("base")
    for name in delta.RUNNER_STATE:
        (remote / name).write_text("unexpected")
        with pytest.raises(EvalError, match="Runner state"):
            session.publish()
        (remote / name).unlink()
    pending = root / ".workflow-gate-pending.json"
    pending.write_text("{}")
    session.publish()
    pending.unlink()
    session.publish()
    assert not (remote / pending.name).exists()
    (remote / "source.py").write_text("delivered")
    session.finish()
    assert (root / "source.py").read_text() == "delivered"


def test_distributed_run_rejects_primary_changes(tmp_path):
    workers = [object(), object()]
    session = Session(SimpleNamespace(workspace=tmp_path, artifact=None, attempt_dir=tmp_path),
                      None, workers, time.monotonic() + 60, tmp_path.parent / (tmp_path.name + ".git"))
    replies = iter([{}, {"manifest": {}}, {}, {"new": ["hash", 420]}])
    session.transfer = lambda *args: next(replies)
    with pytest.raises(EvalError, match="changed during distribution"):
        session.distribute()
