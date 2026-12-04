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
        results[arm] = {"verdict": "pass", "record": f"{arm}/record.json"}
    write(source, {"matrix": [{"task_id": "minicpmv-full", "repeat": 1, "results": results}]})

    result = report.markdown([("1.19", source)], {}, tmp_path / "delivery.md")
    scores, matched = result.split("## 固定配方的训练负载对照")
    assert "| 0.400 秒 | 0.400 秒 | 同负载 · 原生 Agent |" in matched
    assert "| 0.800 秒 | 0.550 秒 | 同负载 · Workflow 1.19 |" in matched
    assert "| Skill | MiniCPM-V-4.7-1B | 全参 | 1 | — | — | — | — | 实际批次或拓扑不一致 |" in matched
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
    assert "## 固定配方的训练负载对照" not in result
    assert "## 独立复跑的 loss 变化" not in result
    assert "| 训练 loss（首步 → 末步） | 固定样本 loss（训练前 → 训练后） | 通过与否 |" in result
    assert "第 1 步 4.9000 → 第 2 步 4.8000 | 5.0000 → 4.8000（-4.0%） |" in result
    assert "<details>" not in result
    assert "| 训练步 | loss |" not in result
    assert "跨方案比较见训练负载对照" not in result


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
    assert "LoRA已出分 0/1" in withheld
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
    assert "## 固定配方的训练负载对照" not in result


def test_complete_workflow_table_reuses_only_same_recipe_baselines(report, tmp_path):
    task_ids = [f"{family}-{mode}" for family in report.MODELS for mode in report.MODES]
    workflow = source_at(tmp_path / "workflow")
    baseline = source_at(tmp_path / "baseline")
    plans = {
        "model": "gpt-6-luna", "runtime": {}, "tasks": [{"id": task} for task in task_ids],
        "repeats": 1, "timeout_seconds": 3600, "verifier_timeout_seconds": 1200,
        "pinned_files": [{"path": "verify.py", "sha256": digest(111)}],
    }
    for source in (workflow, baseline):
        manifest = source.with_name("manifest.json")
        write(manifest, {**report.read(manifest), **plans})

    def rows(arms):
        return {"matrix": [{"task_id": task, "repeat": 1, "results": arms} for task in task_ids]}

    latest = rows({"mindspeed-workflow": {"verdict": "missing"}})
    write(workflow, latest)
    write(baseline, rows({"mindspeed-workflow": {"verdict": "pass"}, "raw-codex": {"verdict": "pass"}}))
    result = report.markdown([("1.23", workflow)], {}, tmp_path / "delivery.md",
                             baselines=[baseline], require_eight_workflow=True)
    version_table = result.split("## Workflow 1.23", 1)[1].split("## 原生 Agent", 1)[0]
    assert version_table.count("| 待出分 |") == 8
    assert "全参 4/4 通过，LoRA 4/4 通过" in result

    write(baseline, rows({"integration-skill": {"verdict": "fail"}, "raw-codex": {"verdict": "pass"}}))
    grouped = report.markdown([("1.23", workflow)], {}, tmp_path / "by-task.md",
                              baselines=[baseline], require_eight_workflow=True, group_by_task=True)
    data = [line.split(" | ")[:3] for line in grouped.splitlines() if line.startswith(("| MiniCPM", "| LFM"))]
    assert len(data) == 24
    for start in range(0, 24, 3):
        block = data[start:start + 3]
        assert len({tuple(row[:2]) for row in block}) == 1
        assert [row[2] for row in block] == ["Workflow 1.23", "Skill", "原生 Agent"]
    assert "## 固定配方的训练负载对照" not in grouped
    summary = grouped.split("## 结果汇总", 1)[1]
    assert "| Workflow 1.23 | 0 | 0 | 8（待出分 8） |" in summary
    assert "| Skill | 0 | 8 | 0 |" in summary
    assert "| 原生 Agent | 8 | 0 | 0 |" in summary

    latest["matrix"].pop()
    write(workflow, latest)
    with pytest.raises(ValueError, match="eight fixed"):
        report.markdown([("1.23", workflow)], {}, tmp_path / "delivery.md", require_eight_workflow=True)

    manifest = baseline.with_name("manifest.json")
    write(manifest, {**report.read(manifest), "timeout_seconds": 7200})
    with pytest.raises(ValueError, match="same|match the frozen"):
        report.markdown([("1.23", workflow)], {}, tmp_path / "delivery.md", baselines=[baseline])


def test_delivery_comparison_uses_joint_passes_with_complete_measurements(report, tmp_path):
    workflow = source_at(tmp_path / "workflow")
    baseline = source_at(tmp_path / "baseline")
    tasks = ("minicpm5-full", "lfm3-full", "minicpmv-full", "lfm-moe-full", "minicpm5-lora")
    for source in (workflow, baseline):
        manifest = source.with_name("manifest.json")
        write(manifest, {
            **report.read(manifest), "model": "gpt-6-luna", "runtime": {},
            "tasks": [{"id": task} for task in tasks], "repeats": 1,
            "timeout_seconds": 3600, "verifier_timeout_seconds": 1200, "pinned_files": [],
        })

    def result(verdict, seconds, tokens, *, complete=True):
        return {
            "verdict": verdict,
            "timing": {"candidate_status": "exited", "candidate_returncode": 0, "candidate_seconds": seconds},
            "usage": {
                "coverage": "complete" if complete else "partial",
                "by_model": {"gpt-6-luna": {"input_tokens": tokens, "output_tokens": tokens}},
            },
        }

    scored = result("pass", 100, 200)
    failed = result("fail", 999, 9999)
    for source, arm, outcomes in (
        (workflow, "mindspeed-workflow", [
            result("pass", 80, 50), result("pass", 60, 50, complete=False), failed,
            {"verdict": "missing"}, scored,
        ]),
        (baseline, "raw-codex", [scored, scored, scored, scored, failed]),
    ):
        write(source, {"matrix": [{"task_id": task, "results": {arm: outcome}}
                                  for task, outcome in zip(tasks, outcomes)]})

    result_text = report.markdown([("1.23", workflow)], {}, tmp_path / "delivery.md", baselines=[baseline])
    assert "| 1.23 | 原生 Agent | 全参 | 3/4 | 2 | 3 | 2 | -30.0%（2 题） | -75.0%（1 题） | -75.0%（1 题） |" in result_text
    assert "| 1.23 | 原生 Agent | LoRA | 1/1 | 1 | 0 | 0 | — | — | — |" in result_text

    older = report.read(baseline)
    for row in older["matrix"]:
        row["results"]["mindspeed-workflow"] = row["results"].pop("raw-codex")
    write(baseline, older)
    versions = [("1.24", workflow), ("1.23", baseline)]
    report_text = report.markdown(versions, {}, tmp_path / "delivery.md", reference_version="1.23")
    assert "| 1.24 | Workflow 1.23 | 全参 | 3/4 | 2 | 3 | 2 | -30.0%（2 题）" in report_text
    assert "| 1.23 | Workflow 1.23 |" not in report_text
    manifest = baseline.with_name("manifest.json")
    write(manifest, {**report.read(manifest), "model": "different-model"})
    with pytest.raises(ValueError, match="Workflow versions must match"):
        report.markdown(versions, {}, tmp_path / "delivery.md", reference_version="1.23")
