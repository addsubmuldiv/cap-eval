from types import SimpleNamespace

import pytest

from cap_eval.reporting import report
from cap_eval.execution import runner
from cap_eval.storage import read_json, write_json
from cap_eval.reporting.task_stats import task_sample
from cap_eval.execution.trials import Slot, attempt_path, read_attempts, record_identity


@pytest.mark.parametrize("adapter", ["a2", "fsdp-onboarding", "custom-domain"])
@pytest.mark.parametrize(("status", "code"), [("exited", 70), ("timeout", -1)])
def test_normal_adapter_trial_records_only_its_own_clock_without_phase_receipt(
        tmp_path, monkeypatch, adapter, status, code):
    monkeypatch.setattr(runner, "run_command", lambda *a, **kw: {"argv": ["python", "wrapper.py"],
                        "duration_seconds": 27, "status": status, "returncode": code})
    context = SimpleNamespace(attempt_dir=tmp_path, model="model")
    task = {"adapter": adapter, "verifier": None}
    candidate = {"entry": [], "entry_files": []}
    trial = runner.command_trial({"timeout_seconds": 20}, task, candidate, context)
    assert trial["execution"]["duration_scope"] == "adapter_wall"
    timing = report.trial_timing(trial)
    assert timing["candidate_seconds"] is None and timing["agent_wall_seconds"] is None
    assert timing["adapter_wall_seconds"] == 27
    display = report.trial_timing_text(timing)
    assert "Agent 用时未知" in display and "适配器总耗时 27.000 秒" in display and "执行 27" not in display


@pytest.mark.parametrize("argv", [
    ["python", "-I", "/opt/pkg/cap_eval/adapter_contract.py", "/opt/suite/controller.py", "candidate"],
    ["python", "-I", "/opt/pkg/cap_eval/adapters/adapter_contract.py", "/opt/suite/controller.py", "candidate"],
    [r"C:\Python312\python.exe", "-I", r"D:\pkg\cap_eval\adapters\adapter_contract.py", "a2", "candidate"],
    ["/opt/python3.12", "/opt/pkg/cap_eval/adapters/adapter_contract.py", "custom-domain", "candidate", "raw"],
])
def test_legacy_record_with_isolated_adapter_launcher_separates_outer_time(argv):
    execution = {"argv": argv, "duration_seconds": 27}
    assert report.trial_timing({"execution": execution})["candidate_seconds"] is None
    for measured in (0, 2.5):
        timing = report.trial_timing({"execution": {**execution, "agent_wall_seconds": measured}})
        assert timing["candidate_seconds"] == measured and timing["adapter_wall_seconds"] == 27


@pytest.mark.parametrize("argv", [
    ["python", "/local/run_trial.py", "candidate"], ["python", "main.py", "/scripts/controller.py", "candidate"],
    ["python", "/opt/cap_eval/adapters/adapter_contract.py", "/opt/suite/controller.py", "verify"],
    ["bash", "/opt/cap_eval/adapters/adapter_contract.py", "/opt/suite/controller.py", "candidate"],
    [],
])
def test_local_or_unidentified_archived_command_preserves_command_timing(argv):
    timing = report.trial_timing({"execution": {"argv": argv, "duration_seconds": 27}})
    assert timing["candidate_seconds"] == 27 and "adapter_wall_seconds" not in timing


def test_frozen_manifest_recovers_clock_scope_without_changing_old_archive(tmp_path):
    manifest = {"fingerprint": "test", "tasks": [{"id": "task", "adapter": "a2"}], "candidates": [{"id": "arm"}]}
    slot = Slot("task", "arm", 1)
    usage = {"source": "not_reported", "coverage": "unknown", "by_model": {}}
    for index, status in enumerate(("infra_error", "pass"), 1):
        directory = attempt_path(tmp_path, slot, index)
        directory.mkdir(parents=True)
        execution = {"status": "exited", "returncode": 70, "duration_seconds": 27}
        if status == "pass":
            execution.update(returncode=0, agent_wall_seconds=4, duration_seconds=9)
        write_json(directory / "record.json", {**record_identity(manifest, slot, index), "source": "run",
                   "verdict": status, "evidence": [], "usage": usage, "execution": execution})
    attempts = read_attempts(tmp_path, manifest, slot)
    assert report.trial_timing(attempts[0].record)["candidate_seconds"] is None
    assert "duration_scope" not in read_json(attempts[0].path / "record.json")["execution"]
    row = report.matrix_rows(tmp_path, {slot: attempts})[0]["results"]["arm"]
    assert row["attempts"] == 2 and row["timing"]["candidate_seconds"] == 4
    resources = report.resource_summary([attempts], None, 1, True)
    assert resources["timed_attempts"] == 1 and resources["observed_seconds"] == 4
    assert resources["seconds"] is None and resources["seconds_per_pass"] is None
    attempts[0].record["execution"]["agent_wall_seconds"] = 0
    resources = report.resource_summary([attempts], None, 1, True)
    assert resources["timed_attempts"] == 2 and resources["seconds"] == resources["seconds_per_pass"] == 4


def test_repeated_and_paired_timing_require_every_eligible_agent_measurement():
    def sample(seconds):
        return {"verdict": "pass", "timing": {"candidate_status": "exited", "candidate_returncode": 0,
                "candidate_seconds": seconds}, "usage": {"coverage": "complete", "source": "fixture", "by_model": {}}}
    mixed = [sample(3), sample(None)]
    assert task_sample(mixed)["timed_clean_passes"] == 1 and task_sample(mixed)["median_seconds"] is None
    assert task_sample([sample(0), sample(2)])["median_seconds"] == 1
    matrix = [{"task_id": "complete", "repeat": 1, "results": {"a": sample(12), "b": sample(9)}},
              {"task_id": "partial", "repeat": 1, "results": {"a": mixed[0], "b": sample(2)}},
              {"task_id": "partial", "repeat": 2, "results": {"a": mixed[1], "b": sample(4)}}]
    compared = report.compare("a", "b", matrix)
    assert compared["timing_eligible_tasks"] == 2 and compared["timing"]["measured_pairs"] == 1
    for key in ("baseline_seconds", "candidate_seconds", "delta_seconds", "savings_percent"):
        assert compared["timing"][key] is None
