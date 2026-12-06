import json

import pytest

from cap_eval.execution.runner import ExecutionContext, command_trial
from cap_eval.execution.trials import Slot
from cap_eval.sandbox import command_sandbox


@pytest.mark.parametrize("failed_phase", ["candidate", "verifier"])
def test_training_broker_failure_is_an_environment_fault_even_with_a_valid_receipt(tmp_path, monkeypatch, failed_phase):
    ctx = ExecutionContext(tmp_path, tmp_path, tmp_path, tmp_path / "prompt.md", "test", Slot("task", "raw", 1))
    phases = []

    def run(argv, files, context, phase, timeout, **kwargs):
        phases.append(phase)
        if phase == "verifier":
            (tmp_path / "verdict.json").write_text('{"verdict":"pass"}', encoding="utf-8")
        execution = {"status": "exited", "returncode": 0}
        if phase == failed_phase:
            execution["phase_infra_error"] = "Worker unavailable during training"
        return execution

    monkeypatch.setattr(command_sandbox, "run_docker_phase", run)
    result = command_trial({"timeout_seconds": 2, "verifier_timeout_seconds": 2},
                           {"verifier": ["verify"], "verifier_files": [], "sandbox": {"image": "fixture", "_distributed": True}},
                           {"entry": ["workflow"], "entry_files": []}, ctx)
    assert result["verdict"] == "infra_error" and result["reason"] == "Worker unavailable during training"
    assert phases[-1] == failed_phase


@pytest.mark.parametrize("error", [
    {"message": "unexpected status 401 Unauthorized"},
    {"message": "unexpected status 403 quota exceeded"},
    {"message": "HTTP 429 Too Many Requests"},
    {"message": "unexpected status 404 Model not found"},
    {"message": "Connection refused"},
])
@pytest.mark.parametrize("did_work, expected", [(False, "infra_error"), (True, "pass")])
def test_codex_turn_failure_before_or_after_delivery(tmp_path, monkeypatch, error, did_work, expected):
    ctx = ExecutionContext(tmp_path, tmp_path, tmp_path, tmp_path / "prompt.md", "test", Slot("task", "raw", 1))
    phases = []

    def run(argv, files, context, phase, timeout, **kwargs):
        phases.append(phase)
        if phase == "candidate":
            events = [{"type": "thread.started"}, {"type": "turn.started"}]
            if did_work:
                events.append({"type": "item.completed", "item": {"type": "file_change", "status": "completed",
                                                                  "changes": [{"path": "result.txt"}]}})
            events.append({"type": "turn.failed", "error": error})
            (tmp_path / "candidate.stdout.log").write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
            return {"status": "exited", "returncode": 1}
        (tmp_path / "verdict.json").write_text('{"verdict":"pass"}', encoding="utf-8")
        return {"status": "exited", "returncode": 0}

    monkeypatch.setattr(command_sandbox, "run_docker_phase", run)
    result = command_trial({"timeout_seconds": 2, "verifier_timeout_seconds": 2},
                           {"verifier": ["verify"], "verifier_files": [], "sandbox": {"image": "fixture"}},
                           {"entry": ["codex"], "entry_files": [], "harness": "codex"}, ctx)
    assert result["verdict"] == expected
    assert phases == (["candidate", "verifier"] if did_work else ["candidate"])


@pytest.mark.parametrize("progress", ["none", "shell", "edit"])
def test_codex_shell_startup_failure_is_infrastructure_only_without_work(tmp_path, monkeypatch, progress):
    context = ExecutionContext(tmp_path, tmp_path, tmp_path, tmp_path / "prompt.md", "model", Slot("task", "raw", 1))
    candidate = {"entry": ["codex", "exec", "--json", "-"], "entry_files": [], "harness": "codex", "prompt_stdin": True}
    task = {"verifier": ["{python}"], "verifier_files": [], "sandbox": {"image": "sha256:" + "a" * 64}}
    phases = []
    items = [{"type": "command_execution", "exit_code": 1, "aggregated_output":
              "bwrap: No permissions to create a new namespace, likely because the kernel does not allow it."}]
    if progress == "shell":
        items.append({"type": "command_execution", "exit_code": 0, "aggregated_output": "/workspace"})
    if progress == "edit":
        items.append({"type": "file_change", "status": "completed", "changes": [{"path": "solution.py", "kind": "update"}]})

    def docker(argv, files, ctx, phase, timeout, **options):
        phases.append(phase)
        if phase == "candidate":
            events = ({"type": "item.completed", "item": item} for item in items)
            (tmp_path / "candidate.stdout.log").write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
        else:
            (tmp_path / "verdict.json").write_text('{"verdict":"fail","reason":"incorrect result"}', encoding="utf-8")
        return {"status": "exited", "returncode": 0}

    monkeypatch.setattr(command_sandbox, "run_docker_phase", docker)
    result = command_trial({"timeout_seconds": 3, "verifier_timeout_seconds": 3}, task, candidate, context)
    assert phases == (["candidate"] if progress == "none" else ["candidate", "verifier"])
    assert result["verdict"] == ("infra_error" if progress == "none" else "fail")
    if progress == "none":
        assert "bwrap" in result["reason"]


@pytest.mark.parametrize("mode", ["native_timeout", "native_nonzero", "workflow_report", "broken_native_log"])
def test_valid_delivery_is_graded_independently_of_execution_and_metering(tmp_path, monkeypatch, mode):
    image = "sha256:" + "a" * 64
    context = ExecutionContext(tmp_path, tmp_path, tmp_path, tmp_path / "prompt.md", "model",
                               Slot("task", "arm", 1))
    candidate = {"entry": ["codex"], "entry_files": [], "prompt_stdin": mode != "workflow_report"}
    if mode == "broken_native_log":
        candidate["usage"] = {"format": "codex"}
    task = {"verifier": ["{python}"], "verifier_files": [], "sandbox": {"image": image}}
    manifest = {"timeout_seconds": 3, "verifier_timeout_seconds": 3}

    def docker(argv, files, ctx, phase, timeout, **options):
        if phase == "verifier":
            (tmp_path / "verdict.json").write_text('{"verdict":"pass"}', encoding="utf-8")
            return {"status": "exited", "returncode": 0}
        if mode == "workflow_report":
            usage = {"coverage": "complete", "source": "self_reported",
                     "by_model": {"model": {"input_tokens": 2, "output_tokens": 1}}}
            (tmp_path / "candidate-reported-usage.json").write_text(json.dumps(usage), encoding="utf-8")
        if mode == "broken_native_log":
            # Broken counters in an otherwise valid native event.
            log = {"type": "turn.completed", "usage": {"input_tokens": -1, "output_tokens": 3}}
            (tmp_path / "candidate.stdout.log").write_text(json.dumps(log), encoding="utf-8")
        return {"status": "timeout" if mode == "native_timeout" else "exited",
                "returncode": {"native_timeout": -1, "native_nonzero": 1}.get(mode, 0),
                "isolation": {"network": "none", "image": image, "engine": "docker"}}

    monkeypatch.setattr(command_sandbox, "run_docker_phase", docker)
    result = command_trial(manifest, task, candidate, context)
    assert result["verdict"] == "pass"
    assert result["isolation"]["engine"] == "docker"
    if mode == "workflow_report":
        assert result["usage"]["by_model"]["model"]["input_tokens"] == 2
        assert result["usage"]["provenance"] == "command_reported"
    if mode == "broken_native_log":
        assert result["usage"]["coverage"] != "complete"


@pytest.mark.parametrize("receipt", [None, "invalid", "unknown", "partial"])
def test_docker_usage_provenance_requires_an_actual_valid_receipt(tmp_path, receipt):
    from cap_eval.execution.trials import candidate_usage

    filename = tmp_path / "candidate-reported-usage.json"
    if receipt == "invalid":
        filename.write_text("invalid", encoding="utf-8")
    elif receipt is not None:
        # Untrusted fields cannot select their own provenance, even when coverage is unknown.
        usage = {"source": "self_reported", "by_model": {}, "coverage": receipt, "provenance": "host_relay"}
        filename.write_text(json.dumps(usage), encoding="utf-8")
    result = candidate_usage(tmp_path, "model", {}, docker=True)
    assert result["coverage"] == ("unknown" if receipt in (None, "invalid") else receipt)
    assert result.get("provenance") == ("command_reported" if receipt in ("unknown", "partial") else None)


def test_deep_archive_json_uses_the_normal_read_error(tmp_path):
    from cap_eval.storage import EvalError, read_json

    path = tmp_path / "deep.json"
    path.write_text("[" * 3000 + "0" + "]" * 3000, encoding="utf-8")
    with pytest.raises(EvalError, match="Cannot read"):
        read_json(path)


def test_sandbox_env_rejects_nul_before_the_container_launch():
    from cap_eval.planning.config import normalize_sandbox
    from cap_eval.storage import EvalError

    with pytest.raises(EvalError, match="sandbox.env"):
        normalize_sandbox({"image": "sha256:" + "a" * 64, "env": {"RUNTIME_OPT": "a\0b"}}, "fixture")


def test_verifier_tracks_python_isolation_after_consumed_options():
    from cap_eval.planning.config import checked_verifier_entry

    argv = ["python3", "-W", "-m", "-I", "-m", "check_case"]
    assert checked_verifier_entry(argv) == argv
