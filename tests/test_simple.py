import json
import os
import sys
from pathlib import Path

import pytest

from cap_eval.cli import main
from cap_eval.config import load_plan
from cap_eval.storage import EvalError


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def record(root, task, candidate):
    return read(root / "trials" / task / candidate / "1" / "attempt-0001" / "record.json")


def test_init_and_check(tmp_path, capsys):
    project = tmp_path / "new"
    assert main(["init", str(project), "--verifier", "script"]) == 0
    assert main(["check", str(project), "--offline"]) == 0
    assert "1 trials" in capsys.readouterr().out
    original = (project / "eval.yaml").read_bytes()
    assert main(["init", str(project)]) == 1
    assert (project / "eval.yaml").read_bytes() == original


@pytest.mark.parametrize("template", ["agent", "script", "hybrid", "manual"])
def test_reusable_templates(tmp_path, template):
    source = Path(__file__).resolve().parents[1] / "cap_eval" / "templates" / template
    assert load_plan(source / "eval.yaml").manifest["candidates"][0]["agent"] == "codex"
    project = tmp_path / template
    assert main(["init", str(project), "--template", template, "--agent", "claude-code"]) == 0
    config = (project / "eval.yaml").read_text(encoding="utf-8")
    assert "# improved:" in config
    manifest = load_plan(project / "eval.yaml").manifest
    assert manifest["candidates"][0]["agent"] == "claude-code"
    assert (project / "rubric.md").exists() == (template in ("agent", "hybrid"))
    assert (project / "verify.py").exists() == (template in ("script", "hybrid"))
    if template in ("agent", "hybrid"):
        assert manifest["tasks"][0]["judge"] == "claude-code"


def test_conventional_tasks_and_script_verification(tmp_path):
    write(tmp_path / "tasks" / "a.md", "Create answer.txt")
    write(tmp_path / "tasks" / "b" / "prompt.md", "Create answer.txt")
    write(tmp_path / "tasks" / "b" / "workspace" / "seed.txt", "original")
    write(tmp_path / "yes.py", 'from pathlib import Path\nPath("answer.txt").write_text("yes")\n')
    write(tmp_path / "no.py", "pass\n")
    write(tmp_path / "verify.py", 'from pathlib import Path\nraise SystemExit(0 if Path("answer.txt").is_file() else 1)\n')
    config = tmp_path / "eval.yaml"
    write(config, """
tasks: tasks
verifier:
  type: script
  command: verify.py
candidates:
  baseline:
    command: no.py
  improved:
    command: yes.py
""")
    plan = load_plan(config)
    assert len(plan.manifest["tasks"]) == 2
    assert plan.manifest["tasks"][0]["workspace"] is None
    assert plan.manifest["timeout_seconds"] == 1800
    out = tmp_path / "run"
    assert main(["run", str(tmp_path), "-o", str(out)]) == 0
    for task in ("a", "b"):
        assert record(out, task, "baseline")["verdict"] == "fail"
        assert record(out, task, "improved")["verdict"] == "pass"
    assert read(out / "report.json")["candidates"][1]["passed_tasks"] == 2
    assert (tmp_path / "tasks/b/workspace/seed.txt").read_text() == "original"
    assert main(["run", str(config), "-o", str(out)]) == 0
    write(tmp_path / "verify.py", "raise SystemExit(2)\n")
    assert main(["run", str(config), "-o", str(out)]) == 1
    failed = tmp_path / "infra"
    assert main(["run", str(config), "-o", str(failed)]) == 0
    assert record(failed, "a", "baseline")["verdict"] == "infra_error"


def fake_agent(tmp_path, monkeypatch, kind):
    """Run a deterministic real subprocess in place of a billable model CLI."""
    script = tmp_path / "fake.py"
    write(script, '''
import json, sys
from pathlib import Path

args = sys.argv[1:]
prompt = sys.stdin.read()
judge = "--output-last-message" in args or "plan" in args
if judge:
    assert "RUBRIC:" in prompt and "Original artifact instructions" not in Path.cwd().name
    assert list(Path.cwd().parent.glob("submission/answer.txt"))
    assert not (Path.cwd() / "AGENTS.md").exists()
    verdict = {"verdict": "pass", "reason": "Observed answer.txt", "evidence": ["answer.txt"]}
    if "--output-last-message" in args:
        Path(args[args.index("--output-last-message") + 1]).write_text(json.dumps(verdict))
    else:
        print(json.dumps({"type": "result", "subtype": "success", "result": json.dumps(verdict),
                          "modelUsage": {"mock": {"inputTokens": 3, "outputTokens": 2}}}))
        raise SystemExit(0)
else:
    Path("answer.txt").write_text("ok")
    if "Use the provided capability" in prompt:
        assert list(Path.cwd().glob(".*/skills/demo/SKILL.md"))
if "--output-format" in args:
    print(json.dumps({"type": "result", "subtype": "success", "result": "done",
                      "modelUsage": {"mock": {"inputTokens": 3, "outputTokens": 2}}}))
elif "--format" in args:
    print(json.dumps({"type": "step_finish", "part": {"tokens": {"input": 3, "output": 2}}}))
else:
    print(json.dumps({"type": "turn.completed", "model": "mock",
                      "usage": {"input_tokens": 3, "output_tokens": 2}}))
''')
    binary = {"codex": "codex", "claude-code": "claude", "opencode": "opencode"}[kind]
    if os.name == "nt":
        launcher = tmp_path / (binary + ".cmd")
        write(launcher, f'@"{sys.executable}" "{script}" %*\n')
    else:
        launcher = tmp_path / binary
        write(launcher, f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        launcher.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])


@pytest.mark.parametrize("agent", ["codex", "claude-code"])
def test_native_adapter_skill_and_rubric(tmp_path, monkeypatch, agent):
    fake_agent(tmp_path, monkeypatch, agent)
    write(tmp_path / "tasks" / "task.md", "Make answer.txt")
    write(tmp_path / "rubric.md", "Answer.txt must exist.")
    write(tmp_path / "demo" / "SKILL.md", "---\nname: demo\ndescription: test\n---\nWrite answer.txt.")
    config = tmp_path / "eval.yaml"
    write(config, f"""
tasks: tasks
model: mock
verifier:
  type: agent
  agent: {agent}
  rubric: rubric.md
candidates:
  plain: {agent}
  with-skill:
    agent: {agent}
    skill: demo
""")
    out = tmp_path / "out"
    assert main(["run", str(config), "-o", str(out)]) == 0
    for candidate in ("plain", "with-skill"):
        result = record(out, "task", candidate)
        assert result["verdict"] == "pass", result
        assert result["usage"]["by_model"]["mock"]["output_tokens"] == 2
        assert result["verifier_usage"]["by_model"]["mock"]["output_tokens"] == 2
    manifest = read(out / "manifest.json")
    assert manifest["candidates"][1]["artifact_ref"].endswith(manifest["candidates"][1]["skill"]["sha256"])
    assert not (out / "trials/task/plain/1/attempt-0001/workspace/.agents").exists()
    write(tmp_path / "demo" / "SKILL.md", "changed")
    assert main(["run", str(config), "-o", str(out)]) == 1


def test_hybrid_short_circuits_failing_script(tmp_path, monkeypatch):
    fake_agent(tmp_path, monkeypatch, "codex")
    write(tmp_path / "tasks" / "task.md", "Make answer.txt")
    write(tmp_path / "rubric.md", "Must exist")
    write(tmp_path / "verify.py", "raise SystemExit(1)\n")
    config = tmp_path / "eval.yaml"
    write(config, """
tasks: tasks
model: mock
candidates:
  baseline: codex
verifier:
  type: hybrid
  rubric: rubric.md
  command: verify.py
""")
    out = tmp_path / "out"
    assert main(["run", str(config), "-o", str(out)]) == 0
    result = record(out, "task", "baseline")
    assert result["verdict"] == "fail"
    assert result["verifier_usage"] is None
    assert not (out / "trials/task/baseline/1/attempt-0001/verifier-agent.jsonl").exists()
    write(tmp_path / "verify.py", '''
import os, json
from pathlib import Path
Path(os.environ["CAP_EVAL_USAGE_FILE"]).write_text(json.dumps({
    "source": "script", "coverage": "complete", "by_model": {
        "mock": {"input_tokens": 10, "output_tokens": 5}
    }
}))
raise SystemExit(0)
''')
    out = tmp_path / "pass"
    assert main(["run", str(config), "-o", str(out)]) == 0
    result = record(out, "task", "baseline")
    assert result["verification"]["script"]["verdict"] == "pass"
    assert result["verifier_script_usage"]["by_model"]["mock"]["output_tokens"] == 5
    assert read(out / "report.json")["costs"]["verifier"]["total_tokens"] == 20


def test_profile_and_validation(tmp_path, monkeypatch):
    write(tmp_path / "tasks" / "task.md", "Make a file")
    write(tmp_path / "profiles.yaml", """
custom:
  agent: codex
  model: mock
  timeout_seconds: 42
  env: {CAP_TEST_FLAG: "hello"}
  requires_env: [CAP_EVAL_TEST_TOKEN]
""")
    config = tmp_path / "eval.yaml"
    write(config, """
tasks: tasks
runtime: custom
verifier: {type: manual}
candidates:
  base: {}
""")
    plan = load_plan(config)
    assert plan.manifest["timeout_seconds"] == 42
    assert plan.manifest["model"] == "mock"
    assert plan.manifest["simple"]["env"]["CAP_TEST_FLAG"] == "hello"
    monkeypatch.delenv("CAP_EVAL_TEST_TOKEN", raising=False)
    assert main(["check", str(config)]) == 1
    assert main(["check", str(config), "--offline"]) == 0
    write(config, config.read_text() + "\nrepeet: 1\n")
    with pytest.raises(EvalError, match="repeet"):
        load_plan(config)


def test_opencode_and_claude_plugin(tmp_path, monkeypatch):
    fake_agent(tmp_path, monkeypatch, "opencode")
    fake_agent(tmp_path, monkeypatch, "claude-code")
    write(tmp_path / "tasks" / "task.md", "Create answer.txt")
    write(tmp_path / "verify.py", 'import os\nfrom pathlib import Path\nassert os.environ["TEST_FLAG"] == "on"\nraise SystemExit(0 if Path("answer.txt").is_file() else 1)\n')
    write(tmp_path / "my-plugin" / ".claude-plugin" / "plugin.json", '{"name":"example"}')
    write(tmp_path / "profiles.yaml", 'local-test:\n  env: {TEST_FLAG: "on"}\n')
    config = tmp_path / "eval.yaml"
    write(config, """
tasks: tasks
runtime: local-test
model: mock
verifier: {type: script, command: verify.py}
candidates:
  opencode: opencode
  plugin:
    agent: claude-code
    plugin: my-plugin
""")
    out = tmp_path / "output"
    assert main(["run", str(config), "-o", str(out)]) == 0
    assert record(out, "task", "opencode")["verdict"] == "pass"
    assert record(out, "task", "plugin")["verdict"] == "pass"
    assert read(out / "manifest.json")["candidates"][1]["plugin"]["sha256"]


def test_missing_verifier_is_not_silently_manual(tmp_path):
    write(tmp_path / "tasks/task.md", "Do a task")
    config = tmp_path / "eval.yaml"
    write(config, "tasks: tasks\ncandidates: {baseline: codex}\n")
    with pytest.raises(EvalError, match="Provide rubric"):
        load_plan(config)


def test_automatic_verifier_detection_and_default_tasks(tmp_path):
    write(tmp_path / "tasks/task.md", "Do a task")
    write(tmp_path / "verify.py", "raise SystemExit(0)\n")
    config = tmp_path / "eval.yaml"
    write(config, "candidates: {baseline: codex}\n")
    assert load_plan(config).manifest["tasks"][0]["verifier"][3] == "script"
    write(tmp_path / "rubric.md", "A file exists")
    task = load_plan(config).manifest["tasks"][0]
    assert task["verifier"][3] == "hybrid"
    assert "rubric" in task
