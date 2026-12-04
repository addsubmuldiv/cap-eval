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

