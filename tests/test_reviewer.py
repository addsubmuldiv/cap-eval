import json
import sys
from types import SimpleNamespace

import pytest

from cap_eval.sandbox import command_sandbox, sandbox_network
from cap_eval.planning import quickstart
from cap_eval.execution import reviewer
from cap_eval.planning.config import prepare_run
from cap_eval.reporting.conditions import assess, task_conditions
from cap_eval.execution.runner import run_trials
from cap_eval.storage import EvalError, read_json


@pytest.fixture
def configured(tmp_path, monkeypatch):
    root = tmp_path
    task = root / "tasks" / "one"
    task.mkdir(parents=True)
    (task / "prompt.md").write_text("public prompt", encoding="utf-8")
    (task / "acceptance.md").write_text("private task criterion", encoding="utf-8")
    (root / "rubric.md").write_text("private rubric", encoding="utf-8")
    skill = root / "review-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: code-review\n---\nprivate reviewer skill", encoding="utf-8")
    (root / "workflow.py").write_text("pass", encoding="utf-8")
    (root / "test.py").write_text("pass", encoding="utf-8")
    monkeypatch.setattr(quickstart, "checked_docker", lambda args: "sha256:" + "a" * 64)
    return root, {
        "tasks": "tasks", "workflows": [{"name": "review", "path": "workflow.py"}],
        "image": "python:dev", "infra_retries": 0,
        "verifier": {"agent": "codex", "rubric": "rubric.md", "skills": ["review-skill"],
                     "tools": {"tests": "test.py"}},
    }


@pytest.mark.parametrize(("mandatory", "message", "expected", "stages"), [
    ("fail", {}, "fail", ["candidate", "verifier"]),
    ("pass", {"verdict": "pass", "reason": "Implementation matches", "citations": ["answer.txt"]},
     "pass", ["candidate", "verifier", "reviewer"]),
    ("pass", {"verdict": "fail", "reason": "Implementation misses the rubric", "citations": ["answer.txt"]},
     "fail", ["candidate", "verifier", "reviewer"]),
    ("pass", {"verdict": "pending", "reason": "Uncertain", "citations": ["answer.txt"]},
     "verification_error", ["candidate", "verifier", "reviewer"]),
    ("pass", {"verdict": "pass", "reason": "Missing citation", "citations": ["absent.txt"]},
     "verification_error", ["candidate", "verifier", "reviewer"]),
    ("pass", {"verdict": "pass", "reason": "Unverifiable line", "citations": ["answer.txt:999999"]},
     "verification_error", ["candidate", "verifier", "reviewer"]),
])
def test_agent_review_preserves_tool_gate_private_inputs_and_evidence(configured, monkeypatch, mandatory, message, expected, stages):
    root, config = configured
    config["verifier_inputs"] = ["test.py"]
    config["cache_policy"] = "trial_prefix"
    config["metrics"] = {"error": {"direction": "lower", "source": {"tool": "tests", "metric": "max_error"}}}
    (root / "candidate-skill").mkdir()
    (root / "candidate-skill" / "SKILL.md").write_text(
        "---\nname: candidate-only\n---\nCandidate skill", encoding="utf-8")
    config.update(workflows=[], skills=["candidate-skill"], harness="codex")
    plan = quickstart.preflight(config, root, credentials=False).require_plan()
    out = root / "run"
    out.mkdir()
    prepare_run(plan, out)
    trace = []

    def docker(argv, files, context, phase, timeout, **options):
        trace.append(phase)
        if phase == "candidate":
            assert "public prompt" in context.prompt.read_text()
            assert "Use $candidate-only" in context.prompt.read_text()
            assert options["sandbox"]["network"] == "relay"
            assert all("rubric.md" not in entry["path"] for entry in files)
            (context.attempt_dir / "candidate.stdout.log").write_text('{"type":"turn.completed"}', encoding="utf-8")
            (context.workspace / "answer.txt").write_text("candidate's code", encoding="utf-8")
        elif phase == "verifier":
            assert options["sandbox"]["network"] == "none"
            assert not options.get("meter")
            assert len(files) == 1 and files[0]["mount_path"].endswith("/test.py")
            (context.attempt_dir / "verdict.json").write_text(
                json.dumps({"verdict": mandatory, "metrics": {"max_error": 0.25}}), encoding="utf-8",
            )
        else:
            assert options["sandbox"]["network"] == "relay"
            assert options["meter"]["metering"] == "openai-relay"
            prompt = context.prompt.read_text()
            assert "private rubric" in prompt and "private task criterion" in prompt
            assert "verdict (pass or fail)" in prompt and "pending" not in prompt
            assert "public prompt" in prompt and "tests" in prompt
            assert "Use $candidate-only" not in prompt and "[CapEval trial" not in prompt
            assert "CAP_EVAL_CANDIDATE_ID" not in command_sandbox.phase_env(context, phase, timeout, None)
            assert "code-review" in str(options["review_skills"])
            event = {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(message)}}
            terminal = {"type": "turn.completed"}
            (context.attempt_dir / "reviewer.stdout.log").write_text(
                json.dumps(event) + "\n" + json.dumps(terminal) + "\n", encoding="utf-8")
            options["capture"].update(source="mock_relay", coverage="unknown", by_model={})
        return {"status": "exited", "returncode": 0, "duration_seconds": 0.1, "argv": argv,
                "isolation": {"network": options["sandbox"]["network"], "docker_host": {"id": "one"}}}

    monkeypatch.setattr(command_sandbox, "run_docker_phase", docker)
    run_trials(out, plan)
    record_file, = out.glob("trials/*/*/*/*/record.json")
    record = read_json(record_file)
    assert record["verdict"] == expected and trace == stages, record.get("reason")
    assert record["verification"]["evidence_trust"] == "independent"
    assert record["verification"]["metrics"]["error"] == 0.25
    assert record["verification"]["tools"]["tests"]["metrics"] == {"max_error": 0.25}
    if mandatory == "fail":
        assert record["verification"]["verdict_tool"] == "tests"
    if "reviewer" in stages:
        assert record["verifier_usage"]["source"] == "mock_relay"


def test_private_rubric_in_candidate_inputs_is_rejected(configured):
    root, config = configured
    workspace = root / "tasks" / "one" / "workspace"
    workspace.mkdir()
    (root / "rubric.md").rename(workspace / "rubric.md")
    config["verifier"]["rubric"] = "tasks/one/workspace/rubric.md"
    check = quickstart.preflight(config, root, credentials=False)
    assert any("private" in issue["message"] for issue in check.issues)


@pytest.mark.parametrize(("message", "expected"), [
    ("```json\n{verdict}\n```", "pass"),
    (" \n```\r\n{verdict}\r\n```\n", "pass"),
    ("Explanation\n```json\n{verdict}\n```", "verification_error"),
    ("```json\n{verdict}\n```\nExplanation", "verification_error"),
    ("```python\n{verdict}\n```", "verification_error"),
])
def test_review_accepts_only_a_whole_message_json_fence(tmp_path, message, expected):
    result = {"verdict": "pass", "reason": "The check passed", "citations": ["tool:tests"]}
    assert reviewer.assess_message(message.format(verdict=json.dumps(result)), tmp_path, {"tests"}, tmp_path)[
        "verdict"] == expected
    result["citations"] = ["tool:unknown"]
    assert reviewer.assess_message(message.format(verdict=json.dumps(result)), tmp_path, {"tests"}, tmp_path)[
        "verdict"] == "verification_error"


def test_compare_detects_review_spec_and_actual_model_changes(configured):
    root, config = configured
    manifest = quickstart.preflight(config, root, credentials=False).require_plan().manifest
    task, = manifest["tasks"]
    row = {"verdict": "pass", "source": "run", "jobs": 1, "timing": {"candidate_seconds": 2},
           "isolation": {"engine": "docker", "image": "sha256:" + "a" * 64,
                         "verifier": "separate-container", "docker_host": {"id": "host"}},
           "usage": {"by_model": {}, "source": "workflow"}}
    left = task_conditions(manifest, task, [{**row, "reviewer_usage": {"by_model": {"model-one": {}}}}], None)
    other = task_conditions(manifest, task, [{**row, "reviewer_usage": {"by_model": {"model-two": {}}}}], None)
    assert "reviewer_models" in assess(left, other)[0]
    unknown = task_conditions(manifest, task, [{**row, "reviewer_usage": None}], None)
    assert "reviewer_model_unconfirmed" in assess(left, unknown)[1]

    plain = task_conditions(manifest, {key: value for key, value in task.items() if key != "reviewer"}, [row], None)
    assert "reviewer_protocol" in assess(plain, left)[0]
    (root / "rubric.md").write_text("changed", encoding="utf-8")
    updated = quickstart.preflight(config, root, credentials=False).require_plan().manifest
    changed = task_conditions(updated, updated["tasks"][0], [row], None)
    assert "reviewer_protocol" in assess(left, changed)[0]

    def route(provider, route_id="1" * 64):
        usage = {"by_model": {}, "provenance": "host_relay", "route_sha256": route_id,
                 "observations": [{"model": "same-model", "provider": provider}]}
        return task_conditions(manifest, task, [{**row, "reviewer_usage": usage}], None)

    assert "reviewer_routes" in assess(route("channel-one"), route("channel-two"))[0]
    assert "reviewer_routes" in assess(route("channel-one"), route("channel-one", "2" * 64))[0]
    assert "reviewer_route_unconfirmed" in assess(route("channel-one"), unknown)[1]


def test_workspaces_are_diffed_against_frozen_input(tmp_path):
    before = tmp_path / "original"
    after = tmp_path / "delivery"
    before.mkdir()
    after.mkdir()
    (before / "keep.py").write_text("old implementation\n", encoding="utf-8")
    (before / "gone.py").write_text("deleted\n", encoding="utf-8")
    (after / "keep.py").write_text("new implementation\n", encoding="utf-8")
    (after / "added.py").write_text("new file\n", encoding="utf-8")
    changes = reviewer.workspace_diff(before, after)
    assert 'removed: "gone.py"' in changes and 'added: "added.py"' in changes
    assert 'modified: "keep.py"' in changes and "-old implementation" in changes and "+new implementation" in changes


@pytest.mark.parametrize(("agent", "terminal"), [("codex", {"type": "turn.failed"}),
                                               ("claude-code", {"type": "result", "subtype": "error_max_turns"})])
def test_partial_messages_cannot_be_used_as_a_review_verdict(tmp_path, agent, terminal):
    log = tmp_path / "review.stdout.log"
    message = {"type": "item.completed", "item": {"type": "agent_message", "text": "early draft"}}
    log.write_text(json.dumps(message) + "\n" + json.dumps(terminal) + "\n", encoding="utf-8")
    with pytest.raises(EvalError, match="successful final"):
        reviewer.latest_review_message(log, agent)


def test_frozen_private_inputs_are_mounted_at_the_standard_logical_path(configured, tmp_path):
    root, config = configured
    hidden = root / "private"
    hidden.mkdir()
    (hidden / "expected.json").write_text("{}", encoding="utf-8")
    (root / "test.py").rename(hidden / "test.py")
    config["verifier_inputs"] = ["private/expected.json"]
    config["verifier"]["tools"]["tests"] = "private/test.py"
    plan = quickstart.preflight(config, root, credentials=False).require_plan()
    out = root / "run"
    out.mkdir()
    prepare_run(plan, out)
    review = plan.manifest["tasks"][0]["reviewer"]
    files = [*review["private_inputs"], review["tools"][0]["script"]]
    locations = command_sandbox.phase_files(files, out / "inputs", tmp_path / "private-stage")
    mounted = {target: source.read_text() for source, target in locations.values()}
    assert mounted == {command_sandbox.ROOT + "/private/expected.json": "{}",
                       command_sandbox.ROOT + "/private/test.py": "pass"}


def test_reviewer_can_cite_a_deleted_original_file(tmp_path):
    original, delivery = tmp_path / "original", tmp_path / "delivery"
    original.mkdir()
    delivery.mkdir()
    (original / "required.py").write_text("required")
    verdict = json.dumps({"verdict": "fail", "reason": "Deleted mandatory file",
                          "citations": ["deleted:required.py"]})
    assert reviewer.assess_message(verdict, delivery, {}, original)["verdict"] == "fail"
    (delivery / "required.py").write_text("present")
    assert reviewer.assess_message(verdict, delivery, {}, original)["verdict"] == "verification_error"


def test_over_budget_tool_never_turns_into_candidate_failure(configured, monkeypatch):
    root, config = configured
    plan = quickstart.preflight(config, root, credentials=False).require_plan()
    out = root / "run"
    out.mkdir()
    prepare_run(plan, out)
    clock = 100.0
    monkeypatch.setattr(reviewer, "time", SimpleNamespace(monotonic=lambda: clock))

    def docker(argv, files, context, phase, timeout, **options):
        nonlocal clock
        if phase == "verifier":
            clock += timeout + 1
            (context.attempt_dir / "verdict.json").write_text('{"verdict":"fail"}', encoding="utf-8")
        return {"status": "exited", "returncode": 0, "duration_seconds": 0.1, "argv": argv}

    monkeypatch.setattr(command_sandbox, "run_docker_phase", docker)
    run_trials(out, plan)
    record_file, = out.glob("trials/*/*/*/*/record.json")
    record = read_json(record_file)
    assert record["verdict"] == "verification_error"
    assert "budget expired" in record["reason"]


def test_review_archive_cannot_be_inside_a_candidate_mount(configured):
    root, config = configured
    plan = quickstart.preflight(config, root, credentials=False).require_plan()
    shared = root / "shared"
    out = shared / "run"
    out.mkdir(parents=True)
    # Exercise archived-run validation on this platform, without assuming POSIX bind syntax on Windows.
    plan.manifest["tasks"][0]["sandbox"]["mounts"] = [{"source": str(shared), "target": "/assets", "readonly": True}]
    with pytest.raises(EvalError, match="run directory and candidate mounts"):
        prepare_run(plan, out)
    assert not (out / "inputs").exists()


def test_native_relay_initializes_private_cli_home_before_exec(tmp_path, monkeypatch):
    home = tmp_path / "private" / ".codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert sandbox_network.launch("openai-relay", [sys.executable, "-c",
                                  "import os; assert os.path.isdir(os.environ['CODEX_HOME'])"]) == 0
    assert home.is_dir()
