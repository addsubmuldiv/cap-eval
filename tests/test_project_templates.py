from pathlib import Path
import pytest

from cap_eval.cli import main
from cap_eval.planning.config import load_mapping, load_plan
from cap_eval.planning.quickstart import preflight


@pytest.mark.parametrize('template', ['script', 'agent', 'hybrid', 'manual'])
def test_init_template(tmp_path, template):
    target = tmp_path / template
    assert main(['init', str(target), '--template', template]) == 0
    config = load_mapping(target / 'eval.yaml')
    assert (target / 'tasks/count-words/prompt.md').is_file()
    assert (target / 'workflow.py').is_file()
    if template == 'script':
        assert preflight(config, target, credentials=False).require_plan()
    elif template == 'manual':
        assert load_plan(target / 'eval.yaml').manifest['tasks'][0]['verifier'] is None
    else:
        assert config['verifier']['rubric'] == './acceptance.md'
        assert (target / 'acceptance.md').is_file()
        assert ('tools' in config['verifier']) == (template == 'hybrid')
    original = (target / 'eval.yaml').read_bytes()
    assert main(['init', str(target), '--template', template]) == 1
    assert (target / 'eval.yaml').read_bytes() == original


@pytest.mark.parametrize("template", ["script", "manual"])
def test_default_path_and_scenario_report(tmp_path, monkeypatch, capsys, template):
    assert main(["init", str(tmp_path / "eval"), "--template", template]) == 0
    monkeypatch.chdir(tmp_path / "eval")
    assert main(["check"]) == 0
    assert main(["run", "-o", "output"]) == 0
    output = capsys.readouterr()
    assert "Results:" in output.err
    report = next(Path("output").glob("report*.md")).read_text(encoding="utf-8")
    assert "unknown-model" not in report
    assert "## 已观测模型用量" not in report
    assert "## 模型费用" not in report
    assert ("cap-eval judge" in report) == (template == "manual")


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

    target = tmp_path / "eval"
    assert main(["init", str(target), "--template", template]) == 0
    auth = tmp_path / "mock-auth.json"
    auth.write_text(json.dumps({"tokens": {"access_token": "mock-only"}}), encoding="utf-8")
    monkeypatch.setenv("CAP_EVAL_CODEX_AUTH_FILE", str(auth))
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
    assert preflight(cfg, target).require_plan().manifest["candidates"][1]["id"] == "raw-codex"
    args = ["auto", "--skill", "skills/word-count", "--with-baseline", "--tasks", "tasks", "--verifier", "verify.py", "--dry-run"]
    assert main(args) == 1
    assert "--trusted-local-subscription" in capsys.readouterr().out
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
    assert "本次评测结论" in Path("out/report-latest.md").read_text(encoding="utf-8")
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
    fake = tmp_path / "fake.py"
    fake.write_text("""import json, os, sys
from pathlib import Path
prompt = sys.stdin.read()
assert 'Count' in prompt or 'count' in prompt
home = Path(os.environ['HOME'])
skill = any((home / path / 'skills/word-count/SKILL.md').is_file() for path in ('.agents', '.codex'))
Path('result.txt').write_text('3' if skill else '1')
print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'done'}}))
print(json.dumps({'type':'turn.completed','model':'mock','usage':{'input_tokens':10 if skill else 30,'output_tokens':5,'cached_input_tokens':0}}))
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
    assert report["single_run_decision"]["completion_leaders"] == ["word-count"]
    assert report["single_run_decision"]["token_leaders"] == ["word-count"]
    assert report["single_run_decision"]["grade"] == "exploratory"
    assert not list(Path("out").rglob("auth.json"))



def test_manual_judgment_updates_latest_view(tmp_path, monkeypatch):
    target = tmp_path / "manual"
    assert main(["init", str(target), "--template", "manual"]) == 0
    monkeypatch.chdir(target)
    assert main(["run", "-o", "out"]) == 0
    archive = Path("out/report.md").read_text(encoding="utf-8")
    assert "cap-eval judge" in archive
    Path("review.md").write_text("Verified result.txt contains 3.", encoding="utf-8")
    assert main(["judge", "out", "--task", "count-words", "--candidate", "workflow", "--repeat", "1", "--verdict", "pass", "--evidence", "review.md"]) == 0
    assert "cap-eval judge" not in Path("out/report-latest.md").read_text(encoding="utf-8")
    assert Path("out/report.md").read_text(encoding="utf-8") == archive
