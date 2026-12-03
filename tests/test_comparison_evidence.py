import importlib.util
import json
from pathlib import Path

import pytest
import yaml

from cap_eval.cli import main
from cap_eval.planning.config import build_plan, load_plan, prepare_run
from cap_eval.reporting.conditions import assess, task_conditions
from cap_eval.reporting.crossrun import compare_runs, merge_evidence, pareto_outcome
from cap_eval.reporting.report import build_report, markdown
from cap_eval.storage import read_json, write_json
from cap_eval.reporting.task_stats import task_sign_test
from cap_eval.execution.trials import Slot, attempt_path, execution_order, record_identity
from cap_eval.accounting.usage import observation, usage_result


def write_case(root):
    (root / "fixture").mkdir()
    (root / "prompt").write_text("Deliver an answer.", encoding="utf-8")
    (root / "entry.py").write_text("pass", encoding="utf-8")
    (root / "rates.json").write_text(json.dumps({"version": 1, "as_of": "2026-12-01", "providers": {
        "lab": {"source": "fixture", "currency": "USD", "models": {name: [
            {"tier": tier, "input": rate, "cache_read": rate, "cache_write": rate, "output": rate}
            for tier, rate in (("standard", unit), ("priority", unit*2))] for name, unit in (("main", 1), ("small", 0.5))}}}}))
    config = {"schema_version": 1, "model": "main", "pricing": "rates.json", "timeout_seconds": 30, "infra_retries": 1,
              "candidates": [{"id": c, "entry": ["{python}", "{root}/entry.py"], "artifact_ref": c} for c in ("old", "new")],
              "tasks": [{"id": "task", "workspace": "fixture", "prompt": "prompt"}]}
    path = root / "eval.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return path


def sample(model, tokens, tier="standard"):
    return observation(model, input_value=tokens, output=0, inclusive=True, cache_read=tokens//2,
                       cache_write=0, scope="request", provider="lab", service_tier=tier)


def entry(arm, rows, verdict="pass"):
    return {"candidate_id": arm, "task_id": "task", "repeat": 1, "verdict": verdict,
            "usage": usage_result("gateway", rows, complete=True),
            "isolation": {"engine": "docker", "verifier": "separate-container", "image": "sha256:" + "a"*64},
            "execution": {"status": "exited", "returncode": 0, "duration_seconds": 2}}


def import_records(config, run, rows):
    assert main(["run", str(config), "-o", str(run), "--prepare-only"]) == 0
    envelope = run.parent / (run.name + "-import.json")
    envelope.write_text(json.dumps({"manifest_fingerprint": read_json(run/"manifest.json")["fingerprint"], "records": rows}))
    assert main(["import", str(run), str(envelope)]) == 0


def test_crossrun_counts_retries_checks_tiers_and_allows_model_routing(tmp_path, monkeypatch):
    config = write_case(tmp_path)
    base = tmp_path / "base"
    import_records(config, base, [entry("old", [sample("main", 1100)])])
    monkeypatch.setattr("cap_eval.planning.config.platform.python_version", lambda: "different-launcher")
    for name, rows in [
        ("retry", [entry("new", [sample("main", 2200)], "infra_error"), entry("new", [sample("main", 1100)])]),
        ("multi", [entry("new", [sample("main", 500), sample("small", 200)])]),
        ("tier", [entry("new", [sample("main", 1100, "priority")])]),
    ]:
        run = tmp_path / name
        import_records(config, run, rows)
        result = compare_runs([f"baseline={base}:old", f"trial={run}:new"], exploratory=True)
        row, = result["comparisons"][0]["tasks"]
        if name == "retry":
            assert result["status"] == "exploratory" and row["effective_token_delta"] == 0
            assert row["token_delta"] == 2200 and row["cost_delta"]["delta"] == "0.0022"
            total = result["evidence"]["trial"]["task"]["all_attempts"]
            assert total["cost_per_pass"] == {"USD": "0.0033"} and total["seconds_per_pass"] == 4
        elif name == "multi":
            assert result["status"] == "exploratory" and row["pass_delta_pp"] == 0
            assert row["token_delta"] is None and row["cost_delta"]["delta"] == "-0.0005"
        else:
            assert result["status"] == "incompatible" and "service_tier" in row["incompatible"]
            assert row["cost_delta"] is None
    amended = yaml.safe_load(config.read_text())
    amended["infra_retries"] = 2
    config.write_text(yaml.safe_dump(amended))
    changed = tmp_path / "budget"
    import_records(config, changed, [entry("new", [sample("main", 1100)])])
    assert "infra_retries" in compare_runs([f"a={base}:old", f"b={changed}:new"])["comparisons"][0]["tasks"][0]["incompatible"]


def test_balanced_order_rotates_each_candidate_across_first_position(tmp_path):
    config = write_case(tmp_path)
    raw = yaml.safe_load(config.read_text())
    raw["repeats"] = 3
    raw["candidates"].append({**raw["candidates"][0], "id": "third"})
    raw["tasks"].append({**raw["tasks"][0], "id": "other"})
    config.write_text(yaml.safe_dump(raw))
    order = list(execution_order(load_plan(config).manifest))
    assert len(set(order)) == 18
    assert {next(s.candidate_id for s in order if s.task_id == "task" and s.repeat == i) for i in (1,2,3)} == {"old","new","third"}
    assert order[0].task_id != order[1].task_id


def test_extra_retries_and_degraded_delivery_cannot_claim_a_merge_win(tmp_path):
    manifest = load_plan(write_case(tmp_path)).manifest
    task, = manifest["tasks"]
    row = {**entry("old", [sample("main", 1100)]), "timing": {"candidate_seconds": 2},
           "source": "run", "attempts": 3, "jobs": 1}
    left = task_conditions(manifest, task, [row], manifest["pricing"])
    assert "retry_budget_exceeded" in left["gaps"]
    def guarded(cli):
        receipt = {**row["isolation"], "docker_host": {"kernel": "fixture"}, "web_search": f"disabled-by-{cli}-cli"}
        return task_conditions(manifest, task, [{**row, "attempts": 1, "isolation": receipt}], manifest["pricing"])
    assert assess(guarded("codex"), guarded("claude")) == ([], [])
    base = {"outcomes": {"passed": 2, "valid": 2, "pass_rate": 1, "clean_passes": 2,
                         "degraded_passes": 0, "unknown_delivery_passes": 0},
            "all_attempts": {"cost_per_pass": {"USD": "1"}, "seconds_per_pass": 10}}
    new = {"outcomes": {**base["outcomes"], "clean_passes": 0, "degraded_passes": 2},
           "all_attempts": {"cost_per_pass": {"USD": "0.1"}, "seconds_per_pass": 2}}
    change = {"evidence_grade":"controlled", "task_id":"task", "change":"unchanged",
              "cost_delta":{"currency":"USD"}, "meter_limitations":[]}
    change["pareto"] = pareto_outcome(change, base, new)
    assert change["pareto"] == "tradeoff"
    assert merge_evidence([change], {"task":base}, {"task":new})["status"] == "degraded_delivery"
    assert pareto_outcome({**change, "meter_limitations":["client_metering"]}, base, new) == "insufficient_evidence"


def run_record(arm, *, tokens=1000, metrics=None, **override):
    record = entry(arm, [sample("main", tokens)])
    record.update(source="run", jobs=1, evidence=[], verification={"evidence_trust": "independent", "metrics": metrics or {}})
    record["isolation"].update(docker_host={"kernel": "fixture"}, network="relay", web_search="disabled")
    return {**record, **override}


def controlled_archive(tmp_path, old, new, metrics=None, *, dynamic=False):
    config = write_case(tmp_path)
    raw = yaml.safe_load(config.read_text())
    raw["repeats"] = len(old)
    raw["tasks"][0]["verifier"] = ["{python}", "{root}/entry.py"]
    if metrics is not None:
        raw["tasks"][0]["metrics"] = metrics
    config.write_text(yaml.safe_dump(raw), encoding="utf-8")
    if dynamic:
        (tmp_path / "verify.py").write_text("pass", encoding="utf-8")
        raw["tasks"][0].update(cards=2, verifier=["{python}", "{root}/verify.py"])
        plan = build_plan(raw, tmp_path, compact={"scheduler": "dynamic-v1"})
    else:
        plan = load_plan(config)
    run = tmp_path / "run"
    run.mkdir()
    prepare_run(plan, run)
    for arm, repeats in (("old", old), ("new", new)):
        for repeat, records in enumerate(repeats, 1):
            slot = Slot("task", arm, repeat)
            for index, record in enumerate(records, 1):
                directory = attempt_path(run, slot, index)
                directory.mkdir(parents=True)
                write_json(directory / "record.json", {**record, **record_identity(plan.manifest, slot, index)})
    return run, plan.manifest


def both_comparisons(run, manifest, *, exploratory=False):
    single = build_report(run, manifest, exploratory=exploratory)
    cross = compare_runs([f"old={run}:old", f"new={run}:new"], exploratory=exploratory)
    return single["comparisons"][0], cross["comparisons"][0]


def placed_record(arm, host, indexes, *, driver="550", kernel="fixture", lease_id="first", **changes):
    record = run_record(arm, **changes)
    device_ids = [f"{host}-gpu-{i}" for i in indexes]
    record["resource_allocation"] = {
        "host": host, "lease_id": lease_id, "cards": [
            {"id": device_id, "index": i, "vendor": "nvidia", "model": "GPU A", "driver": driver}
            for i, device_id in zip(indexes, device_ids)
        ],
        "visibility": {"CUDA_VISIBLE_DEVICES": ",".join(device_ids)},
    }
    record["isolation"].update(
        devices=device_ids, host_mode="ssh", remote_host_sha256=host,
        docker_host={"daemon_id_sha256": host.removeprefix("worker-") * 64, "architecture": "aarch64",
                     "cpus": 64, "memory_bytes": 2**38, "kernel": kernel, "server_version": "26.1"},
    )
    return record


@pytest.mark.parametrize(("change", "conflict"), [
    ("matched", None),
    ("matched_after_retry", None),
    ("different_cards", "observed_placement"),
    ("swapped_repeats", "observed_placement"),
    ("different_daemon", "observed_placement"),
    ("different_driver", "observed_hardware"),
    ("different_retry_driver", "observed_hardware"),
    ("different_kernel", "observed_isolation"),
    ("missing_device", "resource_allocation_unrecorded"),
    ("missing_repeat", "resource_pairing_unrecorded"),
])
def test_dynamic_comparison_pairs_exact_placements_and_checks_equivalent_hardware(tmp_path, change, conflict):
    assignments = [("worker-a", (0, 1)), ("worker-b", (2, 3))]
    other = assignments[::-1] if change == "swapped_repeats" else assignments
    old = [[placed_record("old", host, cards)] for host, cards in assignments]
    new = [[placed_record("new", host, cards, lease_id="second")] for host, cards in other]
    if change == "different_cards":
        new[1][0] = placed_record("new", "worker-b", (4, 5))
    elif change in ("matched_after_retry", "different_retry_driver"):
        driver = "551" if change == "different_retry_driver" else "550"
        new[1].insert(0, placed_record("new", "worker-a", (4, 5), driver=driver, verdict="infra_error"))
    elif change == "different_daemon":
        new[1][0]["isolation"]["docker_host"]["daemon_id_sha256"] = "c" * 64
    elif change == "different_driver":
        old[1][0] = placed_record("old", *assignments[1], driver="551")
        new[1][0] = placed_record("new", *assignments[1], driver="551")
    elif change == "different_kernel":
        old[1][0] = placed_record("old", *assignments[1], kernel="other")
        new[1][0] = placed_record("new", *assignments[1], kernel="other")
    elif change == "missing_device":
        del new[1][0]["resource_allocation"]["cards"][0]["id"]
    elif change == "missing_repeat":
        new[1] = []

    run, manifest = controlled_archive(tmp_path, old, new, dynamic=True)
    for pair in both_comparisons(run, manifest):
        row, = pair["tasks"]
        if conflict is None:
            assert row["evidence_grade"] == "controlled"
        elif change in ("missing_device", "missing_repeat"):
            assert conflict in row["limitations"] and row["evidence_grade"] != "controlled"
        else:
            assert conflict in row["incompatible"] and row["evidence_grade"] == "incompatible"


@pytest.mark.parametrize(("change", "field", "expected"), [
    ({"source": "import"}, "limitations", "external_judgment"),
    ({"jobs": 4}, "incompatible", "jobs"),
    ({"execution": {"agent_wall_seconds": 1, "duration_seconds": 2}}, "incompatible", "timing_basis"),
    ({"isolation": {"engine": "docker", "image": "sha256:" + "c"*64, "verifier": "separate-container",
                    "docker_host": {"kernel": "other"}}}, "incompatible", "observed_isolation"),
])
def test_all_attempts_control_single_and_crossrun_decisions(tmp_path, change, field, expected):
    retry = run_record("new", verdict="infra_error", **change)
    run, manifest = controlled_archive(tmp_path, [[run_record("old")]], [[retry, run_record("new")]])
    for pair in both_comparisons(run, manifest, exploratory=True):
        row, = pair["tasks"]
        assert expected in row[field] and row["evidence_grade"] != "controlled"
        assert row["pareto"] == "insufficient_evidence" and pair["assessment"]["task_sign_test"] is None


@pytest.mark.parametrize("source", ["request", "unreported"])
def test_unconfirmed_model_never_produces_a_formal_token_or_cost_difference(tmp_path, source):
    guess = {**sample("main", 200), "model_source": source}
    usage = usage_result("openai_gateway", [guess], complete=True)
    run, manifest = controlled_archive(tmp_path, [[run_record("old")]], [[run_record("new", usage=usage)]])
    for exploratory in (False, True):
        for pair in both_comparisons(run, manifest, exploratory=exploratory):
            row, = pair["tasks"]
            assert "actual_model_unconfirmed" in row["meter_limitations"]
            assert row["cost_delta"] is None and row["token_delta"] is None
            assert row["pareto"] == "insufficient_evidence"
    report = build_report(run, manifest)
    result = report["candidates"][1]["all_attempts"]["usage"]
    assert result["observed_total_tokens"] == 200 and result["observed_models"] == []
    assert result["unconfirmed_models"] == ["main"] and "缺少实测模型" in markdown(report)
    assert report["candidates"][1]["pricing"]["estimated"]["total"] is None


def test_docker_adapter_and_native_benchflow_conditions(tmp_path):
    manifest = load_plan(write_case(tmp_path)).manifest
    task, = manifest["tasks"]
    row = {**run_record("old"), "timing": {"candidate_seconds": 2}}
    base = row["isolation"]
    def conditions(task, isolation, *, verification=None, plan=manifest):
        return task_conditions(plan, task, [{**row, **(verification or {}), "isolation": isolation}], plan["pricing"])
    assert "docker_host_unrecorded" in conditions(task, {k:v for k,v in base.items() if k != "docker_host"})["gaps"]
    assert "forwarded_env_unverified" in conditions(task, {**base, "forwarded_env":["EVAL_MODE"]})["gaps"]
    adapter = {**task, "adapter": "custom"}
    assert conditions(adapter, base)["gaps"] == conditions(task, base)["gaps"]
    assert "host_dependencies_unrecorded" in conditions(adapter, {**base, "host_dependencies": {"coverage": "partial"}})["gaps"]
    receipt = {**base, "host_dependencies": {"coverage": "complete"}}
    mixed = {"evidence_trust": "mixed", "launch_evidence_source": "custom-domain-probe"}
    independent = {"evidence_trust": "independent", "launch_evidence_source": "submission_worker"}
    assert "mixed_verifier" in conditions(adapter, receipt, verification=mixed)["gaps"]
    assert "mixed_verifier" not in conditions(adapter, receipt, verification=independent)["gaps"]
    native = {**task, "backend":"benchflow", "benchflow_target":{"sha256":"a"*64}}
    receipt = {"engine":"benchflow-docker","verifier":"separate","image":"sha256:"+"b"*64}
    x = conditions(native, receipt)
    y = conditions(native, receipt, plan={**manifest, "verifier_timeout_seconds":999, "adapter_overhead_seconds":500})
    assert x["verifier_timeout_basis"] == "benchflow_target" and assess(x, y) == ([], [])
    other = conditions({**native,"benchflow_target":{"sha256":"c"*64}}, receipt)
    assert "inputs" in assess(x, other)[0]


@pytest.mark.parametrize("missing", [False, True])
def test_declared_metrics_require_complete_controlled_valid_repeats(tmp_path, missing):
    old = [[run_record("old", metrics={"score":v, "error":e, "other":8})] for v,e in ((50,1), (70,3))]
    new = [[run_record("new", metrics={"score":60,"error":2,"other":0})],
           [run_record("new", metrics={"score":80} if missing else {"score":80,"error":6})]]
    run, manifest = controlled_archive(tmp_path, old, new, {"score":"higher","error":"lower"})
    for pair in both_comparisons(run, manifest):
        row, = pair["tasks"]
        delta = row["metric_changes"]
        assert set(delta) == {"score","error"} and delta["score"]["change"] == "improved"
        assert delta["score"]["baseline_median"] == 60 and delta["score"]["candidate_median"] == 70
        if missing:
            assert delta["error"]["change"] == "incomplete" and row["pareto"] == "insufficient_evidence"
            assert pair["assessment"]["status"] == "incomplete_metrics"
        else:
            assert row["pareto"] == "tradeoff" and delta["error"]["change"] == "regressed"
            assert pair["assessment"]["status"] == "observed_regressions"
            assert pair["assessment"]["metric_regressions"] == {"task":["error"]}
    assert "预先指定的指标" in markdown(build_report(run, manifest))


def test_exact_sign_test_counts_only_controlled_tasks():
    def result(change):
        return {"evidence_grade":"controlled", "change":change, "baseline_planned":2, "candidate_planned":2}
    rows = [result(change) for change in ["improved"]*3 + ["regressed"] + ["unchanged"]*2]
    assert task_sign_test(rows) == {"improved_tasks":3, "regressed_tasks":1, "tied_tasks":2, "p_two_sided":0.625}
    assert task_sign_test([*rows, {**rows[0], "evidence_grade":"exploratory"}]) is None
    assert task_sign_test([*rows, {**rows[0], "candidate_planned":3}]) is None
    assert task_sign_test([result("unchanged")]) is None


def test_metrics_include_failed_acceptance_and_remain_descriptive_for_imports(tmp_path):
    old = [[run_record("old", metrics={"quality":10})] for _ in range(2)]
    new = [[run_record("new", verdict="fail", metrics={"quality":0})], [run_record("new", metrics={"quality":12})]]
    run, manifest = controlled_archive(tmp_path, old, new, {"quality":"higher"})
    for pair in both_comparisons(run, manifest):
        row, = pair["tasks"]
        assert row["metric_changes"]["quality"]["candidate_median"] == 6
        assert pair["assessment"]["task_sign_test"]["regressed_tasks"] == 1
    path = attempt_path(run, Slot("task", "new", 1), 1) / "record.json"
    write_json(path, {**read_json(path), "source":"import"})
    for pair in both_comparisons(run, manifest, exploratory=True):
        row, = pair["tasks"]
        assert row["metric_changes"]["quality"]["change"] == "unassessed"
        assert pair["assessment"]["metric_regressions"] == {} and pair["assessment"]["task_sign_test"] is None


def test_fsdp_report_keeps_versions_and_rebased_evidence(tmp_path):
    filename = Path(__file__).resolve().parents[1] / "benchmarks/fsdp-onboarding/report.py"
    spec = importlib.util.spec_from_file_location("fsdp_delivery_report", filename)
    report = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(report)
    sources = []
    for version, arm, verdict in (("v1", "raw-codex", "pass"), ("v2", "mindspeed-workflow", "infra_error"),
                                  ("v3", "raw-codex", "fail")):
        run = tmp_path / version
        run.mkdir()
        manifest = run / "manifest.json"
        manifest.write_text(json.dumps({"environment": {"evaluation_protocol": "post-delivery"},
                                        "candidates": [{"id": arm, "artifact_ref": version}]}))
        (run / "execution-scope.json").write_text(json.dumps({"selected": [arm]}))
        record = run / "record.json"
        record.write_text(json.dumps({"candidate_id": arm, "task_id": "lfm3-full", "manifest_fingerprint": version,
                                      "repeat": 1, "attempt": 1, "execution_id": version}))
        output = tmp_path / f"{version}-offline.json"
        values = {a: {"verdict":"missing"} for a in ("raw-codex", "mindspeed-workflow")}
        values[arm] = {"verdict":verdict, "record":record.as_uri()}
        output.write_text(json.dumps({"matrix":[{"task_id":"lfm3-full","repeat":1,"results":values}],
                                      "source_manifest_uri":manifest.as_uri()}))
        sources.append((version, output))
    result = report.markdown([*sources, ("duplicate", sources[0][1])], {}, tmp_path/"out.md")
    assert result.count("全参 1/1 通过") == 1 and "全参 0/1 通过" in result
    assert "全参 0/0 通过（计划 1，环境故障 1" in result
    assert "原生 Agent v1" in result and "原生 Agent v3" in result and "原生 Agent v2" not in result
    assert "file%3A" not in result and "duplicate" not in result


def test_single_tier_model_omitting_service_tier_keeps_formal_cost_and_pareto(tmp_path):
    old_obs = observation("glm-5.3", input_value=1000, output=100, inclusive=True, cache_read=500, cache_write=0,
                          scope="request", provider="single")
    new_obs = observation("glm-5.3", input_value=600, output=100, inclusive=True, cache_read=400, cache_write=0,
                          scope="request", provider="single")
    old_rec = run_record("old", usage=usage_result("anthropic_gateway", [old_obs], complete=True))
    new_rec = run_record("new", usage=usage_result("anthropic_gateway", [new_obs], complete=True))
    run, manifest = controlled_archive(tmp_path, [[old_rec], [old_rec]], [[new_rec], [new_rec]])
    single_prices = {"version": 1, "as_of": "2026-12-01", "providers": {
        "single": {"source": "fixture", "currency": "CNY", "models": {
            "glm-5.3": [{"input": 8, "cache_read": 2, "cache_write": 8, "output": 28}],
        }}}}
    single = build_report(run, manifest, prices=single_prices)["comparisons"][0]
    cross = compare_runs([f"old={run}:old", f"new={run}:new"], prices=single_prices)["comparisons"][0]
    for pair in (single, cross):
        row, = pair["tasks"]
        assert "service_tier_unrecorded" not in row["meter_limitations"]
        assert row["cost_delta"] is not None and row["cost_delta"]["currency"] == "CNY"
        assert row["pareto"] == "candidate_dominates"


def test_exploratory_mode_provides_labeled_regressions_pareto_and_arm_summary(tmp_path):
    from cap_eval.reporting.crossrun import comparison_markdown

    old_rec = run_record("old", tokens=2000, verification={"evidence_trust": "cooperative", "metrics": {"quality": 10}})
    new_rec = run_record("new", tokens=1000, verification={"evidence_trust": "cooperative", "metrics": {"quality": 12}})
    run, manifest = controlled_archive(tmp_path, [[old_rec], [old_rec]], [[new_rec], [new_rec]], {"quality": "higher"})
    strict = compare_runs([f"old={run}:old", f"new={run}:new"], exploratory=False)
    assert strict["comparisons"][0]["assessment"]["status"] == "insufficient_evidence"
    assert strict["comparisons"][0]["tasks"][0]["cost_delta"] is None
    assert "exploratory_assessment" not in strict["comparisons"][0]

    exp = compare_runs([f"old={run}:old", f"new={run}:new"], exploratory=True)
    pair = exp["comparisons"][0]
    row, = pair["tasks"]
    # Formal fields stay conservative; exploratory fields surface actionable signals.
    assert row["pareto"] == "insufficient_evidence"
    assert row["exploratory_pareto"] == "candidate_dominates"
    assert row["metric_changes"]["quality"]["change"] == "unassessed"
    assert row["metric_changes"]["quality"]["exploratory_change"] == "improved"
    assert pair["exploratory_assessment"]["assessed_tasks"] == 1
    assert pair["exploratory_assessment"]["regressions"] == []
    text = comparison_markdown(exp)
    assert "## 各候选跨题汇总（共同可比题）" in text
    assert "探索性视图" in text and "对照占优（探索性）" in text


def test_trial_prefix_handles_utf8_bom_cleanly(tmp_path):
    from cap_eval.execution.runner import prepare_attempt

    config = write_case(tmp_path)
    (tmp_path / "prompt").write_bytes(b"\xef\xbb\xbfHello prompt")
    raw = yaml.safe_load(config.read_text())
    raw["cache_policy"] = "trial_prefix"
    config.write_text(yaml.safe_dump(raw))
    plan = load_plan(config)
    run = tmp_path / "run"
    run.mkdir()
    prepare_run(plan, run)
    attempt = tmp_path / "attempt"
    attempt.mkdir()
    ctx = prepare_attempt(run, attempt, plan.manifest["tasks"][0], plan, Slot("task", "old", 1), plan.manifest["candidates"][0])
    content = ctx.prompt.read_bytes()
    assert b"\xef\xbb\xbf" not in content
    assert content.decode("utf-8").startswith("[CapEval trial ")
    assert content.decode("utf-8").endswith("Hello prompt")
    assert ctx.cache_key and ctx.cache_key.startswith("capeval-")


def test_confirmed_prelaunch_retry_preserves_scoring_conditions_and_retry_accounting(tmp_path):
    retry = run_record("new", verdict="infra_error", isolation=None,
                       execution={"status": "start_error", "candidate_started": False, "duration_seconds": 4})
    run, manifest = controlled_archive(tmp_path, [[run_record("old")]], [[retry, run_record("new")]])
    for pair in both_comparisons(run, manifest):
        row, = pair["tasks"]
        assert row["evidence_grade"] == "controlled"
    cross = compare_runs([f"old={run}:old", f"new={run}:new"])
    result = cross["evidence"]["new"]["task"]["all_attempts"]
    assert result["attempts"] == 2 and result["infra_attempts"] == 1
    assert result["prelaunch_seconds"] == 4


def test_multi_arm_summary_requires_tasks_comparable_across_all_arms():
    from cap_eval.reporting.crossrun import _arm_summary_rows

    pair = {"tasks": [{"task_id": "task", "incompatible": []}]}
    other = {"tasks": [{"task_id": "task", "incompatible": ["inputs"]}]}
    # Empty evidence keeps this test focused on selection and the displayed header.
    assert _arm_summary_rows({"comparisons": [pair, other], "evidence": {}}) == []


def test_confirmed_zero_cost_is_a_tie_under_the_mixed_currency_catalog(tmp_path):
    from cap_eval.execution.trials import unstarted_usage

    free = {**unstarted_usage(), "source": "host-offline-check"}
    old = run_record("old", usage=free)
    new = run_record("new", usage=free)
    run, manifest = controlled_archive(tmp_path, [[old]], [[new]])
    # Exercise the built-in mixed-currency price book through both reporting entry points.
    from cap_eval.accounting.pricing import load_prices
    from cap_eval.reporting.crossrun import comparison_markdown
    from cap_eval.reporting.report import markdown
    from pathlib import Path

    prices = load_prices(Path(__file__).resolve().parents[1] / "cap_eval/accounting/official-prices.json")
    result = build_report(run, manifest, prices=prices)
    comparison = compare_runs([f"old={run}:old", f"new={run}:new"], prices=prices)
    for report in (result, comparison):
        row, = report["comparisons"][0]["tasks"]
        assert row["cost_delta"] == {"currency": None, "delta": "0", "percent": None}
        assert row["pareto"] == "tied"
    assert "0（双方为零）" in markdown(result)
    assert "0（双方为零）" in comparison_markdown(comparison)
