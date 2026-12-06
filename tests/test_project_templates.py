from pathlib import Path
import pytest

from cap_eval.cli import main
from cap_eval.planning.config import load_mapping
from cap_eval.planning.quickstart import preflight


@pytest.mark.parametrize('template', ['script', 'agent', 'hybrid'])
def test_init_template(tmp_path, template):
    target = tmp_path / template
    assert main(['init', str(target), '--template', template]) == 0
    config = load_mapping(target / 'eval.yaml')
    assert (target / 'tasks/count-words/prompt.md').is_file()
    assert (target / 'workflow.py').is_file()
    if template == 'script':
        assert preflight(config, target, credentials=False).require_plan()
    else:
        assert config['verifier']['rubric'] == './acceptance.md'
        assert (target / 'acceptance.md').is_file()
        assert ('tools' in config['verifier']) == (template == 'hybrid')
    original = (target / 'eval.yaml').read_bytes()
    assert main(['init', str(target), '--template', template]) == 1
    assert (target / 'eval.yaml').read_bytes() == original


def test_default_path_and_scenario_report(tmp_path, monkeypatch, capsys):
    assert main(["init", str(tmp_path / "eval")]) == 0
    monkeypatch.chdir(tmp_path / "eval")
    assert main(["check"]) == 0
    assert main(["run", "-o", "output"]) == 0
    output = capsys.readouterr()
    assert "Results:" in output.err
    report = next(Path("output").glob("report*.md")).read_text(encoding="utf-8")
    assert "unknown-model" not in report
    assert "## 已观测模型用量" not in report
    assert "## 模型费用" not in report


def test_missing_task_prompt_is_error(tmp_path):
    target = tmp_path / "eval"
    assert main(["init", str(target)]) == 0
    broken = target / "tasks/missing"
    broken.mkdir()
    (broken / "task.md").write_text("not discovered", encoding="utf-8")
    check = preflight(load_mapping(target / "eval.yaml"), target, credentials=False)
    assert any(row["severity"] == "error" and "prompt.md" in row["message"] for row in check.issues)


@pytest.mark.parametrize("template", ["agent", "hybrid"])
def test_local_review_with_logged_in_cli(tmp_path, monkeypatch, template):
    import json
    import os
    import sys
    from cap_eval.native_harness import subscription_file
    from cap_eval.planning import quickstart

    target = tmp_path / "eval"
    assert main(["init", str(target), "--template", template]) == 0
    auth = tmp_path / "mock-auth.json"
    auth.write_text(json.dumps({"tokens": {"access_token": "mock-only"}}), encoding="utf-8")
    monkeypatch.setenv("CAP_EVAL_CODEX_AUTH_FILE", str(auth))
    monkeypatch.setattr(quickstart, "harness_executable", lambda kind, *args: kind == "codex")
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: False)
    assert subscription_file("codex") == auth.resolve()
    fake = tmp_path / "fake.py"
    fake.write_text("""import os, sys, json
from pathlib import Path
prompt = sys.stdin.read()
assert 'Private review criteria:' in prompt
assert 'read-only' in sys.argv
assert Path.cwd().name == 'reviewer-cwd'
assert (Path.cwd().parent / 'submitted/result.txt').read_text().strip() == '3'
assert not (Path.cwd() / 'result.txt').exists()
assert (Path(os.environ['CODEX_HOME']) / 'auth.json').is_file()
print(json.dumps({'type':'item.completed', 'item':{'type':'agent_message','text':json.dumps({'verdict':'pass','reason':'count correct','citations':['result.txt:1']})}}))
print(json.dumps({'type':'turn.completed','model':'mock','usage':{'input_tokens':10,'output_tokens':5,'cached_input_tokens':0}}))
""", encoding="utf-8")
    if os.name == "nt":
        (tmp_path / "codex.cmd").write_text(f'@"{sys.executable}" "{fake}" %*\n', encoding="utf-8")
    else:
        launcher = tmp_path / "codex"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n', encoding="utf-8")
        launcher.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.chdir(target)
    assert main(["check"]) == 0
    assert main(["run", "-o", "output"]) == 0
    report = json.loads(Path("output/report.json").read_text(encoding="utf-8"))
    result = report["matrix"][0]["results"]["workflow"]
    assert result["verdict"] == "pass", result.get("reason")
    assert report["local_reviewer"]
    assert result["isolation"]["verifier"] == "trusted-local-process"
    assert result["reviewer_usage"]["provenance"] == "native_cli"
    assert not list(Path("output").rglob("auth.json"))




def test_skill_template_and_auto_preflight(tmp_path, monkeypatch, capsys):
    import json
    from cap_eval.planning import quickstart
    from cap_eval.native_harness import subscription_file

    target = tmp_path / "skill"
    assert main(["init", str(target), "--template", "skill"]) == 0
    assert (target / ".gitignore").is_file()
    assert (target / "skills/word-count/SKILL.md").is_file()
    auth = tmp_path / "mock-auth.json"
    auth.write_text(json.dumps({"tokens": {"access_token": "mock-only"}}), encoding="utf-8")
    monkeypatch.setenv("CAP_EVAL_CODEX_AUTH_FILE", str(auth))
    monkeypatch.setattr(quickstart, "harness_executable", lambda kind, *args: kind == "codex")
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: False)
    assert subscription_file("codex") == auth.resolve()
    monkeypatch.chdir(target)
    assert main(["check", "--json"]) == 0
    check_output = capsys.readouterr().out
    assert '"trials": 2' in check_output
    # The generated example contains a Skill plus a raw baseline, no extra model calls.
    cfg = load_mapping(target / "eval.yaml")
    assert preflight(cfg, target).require_plan().manifest["candidates"][1]["id"] == "raw-agent"
    args = ["auto", "--skill", "skills/word-count", "--with-baseline", "--tasks", "tasks", "--verifier", "verify.py", "--dry-run"]
    assert main(args) == 0
    assert "raw-agent" in capsys.readouterr().out
    assert main([*args, "--profile", "none"]) == 1
    assert "--trusted-local-subscription" in capsys.readouterr().out
    assert main([*args, "--profile", "default"]) == 0
    assert main([*args, "--trusted-local-subscription", "--write-config", "export.yaml"]) == 0
    assert not (target / "runs").exists()
    assert load_mapping(target / "export.yaml")["trusted_local_subscription"] is True
    assert main(["check", "export.yaml"]) == 0


def test_script_single_run_conclusion_and_latest_report(tmp_path, monkeypatch, capsys):
    import json
    assert main(["init", str(tmp_path / "eval"), "--template", "script"]) == 0
    monkeypatch.chdir(tmp_path / "eval")
    assert main(["check"]) == 0
    assert "2 candidates x 1 tasks x 1 repeats = 2 trials" in capsys.readouterr().out
    assert main(["run", "-o", "out"]) == 0
    report = json.loads(Path("out/report.json").read_text(encoding="utf-8"))
    assert report["single_run_decision"]["completion_leaders"] == ["workflow"]
    assert report["single_run_decision"]["grade"] == "exploratory"
    assert "本次评测总结" in Path("out/report-latest.md").read_text(encoding="utf-8")
    first = Path("out/report.md").read_bytes()
    assert main(["report", "out"]) == 0
    assert Path("out/report.md").read_bytes() == first
    assert Path("out/report-latest.md").read_bytes() == Path("out/report-2.md").read_bytes()



def test_skill_native_pair_single_run(tmp_path, monkeypatch):
    import json
    import os
    import sys
    from cap_eval.planning import quickstart

    target = tmp_path / "skill-eval"
    assert main(["init", str(target), "--template", "skill"]) == 0
    auth = tmp_path / "mock-auth.json"
    auth.write_text(json.dumps({"tokens": {"access_token": "mock-only"}}), encoding="utf-8")
    monkeypatch.setenv("CAP_EVAL_CODEX_AUTH_FILE", str(auth))
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: False)
    monkeypatch.setattr(quickstart, "harness_executable", lambda kind, *args: kind == "codex")
    fake = tmp_path / "fake.py"
    fake.write_text("""import json, os, sys
from pathlib import Path
from uuid import uuid4
prompt = sys.stdin.read()
assert 'Count' in prompt or 'count' in prompt
home = Path(os.environ['HOME'])
skill = any((home / path / 'skills/word-count/SKILL.md').is_file() for path in ('.agents', '.codex'))
Path('result.txt').write_text('3' if skill else '1')
thread = str(uuid4())
usage = {'input_tokens':10 if skill else 30,'output_tokens':5,'cached_input_tokens':0,'cache_write_input_tokens':0}
rollout = Path(os.environ['CODEX_HOME']) / 'sessions/2026/12/05' / f'rollout-example-{thread}.jsonl'
rollout.parent.mkdir(parents=True, exist_ok=True)
events = [
    {'type':'session_meta','payload':{'id':thread,'model_provider':'openai','base_instructions':'private prompt'}},
    {'type':'token_usage_record','payload':{'model':'gpt-6.2-sol','response_id':'response-one',
                                           'usage':usage if skill else {**usage, 'input_tokens':25}}},
    {'type':'event_msg','payload':{'type':'task_complete'}},
]
rollout.write_text(''.join(json.dumps(event) + chr(10) for event in events), encoding='utf-8')
print(json.dumps({'type':'thread.started','thread_id':thread}))
print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'done'}}))
print(json.dumps({'type':'turn.completed','usage':usage}))
""", encoding="utf-8")
    if os.name == "nt":
        (tmp_path / "codex.cmd").write_text(f'@"{sys.executable}" "{fake}" %*\n', encoding="utf-8")
    else:
        launcher = tmp_path / "codex"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n', encoding="utf-8")
        launcher.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.chdir(target)
    assert main(["check"]) == 0
    assert main(["run", "-o", "out"]) == 0
    report = json.loads(Path("out/report.json").read_text(encoding="utf-8"))
    trials = report["matrix"][0]["results"]
    measured = trials["word-count"]["usage"]
    assert measured["source"] == "codex_rollouts" and measured["provenance"] == "native_cli"
    assert measured["by_model"]["gpt-6.2-sol"]["input_tokens"] == 10
    assert measured["observations"][0]["model_source"] == "codex_session"
    assert float(trials["word-count"]["pricing"]["estimated"]["total"]["USD"]) > 0
    assert trials["raw-agent"]["usage"]["by_model"]["unknown-model"]["input_tokens"] == 30
    assert trials["raw-agent"]["pricing"]["estimated"]["total"] is None
    assert "private prompt" not in json.dumps(measured)
    assert not list(Path("out").rglob("rollout-*.jsonl"))
    assert report["single_run_decision"]["completion_leaders"] == ["word-count"]
    # Only one candidate passed; its consumption is measured, but no resource rank is assigned.
    assert not report["single_run_decision"]["token_leaders"]
    assert report["single_run_decision"]["rows"][0]["tokens"] == 15
    assert report["single_run_decision"]["grade"] == "exploratory"
    assert report["comparison_reference"] == "raw-agent"
    pair, = report["comparisons"]
    assert (pair["baseline"], pair["candidate"]) == ("raw-agent", "word-count")
    assert [row["task_id"] for row in pair["observed_pairs"]["only_b_pass"]] == ["count-words"]
    markdown = Path("out/report-latest.md").read_text(encoding="utf-8")
    assert "沿用 CLI 默认模型" in markdown and "unknown-model" not in markdown
    assert "所选 Skill 的调用次数未跟踪" in markdown
    assert "共确认 0 次" not in markdown
    assert not list(Path("out").rglob("auth.json"))
    from cap_eval.reporting.crossrun import compare_runs, comparison_markdown
    crossrun = comparison_markdown(compare_runs(["a=out:raw-agent", "b=out:word-count"], exploratory=True))
    assert "沿用 CLI 默认模型" in crossrun and "unknown-model" not in crossrun
    assert "Wilson" not in crossrun and "## 重复试验" not in crossrun


    source = fake.read_text(encoding="utf-8")
    fake.write_text(source + "\nraise SystemExit(1)\n", encoding="utf-8")
    assert main(["run", "-o", "conflicting", "--only", "raw-agent"]) == 0
    conflicting = json.loads(Path("conflicting/report.json").read_text(encoding="utf-8"))
    measured = conflicting["matrix"][0]["results"]["raw-agent"]["usage"]
    assert measured["coverage"] == "partial"
    assert measured["by_model"]["unknown-model"]["input_tokens"] == 30
    assert "gpt-6.2-sol" not in measured["by_model"]

    fake.write_text(source, encoding="utf-8")
    # Interrupted native CLI: stdout has no final summary, but the bound rollout
    # still contains an observed request. Never present that as complete usage.
    fake.write_text(fake.read_text(encoding="utf-8").replace(
        "print(json.dumps({'type':'turn.completed','usage':usage}))", "raise SystemExit(1)"
    ), encoding="utf-8")
    assert main(["run", "-o", "interrupted", "--only", "word-count"]) == 0
    interrupted = json.loads(Path("interrupted/report.json").read_text(encoding="utf-8"))
    partial = interrupted["matrix"][0]["results"]["word-count"]["usage"]
    assert partial["coverage"] == "partial"
    assert partial["by_model"]["gpt-6.2-sol"]["input_tokens"] == 10
    assert partial["observations"][0]["model_source"] == "codex_session"


def test_manual_template_command_and_new_config_are_rejected(tmp_path):
    target = tmp_path / "eval"
    with pytest.raises(SystemExit):
        main(["init", str(target), "--template", "manual"])
    with pytest.raises(SystemExit):
        main(["judge", str(target)])
    assert main(["init", str(target)]) == 0
    config = target / "eval.yaml"
    text = config.read_text(encoding="utf-8").partition("\nverifier:")[0]
    config.write_text(text + "\nverifier: {kind: manual}\n", encoding="utf-8")
    assert main(["check", str(config)]) == 1


def test_crashing_verifier_reports_error_without_repeating_candidate(tmp_path, monkeypatch, capsys):
    import json
    target = tmp_path / "broken"
    assert main(["init", str(target), "--template", "script"]) == 0
    monkeypatch.chdir(target)
    Path("verify.py").write_text("raise RuntimeError('broken grader fixture')\n", encoding="utf-8")
    capsys.readouterr()
    assert main(["run", "-o", "out"]) == 2
    captured = capsys.readouterr()
    assert "Verifier exited with code 1" in captured.err
    assert "broken grader fixture" in captured.err
    assert "verifier.stderr.log" in captured.err
    assert Path(captured.out.strip()).name == "report-latest.md"
    records = list(Path("out").glob("trials/*/*/*/*/record.json"))
    assert len(records) == 2
    assert all(p.parent.name == "attempt-0001" for p in records)
    assert all(json.loads(p.read_text(encoding="utf-8"))["verdict"] == "verification_error" for p in records)
    report = json.loads(Path("out/report.json").read_text(encoding="utf-8"))
    assert all(c["verification_error_runs"] == 1 and c["failed_runs"] == c["infra_error_runs"] == 0 for c in report["candidates"])
    markdown = Path("out/report-latest.md").read_text(encoding="utf-8")
    assert "## 验收错误" in markdown and "Verifier exited with code 1" in markdown
    assert main(["run", "-o", "out", "--retry-infra"]) == 2
    assert len(list(Path("out").glob("trials/*/*/*/*/record.json"))) == 2


def test_all_valid_failures_still_exit_zero(tmp_path, monkeypatch, capsys):
    target = tmp_path / "eval"
    assert main(["init", str(target), "--template", "script"]) == 0
    monkeypatch.chdir(target)
    Path("verify.py").write_text("import os\nfrom pathlib import Path\nPath(os.environ['CAP_EVAL_VERDICT_FILE']).write_text('{\"verdict\": \"fail\"}')\n", encoding="utf-8")
    assert main(["run", "-o", "out"]) == 0
    import json
    report = json.loads(Path("out/report.json").read_text(encoding="utf-8"))
    assert all(c["failed_runs"] == c["valid_runs"] == 1 for c in report["candidates"])


def test_check_without_config_or_with_typo_has_no_empty_tables(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["check"]) == 1
    output = capsys.readouterr().out
    assert "cap-eval init" in output and "not found" in output
    assert "CANDIDATE |" not in output and "TASK |" not in output
    Path("eval.yaml").write_text("workflows: []\ntaks: ./tasks\nverifier: ./verify.py\n", encoding="utf-8")
    assert main(["check"]) == 1
    output = capsys.readouterr().out
    assert "Did you mean:" in output and "tasks" in output
    assert "tasks must be" not in output and "CANDIDATE |" not in output


def test_local_auto_credentials_hint_and_resolved_model_billing(tmp_path, monkeypatch, capsys):
    from cap_eval.planning import quickstart
    target = tmp_path / "eval"
    assert main(["init", str(target), "--template", "skill"]) == 0
    monkeypatch.chdir(target)
    monkeypatch.setattr(quickstart, "harness_executable", lambda kind, *args: kind == "codex")
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: False)
    monkeypatch.setattr(quickstart, "subscription_file", lambda *args: None)
    capsys.readouterr()
    assert main(["check"]) == 1
    output = capsys.readouterr().out
    assert "codex login" in output and "OPENAI_API_KEY" in output
    assert "set trusted_local_subscription: true" not in output
    monkeypatch.setattr(quickstart, "subscription_file", lambda *args: tmp_path / "simulated-auth")
    assert main(["check"]) == 0
    output = capsys.readouterr().out
    assert "MODEL (REQUESTED) | BILLING" in output and "auto | subscription" in output


def test_report_default_local_observation_is_brief_and_fingerprint_last(tmp_path, monkeypatch):
    target = tmp_path / "eval"
    assert main(["init", str(target), "--template", "script"]) == 0
    monkeypatch.chdir(target)
    assert main(["run", "-o", "out"]) == 0
    markdown = Path("out/report-latest.md").read_text(encoding="utf-8")
    assert "本次评测总结" in markdown and "本机运行缺少独立隔离证据" in markdown
    assert "暂不足以判断能否合入" not in markdown and "胜出" not in markdown
    assert markdown.index("本次评测总结") < markdown.index("候选结果") < markdown.index("运行清单指纹")
