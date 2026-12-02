from importlib import import_module
from hashlib import sha256
import json
import os
from pathlib import Path

import pytest


@pytest.fixture
def report(monkeypatch):
    benchmark = Path(__file__).resolve().parents[1] / "benchmarks/fsdp-onboarding"
    monkeypatch.syspath_prepend(str(benchmark))
    return import_module("report")


def digest(number):
    return f"{number:064x}"


def ranks(times):
    return [
        {
            "rank": rank,
            "world_size": len(times),
            "sharded_modules": 16,
            "optimizer_steps": len(steps),
            "workload": {
                "training": [digest(rank * 10 + step) for step in range(len(steps))],
                "probe": [digest(100 + rank)],
            },
            "metrics": [
                {"step": index, "loss": 5.0 - index / 10, "step_seconds": seconds}
                for index, seconds in enumerate(steps, 1)
            ],
            "loss_before": 5.0,
            "loss_after": 4.8,
        }
        for rank, steps in enumerate(times)
    ]


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def source_at(root, *, fixed=True):
    environment = {"evaluation_protocol": "post-delivery"}
    if fixed:
        environment["training_recipe_contract"] = "fixed-v1"
    write(root / "manifest.json", {"environment": environment})
    return root / "report.json"


def test_report_compares_both_ranks_and_warm_steps_only_for_matching_batches(report, tmp_path):
    workflow = ranks([[0.2, 0.1, 0.3], [0.4, 0.3, 0.5]])
    raw = ranks([[0.6, 0.2, 0.7], [0.8, 0.4, 0.5]])
    skill = ranks([[10, 20, 30], [20, 30, 40]])
    skill[1]["workload"]["training"].reverse()
    source = source_at(tmp_path)
    results = {}
    for arm, observed in (("mindspeed-workflow", workflow), ("raw-codex", raw), ("integration-skill", skill)):
        attempt = tmp_path / arm
        write(attempt / "record.json", {
            "manifest_fingerprint": "report", "task_id": "minicpmv-full", "candidate_id": arm,
            "repeat": 1, "attempt": 1,
        })
        write(attempt / "independent-verification/verdict.json", {
            "verdict": "pass", "recipe_sha256": digest(123), "ranks": observed,
        })
        results[arm] = {
            "verdict": "pass",
            "record": f"{arm}/record.json",
            "timing": {"candidate_seconds": 120.5, "verifier_seconds": 35.2},
        }
    write(source, {"matrix": [{"task_id": "minicpmv-full", "repeat": 1, "results": results}]})

    result = report.markdown([("1.19", source)], {}, tmp_path / "delivery.md")
    scores, matched = result.split("## 固定配方的训练批次与步耗时对照")
    assert "不能据此判断图像内容相同" in matched
    assert "| 0.400 秒 | 0.400 秒 | 批次指纹一致 · 原生 Agent 1.19 |" in matched
    assert "| 0.800 秒 | 0.550 秒 | 批次指纹一致 · Workflow 1.19 |" in matched
    assert "| Skill 1.19 | MiniCPM-V-4.7-1B | 全参 | 1 | — | — | — | — | 实际批次或拓扑不一致 |" in matched
    assert "120.5 秒 | 35.2 秒" in scores
    assert "第 1 步 4.9000 → 第 3 步 4.7000 | 5.0000 → 4.8000（-4.0%） |" in scores
    assert "| " + " | ".join(report.HEADERS) + " |" in result


def test_single_workflow_report_shows_loss_without_an_empty_comparison(report, tmp_path):
    source = source_at(tmp_path)
    attempt = tmp_path / "workflow"
    write(attempt / "record.json", {
        "manifest_fingerprint": "report", "task_id": "minicpm5-full", "candidate_id": "mindspeed-workflow",
        "repeat": 1, "attempt": 1,
    })
    write(attempt / "independent-verification/verdict.json", {
        "verdict": "pass", "recipe_sha256": digest(123), "ranks": ranks([[0.2, 0.1]]),
    })
    write(source, {"matrix": [{"task_id": "minicpm5-full", "results": {
        "mindspeed-workflow": {"verdict": "pass", "record": "workflow/record.json"},
    }}]})

    result = report.markdown([("1.24", source)], {}, tmp_path / "workflow-1.24.md")

    assert "## Workflow 1.24" in result
    assert "## 固定配方的训练批次与步耗时对照" not in result
    assert "## 独立复跑的 loss 变化" not in result
    assert "| 训练 loss（首步 → 末步） | 固定样本 loss（训练前 → 训练后） | 通过与否 |" in result
    assert "第 1 步 4.9000 → 第 2 步 4.8000 | 5.0000 → 4.8000（-4.0%） |" in result
    assert "<details>" not in result
    assert "cap-eval compare" in result


@pytest.mark.parametrize("internal_failed", [False, True])
def test_workflow_validation_counts_only_npu_gates_used_by_runner(report, tmp_path, internal_failed):
    attempt = tmp_path / "attempt-0001"
    write(attempt / "checks/developer-probe/verdict.json", {"verdict": "fail"})
    write(attempt / "checks/first-gate/verdict.json", {"verdict": "fail"})

    def gate(verdict, evidence_dir):
        return {"receipt": {"verdict": verdict, "evidence_dir": evidence_dir}}

    transitions = [
        {"from": None, "to": "develop"},
        {"from": "develop", "to": "develop", "skipped_gates": [
            {"gate": gate("fail", "checks/reviews/reviewer-1")},
        ]},
    ]
    if internal_failed:
        transitions.append({"from": "develop", "to": "develop", "skipped_gates": [
            {"gate": gate("fail", "checks/first-gate")},
        ]})
    transitions.append({"from": "develop", "to": "done", "gate": gate("pass", "checks/approved-gate")})
    journal = attempt / "candidate/state_transitions.jsonl"
    journal.parent.mkdir()
    journal.write_text("\n".join(map(json.dumps, transitions)), encoding="utf-8")

    assert report.workflow_verification_counts(attempt) == {
        "returned": int(internal_failed), "first_pass": int(not internal_failed),
    }


def test_automatic_gate_retry_is_not_a_developer_return_or_direct_pass(report, tmp_path):
    transition = {"from": "develop", "to": "done", "gate": {"receipt": {
        "verdict": "pass", "evidence_dir": "checks/second", "automatic_retry_from": "checks/first",
    }}}
    (tmp_path / "state_transitions.jsonl").write_text(json.dumps(transition), encoding="utf-8")
    assert report.workflow_verification_counts(tmp_path) == {"returned": 0, "first_pass": 0}


def test_incomplete_or_different_workload_cannot_match(report):
    observed = ranks([[1, 2], [1, 2]])
    original = report.workload_key(digest(123), observed)
    assert original != report.workload_key(digest(456), observed)
    observed[1]["sharded_modules"] += 1
    assert original != report.workload_key(digest(123), observed)
    observed[1]["workload"]["probe"] = [None]
    assert report.workload_key(digest(123), observed) is None
    assert report.workload_key(digest(123), observed[:1]) is None


def test_fixed_sample_loss_shows_a_small_rise(report):
    _, probe = report.loss_summary({"loss_before": 2.419356346130371, "loss_after": 2.4201300144195557})
    assert probe == "2.4194 → 2.4201（+0.03%）"


def test_failed_delivery_trace_uses_workflow_evidence_left_in_workspace(report, tmp_path):
    attempt = tmp_path / "trials/minicpmv-full/mindspeed-workflow/1/attempt-0001"
    work = attempt / "candidate"
    write(attempt / "record.json", {"verdict": "infra_error", "execution": {"duration_seconds": 60}})
    events = [{"event": "spawn"}, {"event": "result", "wall_ms": 50000}, {"event": "spawn"}]
    (work / "checks/reviews/review-1").mkdir(parents=True)
    (work / ".runner.jsonl").write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
    review = work / "checks/reviews/review-1/review.json"
    write(review, {"verdict": "changes_requested"})
    rollout = attempt / "home/.codex/sessions/rollout-completed.jsonl"
    rollout.parent.mkdir(parents=True)
    started = {"type": "event_msg", "timestamp": "2026-12-02T10:00:00Z", "payload": {"type": "task_started"}}
    session = [started, {"type": "token_usage_record", "timestamp": "invalid"},
               {"type": "token_usage_record", "timestamp": "2026-12-02T09:59:59Z"},
               {"type": "token_usage_record", "timestamp": "2026-12-02T10:00:08.250Z"},
               {"type": "token_usage_record", "timestamp": "2026-12-02T10:00:18Z"}]
    rollout.write_text("\n".join(map(json.dumps, session)), encoding="utf-8")
    rollout.with_name("rollout-incomplete.jsonl").write_text(json.dumps(started), encoding="utf-8")
    cli = attempt / "codex-trace/cli.jsonl"
    cli.parent.mkdir()
    cli.write_text("\n".join(map(json.dumps, [
        {"type": "error", "message": "Reconnecting... 4/5 (workspace routing discovery timed out)"},
        {"type": "error", "message": "Reconnecting... 1/5 (connection reset)"},
        {"type": "item.completed", "message": "Reconnecting... 1/5 (workspace routing discovery timed out)"},
    ])), encoding="utf-8")

    summary = import_module("trace_report").summarize(attempt)

    assert summary["developer_invocations_seconds"] == [50]
    assert summary["incomplete_developer_invocations"] == 1
    assert "outside_developer_seconds" not in summary
    assert summary["code_reviews"] == [{"verdict": "changes_requested", "code": None,
                                        "file": review.relative_to(attempt).as_posix()}]
    assert summary["developer_startup"] == {
        "first_usage_events": [{"file": rollout.relative_to(attempt).as_posix(), "line": 4, "seconds": 8.25}],
        "workspace_routing_reconnects": 1,
    }


def test_trace_prefers_v2_agent_wall_seconds_over_adapter_wall(report, tmp_path):
    attempt = tmp_path / "trials/lfm3-full/mindspeed-workflow/1/attempt-0001"
    work = attempt / "candidate"
    work.mkdir(parents=True)
    write(attempt / "record.json", {
        "verdict": "pass",
        "execution": {"duration_seconds": 120.0, "agent_wall_seconds": 80.0},
        "verifier_execution": {"duration_seconds": 45.0},
    })
    (work / ".runner.jsonl").write_text(
        "\n".join(map(json.dumps, [{"event": "spawn"}, {"event": "result", "wall_ms": 60000}])),
        encoding="utf-8",
    )
    summary = import_module("trace_report").summarize(attempt)
    assert summary["delivery_seconds"] == 80.0
    assert summary["replay_seconds"] == 45.0
    assert summary["outside_developer_seconds"] == 20.0


def test_trace_counts_overlapping_native_training_windows_once(report, tmp_path):
    attempt = tmp_path / "trials/lfm3-lora/mindspeed-workflow/1/attempt-0001"
    logs = attempt / "candidate/training-runs"
    timestamp = 1_800_000_000
    for name, start, end in (("first", 0, 15), ("overlap", 10, 20), ("later", 30, 42), ("no-config", None, 60)):
        run = logs / name
        run.mkdir(parents=True)
        if start is not None:
            prep = run / "effective.yaml"
            prep.write_text("seed: 1", encoding="utf-8")
            os.utime(prep, (timestamp + start, timestamp + start))
        log = run / "training.log"
        log.write_text("training", encoding="utf-8")
        os.utime(log, (timestamp + end, timestamp + end))

    summary = import_module("trace_report").summarize(attempt)

    assert summary["archived_native_training_logs"] == 4
    assert summary["timed_native_training_logs"] == 3
    assert summary["observed_native_training_window_seconds"] == 32


def test_trace_times_training_commands_whose_logs_are_in_temporary_directories(report, tmp_path):
    attempt = tmp_path / "trials/lfm3-lora/mindspeed-workflow/1/attempt-0001"
    rollout = attempt / "home/.codex/sessions/2026/12/02/rollout-test.jsonl"
    rollout.parent.mkdir(parents=True)
    args = "--task public.json --repo training --out /tmp/probe-output"

    def event(command, start, end, exit_code, **outputs):
        return {"type": "event_msg", "payload": {
            "type": "item_completed", "started_at_ms": start, "completed_at_ms": end,
            "item": {"type": "CommandExecution", "command": command, "exit_code": exit_code, **outputs},
        }}

    fail = {"verdict": "fail", "reason": "Public sample label mismatch"}
    passed = {"verdict": "pass", "reason": "Verified one optimizer step"}
    infra = {"verdict": "infra_error", "reason": "Runtime unavailable"}
    probe = f"python fsdp_training_development.py probe --allow-npu {args}"
    records = [
        event(probe, 1000, 3000, 1, aggregated_output=json.dumps(fail)),
        event(f"python fsdp_training_development.py probe {args} --allow-npu; cat /tmp/probe-output/verdict.json",
              4000, 5500, 0, aggregated_output=f"{json.dumps(fail)}\n{json.dumps(fail, indent=2)}"),
        event(probe, 6000, 7000, 0, output=json.dumps(passed)),
        event(probe, 8000, 9000, 0, output='{"verdict": "pass"}'),
        event(probe, 10000, 11000, 0, output=f"{json.dumps(passed)}\n{json.dumps(fail)}"),
        event(probe, 12000, 13000, 0, output=json.dumps(infra, indent=2)),
        event(f"python fsdp_training_development.py preflight {args}", 14000, 17000, 0),
        event(f"python native_launch.py {args}", 18000, 21100, 0),
        event(f"python native_launch.py {args}", None, 23000, 0),
    ]
    rollout.write_text("\n".join(map(json.dumps, records)), encoding="utf-8")

    summary = import_module("trace_report").summarize(attempt)

    assert summary["archived_native_training_logs"] == 0
    assert summary["developer_training_commands"] == {
        "single_step_probe": {
            "timed_calls": 6, "nonzero_exits": 1, "tool_call_seconds": 7.5,
            "probe_verdicts": {"fail": 2, "pass": 1, "infra_error": 1, "unreported": 2},
            "failed_probes_with_zero_exit": 2,
        },
        "fixed_recipe_launch": {"timed_calls": 1, "nonzero_exits": 0, "tool_call_seconds": 3.1},
    }


def test_report_withholds_grade_for_the_record_matching_the_proxy_incident(report, tmp_path):
    source = source_at(tmp_path)
    record = tmp_path / "attempt-0001/record.json"
    write(record, {"manifest_fingerprint": "report", "task_id": "lfm-moe-lora",
                   "candidate_id": "raw-codex", "repeat": 1, "attempt": 1, "verdict": "fail"})
    write(source, {"matrix": [{"task_id": "lfm-moe-lora", "results": {
        "raw-codex": {"verdict": "fail", "record": "attempt-0001/record.json"},
    }}]})
    incident = record.with_name("network-interruption.json")
    write(incident, {"reason": "candidate_proxy_interrupted", "record_sha256": sha256(record.read_bytes()).hexdigest()})

    withheld = report.markdown([("1.24", source)], {}, tmp_path / "delivery.md")
    assert "LoRA 0/0 通过（计划 1，环境故障 1" in withheld
    assert "[环境故障（代理中断）](attempt-0001/record.json)" in withheld
    assert report.read(record)["verdict"] == "fail"

    write(incident, {"reason": "candidate_proxy_interrupted", "record_sha256": digest(0)})
    graded = report.markdown([("1.24", source)], {}, tmp_path / "delivery.md")
    assert "[失败](attempt-0001/record.json)" in graded


def test_report_requires_fixed_and_flexible_recipes_in_separate_reports(report, tmp_path):
    archival = source_at(tmp_path / "archival", fixed=False)
    fixed = source_at(tmp_path / "fixed")
    write(archival, {"matrix": []})
    write(fixed, {"matrix": []})
    with pytest.raises(ValueError, match="fixed-recipe and flexible-recipe"):
        report.markdown([("1.18", archival), ("1.19", fixed)], {}, tmp_path / "delivery.md")

    result = report.markdown([("1.18", archival)], {}, tmp_path / "delivery.md")
    assert "各方案的预处理可能不同" in result
    assert "## 固定配方的训练批次与步耗时对照" not in result

    # Legacy archive with ranks inside record.json["verification"] (no separate verdict.json) remains readable.
    attempt = tmp_path / "archival/legacy"
    write(attempt / "record.json", {
        "manifest_fingerprint": "old", "task_id": "minicpm5-full", "candidate_id": "raw-codex",
        "repeat": 1, "attempt": 1, "source": "run",
        "verification": {"verdict": "pass", "ranks": [{"rank": 0, "metrics": [{"step": 1, "loss": 5.0}],
                                                       "loss_before": 5.0, "loss_after": 4.5}]},
    })
    write(archival, {"matrix": [{"task_id": "minicpm5-full", "results": {
        "raw-codex": {"verdict": "pass", "record": "legacy/record.json"},
    }}]})
    legacy_md = report.markdown([("1.18", archival)], {}, tmp_path / "legacy.md")
    assert "第 1 步 5.0000 | 5.0000 → 4.5000（-10.0%）" in legacy_md


def test_group_by_task_places_schemes_side_by_side(report, tmp_path):
    source = source_at(tmp_path)
    write(source, {"matrix": [
        {"task_id": "minicpm5-full", "repeat": 1, "results": {
            "mindspeed-workflow": {"verdict": "pass"},
            "integration-skill": {"verdict": "fail"},
            "raw-codex": {"verdict": "missing"},
        }},
    ]})
    grouped = report.markdown([("1.24", source)], {}, tmp_path / "by-task.md", group_by_task=True)
    data = [line.split(" | ")[:3] for line in grouped.splitlines() if line.startswith("| MiniCPM")]
    assert [row[2] for row in data] == ["Workflow 1.24", "Skill 1.24", "原生 Agent 1.24"]
    summary = grouped.split("## 结果汇总", 1)[1]
    assert "| Workflow 1.24 | 1 | 0 | 0 |" in summary
    assert "| Skill 1.24 | 0 | 1 | 0 |" in summary
    assert "| 原生 Agent 1.24 | 0 | 0 | 1（缺失 1） |" in summary
