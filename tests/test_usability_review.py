"""Regression coverage for the first-user review (offline/simulated runtimes only)."""
import json
from pathlib import Path
import shutil

import pytest
import yaml

from cap_eval.cli import main
from cap_eval.planning import quickstart
from cap_eval.planning.profiles import config_path, load_software
from cap_eval.reporting.decision import decision_text
from cap_eval.reporting.report import observed_pair_outcomes, skill_activity, skill_note
from cap_eval.storage import EvalError


def demo(root):
    assert main(["init", str(root)]) == 0
    return root / "eval.yaml"


@pytest.mark.parametrize("mode", ["absolute", "relative", "python-flag", "root-placeholder"])
def test_missing_workflow_entry_is_preflight_failure(tmp_path, capsys, mode):
    project = tmp_path / "demo"
    path = demo(project)
    config = quickstart.load_mapping(path)
    missing = project / "missing file.py"
    value = str(missing) if mode in ("absolute", "python-flag") else "./missing file.py"
    if mode == "root-placeholder":
        value = "{root}/missing file.py"
    argv = ["python", *(["-u"] if mode == "python-flag" else []), value]
    config["candidates"][0]["command"] = argv
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    capsys.readouterr()
    assert main(["check", str(path), "--json"]) == 1
    info = json.loads(capsys.readouterr().out)
    assert any(i["field"] == "candidates[0].command" and "missing file.py" in i["message"]
               for i in info["issues"])
    out = tmp_path / "out"
    assert main(["run", str(path), "-o", str(out)]) == 1
    assert not out.exists()


def test_workflow_entry_validation_does_not_reject_inline_or_image_paths(tmp_path):
    base = tmp_path
    check = quickstart.workflow_command
    assert check(["python", "-c", "print(123)"], base, "command") == ["{python}", "-c", "print(123)"]
    assert check(["python", "-m", "existing.module"], base, "command") == ["{python}", "-m", "existing.module"]
    assert check(["python", "-"], base, "command") == ["{python}", "-"]
    assert check(["python", "/opt/runtime/example.py"], base, "command", container=True) == ["{python}", "/opt/runtime/example.py"]
    with pytest.raises(EvalError, match="does not exist"):
        check(["python", "missing.py"], base, "command", container=True)
    with pytest.raises(EvalError, match="does not exist"):
        check(["python", "{root}/missing.py"], base, "command", container=True)


def test_config_use_initializes_missing_file_without_overwriting_existing(capsys):
    path = config_path()
    assert not path.exists()
    assert main(["config", "use", "unknown-profile"]) == 1
    assert not path.exists()
    assert main(["config", "use", "local-codex"]) == 0
    data, exists = load_software()
    assert exists and data["default_profile"] == "local-codex"
    assert "local-claude" in data["profiles"]
    assert main(["config", "use", "local-claude"]) == 0
    assert load_software()[0]["default_profile"] == "local-claude"
    original = path.read_bytes()
    assert main(["config", "init"]) == 1
    assert path.read_bytes() == original


def test_standard_verifier_baseline_direction_and_exploratory_hint(tmp_path, capsys):
    # Legacy full YAML remains readable; deliberately declare the passing arm first.
    source = Path(__file__).resolve().parents[1] / "examples" / "workflow"
    project = tmp_path / "full"
    shutil.copytree(source, project, ignore=shutil.ignore_patterns("__pycache__"))
    config = project / "eval.yaml"
    config.write_text(yaml.safe_dump({
        "schema_version": 1, "model": "local", "timeout_seconds": 10,
        "candidates": [{"id": "workflow", "kind": "workflow", "artifact_ref": "example-workflow",
                        "entry": ["{python}", "{root}/workflow.py", "words"]},
                       {"id": "baseline", "artifact_ref": "example-baseline", "entry": ["{python}", "{root}/workflow.py", "lines"]}],
        "tasks": [{"id": "count-words", "prompt": "prompt.md", "workspace": "input",
                   "verifier": ["{python}", "{root}/verify.py"]}],
    }, sort_keys=False), encoding="utf-8")
    assert main(["check", str(config), "--json"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["tasks"][0]["verifier_kind"] == "script"
    assert info["tasks"][0]["verifier"] == "script · verify.py"
    out = tmp_path / "run"
    assert main(["run", str(config), "-o", str(out)]) == 0
    capsys.readouterr()
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert [c["id"] for c in report["candidates"]] == ["workflow", "baseline"]
    assert report["comparison_reference"] == "baseline"
    pair, = report["comparisons"]
    assert (pair["baseline"], pair["candidate"]) == ("baseline", "workflow")
    assert pair["completion_delta_percentage_points"] is None
    assert pair["observed_pairs"]["only_b_pass"] == [{"task_id": "count-words", "repeat": 1,
                                                      "a_verdict": "fail", "b_verdict": "pass"}]
    markdown = (out / "report-latest.md").read_text(encoding="utf-8")
    assert "逐题对照（实测）" in markdown and "仅 B 通过" in markdown
    assert "本机运行缺少独立隔离证据" in markdown

    assert main(["report", str(out), "--exploratory"]) == 0
    capsys.readouterr()
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    pair, = report["comparisons"]
    assert (pair["baseline"], pair["candidate"]) == ("baseline", "workflow")
    assert pair["completion_delta_percentage_points"] == 100.0
    markdown = (out / "report-latest.md").read_text(encoding="utf-8")
    assert "B−A" in markdown and "100.00 个百分点" in markdown
    assert "-100.00 个百分点" not in markdown

    args = ["compare", "--arm", f"a={out}:baseline", "--arm", f"b={out}:workflow"]
    assert main(args) == 2
    captured = capsys.readouterr()
    assert "--exploratory" in captured.err and captured.out
    assert main([*args, "--exploratory"]) == 0
    comparison = capsys.readouterr().out
    assert "## 重复试验" not in comparison and "Wilson" not in comparison
    assert "对照占优" not in comparison and "基线占优" not in comparison
    assert "100.00 个百分点（探索性）" in comparison


def test_observed_pairs_do_not_turn_missing_or_failed_verification_into_failures():
    matrix = [{"task_id": "same", "repeat": i, "results": {"a": {"verdict": a}, "b": {"verdict": b}}}
              for i, (a, b) in enumerate([
                  ("pass", "pass"), ("pass", "fail"), ("fail", "pass"), ("fail", "fail"),
                  ("pass", "verification_error"), ("pending", "fail"), ("infra_error", "pass"),
                  ("fail", "missing")], 1)]
    groups = observed_pair_outcomes(matrix, "a", "b")
    assert [r["repeat"] for r in groups["both_pass"]] == [1]
    assert [r["repeat"] for r in groups["only_a_pass"]] == [2]
    assert [r["repeat"] for r in groups["only_b_pass"]] == [3]
    assert [r["repeat"] for r in groups["both_fail"]] == [4]
    assert [r["repeat"] for r in groups["unpaired"]] == [5, 6, 7, 8]


def test_default_demo_shows_normal_failure_and_stderr(tmp_path, capsys):
    config = demo(tmp_path / "demo")
    capsys.readouterr()
    out = tmp_path / "run"
    assert main(["check", str(config), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["tasks"][0]["verifier"] == "script · verify.py"
    assert main(["run", str(config), "-o", str(out)]) == 0
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    # Neither independent workflow declares a baseline; the pair is explicitly A/B.
    assert report["comparison_reference"] is None
    pair, = report["comparisons"]
    assert pair["observed_pairs"]["only_a_pass"][0]["task_id"] == "count-words"
    text = (out / "report-latest.md").read_text(encoding="utf-8")
    assert "## 失败与异常明细" in text
    assert "Expected 3 words, got 1" in text
    task_table = text.split("## 任务和轮次", 1)[1].split("## 失败与异常明细", 1)[0]
    assert "Expected 3 words, got 1" in task_table and "record.json" in task_table
    assert "candidate.stderr.log" in text


def test_abnormal_candidate_is_reported_without_claiming_efficiency(tmp_path, capsys):
    config = demo(tmp_path / "demo")
    (config.parent / "workflow.py").write_text("raise RuntimeError('candidate crash fixture')\n", encoding="utf-8")
    capsys.readouterr()
    out = tmp_path / "run"
    assert main(["run", str(config), "-o", str(out)]) == 0
    streams = capsys.readouterr()
    assert "exited with code 1" in streams.err and "candidate.stderr.log" in streams.err
    assert "Most passed trials" not in streams.err and "Lowest raw total time" not in streams.err
    text = (out / "report-latest.md").read_text(encoding="utf-8")
    assert "候选退出码 1" in text and "candidate.stderr.log" in text
    assert "尚无已通过的试次" in text
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert all(c["failed_runs"] == c["valid_runs"] == 1 for c in report["candidates"])


def test_prepared_report_is_plan_not_empty_usage_tables(tmp_path):
    config = demo(tmp_path / "demo")
    out = tmp_path / "run"
    assert main(["run", str(config), "-o", str(out), "--prepare-only"]) == 0
    text = (out / "report-latest.md").read_text(encoding="utf-8")
    assert "尚无已记录试次" in text
    assert "2 个候选 × 1 道题 × 1 轮" in text
    assert "| 候选 |" not in text and "## 已观测模型用量" not in text


def test_skill_measurement_unknown_is_not_zero():
    unknown = {"activation": {"installation": {"harness": "codex"}, "trigger_status": "unknown", "invocations": None}}
    confirmed = {"activation": {"installation": {"harness": "claude-code"}, "trigger_status": "confirmed", "invocations": 2}}
    assert "未跟踪" in skill_note(skill_activity([unknown]))
    assert "共确认 0 次" not in skill_note(skill_activity([unknown]))
    stats = skill_activity([unknown, confirmed])
    assert stats["unconfirmed_trials"] == 1 and stats["confirmed_invocations"] == 2
    note = skill_note(stats)
    assert "共确认 2 次" in note and "其余轮次未获调用确认" in note


def test_only_marks_unexecuted_candidate_and_preserves_raw_slots(tmp_path, capsys):
    config = demo(tmp_path / "demo")
    out = tmp_path / "run"
    capsys.readouterr()
    assert main(["run", str(config), "-o", str(out), "--only", "workflow"]) == 0
    streams = capsys.readouterr()
    assert "line-count-control: not run (1 trials planned)" in streams.err
    assert "line-count-control: 0/1 passed" not in streams.err
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    result = report["matrix"][0]["results"]["line-count-control"]
    assert result["verdict"] == "missing" and result["attempts"] == 0
    text = (out / "report-latest.md").read_text(encoding="utf-8")
    assert result["reason"] == "未被 --only 选中"
    assert "outside --only selection" in streams.err
    assert "未被 --only 选中" in text
    assert text.count("| line-count-control | 未被 --only 选中 |") >= 2
    assert "**line-count-control**：未被 --only 选中" in text
    assert "| line-count-control | 0/1" not in text


def test_multiple_repeats_distinguish_reliability_from_any_pass(tmp_path):
    config_path = demo(tmp_path / "demo")
    config = quickstart.load_mapping(config_path)
    config["repeats"] = 4
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    (config_path.parent / "verify.py").write_text(
        "import json, os\nfrom pathlib import Path\n"
        "passed = os.environ['CAP_EVAL_CANDIDATE_ID'] == 'workflow' or int(os.environ['CAP_EVAL_REPEAT']) % 2 == 0\n"
        "Path(os.environ['CAP_EVAL_VERDICT_FILE']).write_text(json.dumps({'verdict': 'pass' if passed else 'fail'}))\n",
        encoding="utf-8",
    )
    out = tmp_path / "run"
    assert main(["run", str(config_path), "-o", str(out)]) == 0
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    good, flaky = report["single_run_decision"]["rows"]
    assert (good["passed"], good["tasks_passed"], good["tasks_all_passed"]) == (4, 1, 1)
    assert (flaky["passed"], flaky["tasks_passed"], flaky["tasks_all_passed"]) == (2, 1, 0)
    text = (out / "report-latest.md").read_text(encoding="utf-8")
    assert "**workflow**：通过试次 4/4，有效验收 4 次；每轮均通过的题目 1/1" in text
    assert "**line-count-control**：通过试次 2/4，有效验收 4 次；每轮均通过的题目 0/1" in text
    assert "第 1 名" not in text and "第 2 名" not in text


def test_large_report_groups_repeated_failures_and_keeps_all_measured_metrics(tmp_path, capsys):
    path = demo(tmp_path / "demo")
    task = path.parent / "tasks" / "count-words"
    for i in range(25):
        shutil.copytree(task, task.parent / f"words-{i:02d}")
    out = tmp_path / "run"
    capsys.readouterr()
    assert main(["run", str(path), "-o", str(out)]) == 0
    streams = capsys.readouterr()
    text = (out / "report-latest.md").read_text(encoding="utf-8")
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert len(report["matrix"]) == 26
    assert all(row["results"]["line-count-control"]["verdict"] == "fail" for row in report["matrix"])
    assert all(row["results"]["line-count-control"]["metrics"] == {"reported_count": 1} for row in report["matrix"])
    assert not report["single_run_decision"]["time_leaders"]
    assert "Lowest raw total time" not in streams.err and "第 1 名" not in text
    assert text.count("Expected 3 words, got 1") == 1
    assert "fail，26 个试次" in text and "另 14 个试次" in text
    assert text.count("原因见 F1") == 26
    assert text.count("| reported\\_count |") == 52
    assert "| words-24 | 1 | line-count-control | reported\\_count | 1 |" in text
    assert "words-24/line-count-control/1/attempt-0001/record.json" in text
    assert "candidate.stderr.log" in text
    from cap_eval.reporting.crossrun import compare_runs, comparison_markdown
    crossrun = comparison_markdown(compare_runs(
        [f"a={out}:line-count-control", f"b={out}:workflow"], exploratory=True))
    assert "全部 26 题；正式配对条件：" in crossrun
    assert crossrun.count("计量条件：") <= 1
    assert "Wilson" not in crossrun


def test_missing_verdict_with_empty_stderr_gives_actionable_contract(tmp_path, capsys):
    path = demo(tmp_path / "demo")
    (path.parent / "verify.py").write_text("print('Verifier ran but wrote no verdict')\n", encoding="utf-8")
    capsys.readouterr()
    out = tmp_path / "run"
    assert main(["run", str(path), "-o", str(out)]) == 2
    stderr = capsys.readouterr().err
    assert "CAP_EVAL_VERDICT_FILE" in stderr and "An exit code alone is not a verdict" in stderr
    assert "stderr (empty)" in stderr and "verifier.stdout.log" in stderr
    assert "original record" in stderr and "record.json" in stderr


def test_mixed_legacy_and_unified_has_migration_hint(tmp_path, capsys):
    path = demo(tmp_path / "demo")
    config = quickstart.load_mapping(path)
    config.update(skills=["./existing-skill"], baseline=True)
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    capsys.readouterr()
    assert main(["check", str(path), "--json"]) == 1
    messages = " ".join(i["message"] for i in json.loads(capsys.readouterr().out)["issues"])
    assert "Do not mix legacy and unified YAML" in messages
    assert "candidates" in messages and "kind: skill" in messages and "reference: raw-agent" in messages
