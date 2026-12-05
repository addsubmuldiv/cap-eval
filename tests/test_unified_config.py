"""One authoring schema, with optional overrides and legacy read compatibility."""
import json
from datetime import date
from pathlib import Path

import pytest
import yaml

from cap_eval.cli import main
from cap_eval.planning import quickstart
from cap_eval.planning.config import load_mapping, load_plan, prepare_run, load_manifest
from cap_eval.planning.profiles import config_path


def fixture(root):
    task = root / "tasks" / "one"
    task.mkdir(parents=True)
    (task / "prompt.md").write_text("Write 3", encoding="utf-8")
    (root / "workflow.py").write_text("from pathlib import Path\nPath('result.txt').write_text('3')\n", encoding="utf-8")
    (root / "verify.py").write_text(
        "import json, os\nfrom pathlib import Path\n"
        "p=Path(os.environ['CAP_EVAL_WORKSPACE'])/'result.txt'\n"
        "Path(os.environ['CAP_EVAL_VERDICT_FILE']).write_text(json.dumps({'verdict':'pass' if p.read_text()=='3' else 'fail'}))\n",
        encoding="utf-8",
    )
    return {"profile": "none", "candidates": [{"id": "wf", "kind": "workflow", "command": ["python", "./workflow.py"]}],
            "tasks": {"directory": "./tasks"}, "verifier": {"kind": "script", "path": "./verify.py"}}


def write(root, config):
    path = root / "eval.yaml"
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return path


def test_minimal_unified_run_and_resume(tmp_path, capsys):
    config = fixture(tmp_path)
    path = write(tmp_path, config)
    assert main(["check", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["scale"]["trials"] == 1
    out = tmp_path / "run"
    assert main(["run", str(path), "-o", str(out)]) == 0
    assert main(["run", str(path), "-o", str(out)]) == 0
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert report["candidates"][0]["passed_runs"] == 1
    assert len(list(out.glob("trials/*/*/*/*/record.json"))) == 1


def test_same_unified_shape_supports_task_overrides(tmp_path):
    config = fixture(tmp_path)
    (tmp_path / "another.md").write_text("Second task", encoding="utf-8")
    (tmp_path / "other.py").write_text("import os\nfrom pathlib import Path\nPath(os.environ['CAP_EVAL_VERDICT_FILE']).write_text('{\"verdict\":\"fail\"}')\n", encoding="utf-8")
    (tmp_path / "tasks/one/task.yaml").write_text("timeout_seconds: 11\n", encoding="utf-8")
    config.update(defaults={"timeout_seconds": 40, "verifier_timeout_seconds": 22}, repeats=2)
    config["tasks"]["entries"] = {"one": {"timeout_seconds": 33, "resources": ["gpu0"],
                                         "verifier": {"kind": "script", "command": ["python", "./other.py"]}},
                                    "two": {"prompt": "./another.md", "verifier": {"kind": "manual"}}}
    path = write(tmp_path, config)
    m = load_plan(path).manifest
    one, two = m["tasks"]
    assert one["timeout_seconds"] == 33 and one["resources"] == ["gpu0"]
    assert one["verifier"] == ["{python}", "{root}/other.py"]
    assert two["id"] == "two" and two["verifier"] is None
    assert m["timeout_seconds"] == 40 and m["verifier_timeout_seconds"] == 22 and m["repeats"] == 2


def test_agent_and_skill_per_candidate_overrides_and_task_verifier_profile(tmp_path, monkeypatch):
    config = fixture(tmp_path)
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: sample-skill\n---\nCount words.\n", encoding="utf-8")
    (tmp_path / "rubric.md").write_text("Check the output.", encoding="utf-8")
    profile = config_path()
    profile.parent.mkdir(parents=True)
    profile.write_text(yaml.safe_dump({"default_profile": "my-local", "profiles": {"my-local": {
        "harness": "codex", "model": "base-model", "credential_mode": "subscription",
        "reviewer": {"agent": "claude-code", "model": "judge-model"}}}}), encoding="utf-8")
    config.pop("profile")
    config["candidates"] = [{"id": "skill-a", "kind": "skill", "path": str(skill), "model": "specific-model"},
                            {"id": "raw-agent", "kind": "agent", "harness": "claude-code"}]
    config["reference"] = "raw-agent"
    config["tasks"]["entries"] = {"one": {"verifier": {"kind": "agent", "rubric": "./rubric.md"}}}
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: False)
    monkeypatch.setattr(quickstart, "subscription_file", lambda *args: tmp_path / "fake-auth")
    check = quickstart.preflight(config, tmp_path)
    manifest = check.require_plan().manifest
    a, b = manifest["candidates"]
    assert (a["model"], a["harness"], b["harness"]) == ("specific-model", "codex", "claude-code")
    assert a["entry"][a["entry"].index("--model") + 1] == "specific-model"
    assert b["entry"][b["entry"].index("--model") + 1] == "base-model"
    assert a["usage"]["billing"] == b["usage"]["billing"] == "subscription"
    reviewer = manifest["tasks"][0]["reviewer"]
    assert (reviewer["agent"], reviewer["model"], reviewer["credential_mode"]) == ("claude-code", "judge-model", "subscription")
    from cap_eval.reporting.report import comparison_reference
    assert comparison_reference(manifest) == "raw-agent"


def test_unified_and_legacy_compact_share_effective_plan(tmp_path):
    config = fixture(tmp_path)
    config["candidates"][0] = {"id": "wf", "kind": "workflow", "path": "./workflow.py"}
    legacy = {"profile": "none", "workflows": [{"name": "wf", "path": "./workflow.py"}],
              "tasks": "./tasks", "verifier": "./verify.py"}
    assert quickstart.preflight(config, tmp_path).require_plan().manifest == quickstart.preflight(legacy, tmp_path).require_plan().manifest


@pytest.mark.parametrize("change,field", [
    ({"workflows": []}, "config"),
    ({"candidates": [{"id": "wf", "kind": "workflow", "command": ["python", "./missing.py"]}]}, "candidates[0].command"),
    ({"tasks": {"directory": "./tasks", "entries": {"typo": {"cards": 8}}}}, "tasks/typo"),
    ({"verifier": {"kind": "script", "path": "./verify.py", "commmand": []}}, "verifier"),
])
def test_bad_unified_fields_are_rejected_before_execution(tmp_path, change, field):
    config = fixture(tmp_path)
    config.update(change)
    check = quickstart.preflight(config, tmp_path)
    assert check.plan is None
    assert any(issue["field"] == field for issue in check.issues), check.issues


def test_auto_exports_same_authoring_schema(tmp_path, monkeypatch):
    fixture(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert main(["auto", "--workflow", "wf=workflow.py", "--tasks", "tasks", "--verifier", "verify.py",
                 "--dry-run", "--write-config", "export.yaml"]) == 0
    exported = load_mapping(tmp_path / "export.yaml")
    assert exported["candidates"][0]["kind"] == "workflow"
    assert Path(exported["candidates"][0]["path"]).is_absolute()
    assert Path(exported["tasks"]["directory"]).is_absolute()
    assert exported["verifier"]["kind"] == "script"
    assert not {"workflows", "skills", "schema_version"}.intersection(exported)
    assert main(["check", "export.yaml"]) == 0


@pytest.mark.parametrize("inline_kind", [{}, {"kind": "agent"}])
def test_task_verifier_inherits_project_infrastructure_and_own_rubric(tmp_path, monkeypatch, inline_kind):
    config = fixture(tmp_path)
    (tmp_path / "rubric.md").write_text("Shared criteria", encoding="utf-8")
    (tmp_path / "specific.md").write_text("Different criteria", encoding="utf-8")
    config.update(profile="default", verifier={"kind": "agent", "agent": "claude-code", "model": "judge-a", "rubric": "rubric.md"})
    (tmp_path / "tasks/one/task.yaml").write_text("verifier:\n  rubric: specific.md\n", encoding="utf-8")
    config["tasks"]["entries"] = {"one": {"verifier": {**inline_kind, "model": "judge-b"}}}
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: False)
    monkeypatch.setattr(quickstart, "subscription_file", lambda *args: tmp_path / "fake-auth")
    plan = quickstart.preflight(config, tmp_path).require_plan()
    reviewer = plan.manifest["tasks"][0]["reviewer"]
    assert reviewer["agent"] == "claude-code" and reviewer["model"] == "judge-b"
    assert plan.sources[Path(reviewer["rubrics"][0]["path"])][0] == tmp_path / "specific.md"
    assert reviewer["credential_mode"] == "subscription"
    assert plan.manifest["candidates"][0].get("usage", {}) == {}


def test_task_file_reuses_same_shape_and_adds_metrics_without_silent_loss(tmp_path):
    config = fixture(tmp_path)
    (tmp_path / "tasks/one/task.yaml").write_text("metrics: {count: higher}\n", encoding="utf-8")
    taskset = tmp_path / "taskset.yaml"
    taskset.write_text("directory: tasks\nentries:\n  one:\n    metrics: {time: lower}\n", encoding="utf-8")
    config["tasks"] = {"file": "taskset.yaml"}
    manifest = load_plan(write(tmp_path, config)).manifest
    assert manifest["tasks"][0]["metrics"] == {"count": "higher", "time": "lower"}
    taskset.write_text("directory: tasks\nentries:\n  one:\n    metrics: {count: lower}\n", encoding="utf-8")
    check = quickstart.preflight(config, tmp_path)
    assert not check.plan and any("duplicate metric" in item["message"] for item in check.issues)


def test_static_images_use_same_fields_and_freeze_per_task(tmp_path, monkeypatch):
    config = fixture(tmp_path)
    (tmp_path / "second.md").write_text("Other task", encoding="utf-8")
    config["image"] = "base:v1"
    config["tasks"]["entries"] = {"one": {"image": "other:v1", "devices": ["/dev/example"]},
                                    "two": {"prompt": "second.md"}}
    a, b = "sha256:" + "1" * 64, "sha256:" + "2" * 64
    calls = []
    def image(tag, frozen):
        calls.append((tag, frozen))
        return frozen or {"other:v1": a, "base:v1": b}[tag]
    monkeypatch.setattr(quickstart, "inspect_image", image)
    monkeypatch.setattr(quickstart, "docker_program", lambda *args, **kwargs: True)
    check = quickstart.preflight(config, tmp_path, credentials=False)
    m = check.require_plan().manifest
    assert [t["sandbox"]["image"] for t in m["tasks"]] == [a, b]
    assert m["tasks"][0]["sandbox"]["devices"] == ["/dev/example"]
    assert m["quickstart"]["task_image_refs"] == {"one": "other:v1", "two": "base:v1"}
    again = quickstart.preflight(config, tmp_path, existing=m, credentials=False).require_plan().manifest
    assert again == m and calls[-2:] == [("other:v1", a), ("base:v1", b)]
    config["tasks"]["entries"]["one"]["cards"] = 1
    invalid = quickstart.preflight(config, tmp_path, credentials=False)
    assert invalid.plan is None and any("cannot be combined" in i["message"] for i in invalid.issues)


def test_dynamic_cards_and_custom_verifier_are_probed_in_unified_config(tmp_path, monkeypatch):
    from cap_eval.sandbox.resource_pool import Card, HostStatus
    config = fixture(tmp_path)
    config.update(image="eval:v1", machines=["ssh://worker"])
    config["tasks"]["entries"] = {"one": {"cards": 2, "verifier": {"command": ["grader", "--check"]}}}
    probes = []
    def probe(host, image, *, inspect_cards, programs, sandbox):
        probes.append((image, inspect_cards, programs))
        cards = tuple(Card("npu", str(i), i, "mock", "mock-driver", "free") for i in range(2))
        return HostStatus(host, "sha256:" + "2" * 64, cards, tuple(programs), "a" * 64)
    monkeypatch.setattr(quickstart.resource_pool, "probe_host", probe)
    check = quickstart.preflight(config, tmp_path, credentials=False)
    manifest = check.require_plan().manifest
    assert manifest["tasks"][0]["cards"] == 2
    assert manifest["quickstart"]["scheduler"] == "dynamic-v1"
    assert probes[0][1] and "grader" in probes[0][2]


def test_private_per_task_verifier_not_available_in_candidate_workspace(tmp_path):
    config = fixture(tmp_path)
    workspace = tmp_path / "tasks/one/workspace"
    workspace.mkdir()
    grader = workspace / "grader.py"
    grader.write_text("pass\n", encoding="utf-8")
    config["tasks"]["entries"] = {"one": {"verifier": {"kind": "script", "path": str(grader)}}}
    check = quickstart.preflight(config, tmp_path)
    assert not check.plan and any("contains a verifier" in i["message"] for i in check.issues)


def test_shipped_examples_use_one_schema_and_plan_without_live_models():
    root = Path(__file__).resolve().parents[1]
    paths = [root / "examples/workflow/eval.yaml", *sorted((root / "examples/workflow/parameters").glob("eval.*.yaml")),
             root / "examples/benchflow/eval.yaml"]
    assert len(paths) == 4
    for path in paths:
        cfg = load_mapping(path)
        assert isinstance(cfg["tasks"], dict) and all("kind" in c for c in cfg["candidates"])
        assert cfg["verifier"]["kind"] in ("script", "benchflow")
        m = load_plan(path).manifest
        assert len(m["tasks"]) == 1


def test_explicit_native_command_and_model_are_consistent(tmp_path, monkeypatch):
    config = fixture(tmp_path)
    config["candidates"] = [{"id": "agent", "kind": "agent", "harness": "codex", "model": "test-model",
                             "command": ["codex", "exec", "--json", "--model", "test-model", "-"]}]
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: True)
    m = quickstart.preflight(config, tmp_path).require_plan().manifest
    assert m["candidates"][0]["entry"] == config["candidates"][0]["command"]
    config["candidates"][0]["model"] = "other-model"
    invalid = quickstart.preflight(config, tmp_path)
    assert not invalid.plan and any("configured model" in i["message"] for i in invalid.issues)


def test_profile_subscription_does_not_stamp_offline_workflow_billing(tmp_path, monkeypatch):
    config = fixture(tmp_path)
    config["profile"] = "local-codex"
    config["candidates"].append({"id": "raw", "kind": "agent"})
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: False)
    monkeypatch.setattr(quickstart, "subscription_file", lambda *args: tmp_path / "fake-auth")
    m = quickstart.preflight(config, tmp_path).require_plan().manifest
    assert m["candidates"][0].get("usage", {}) == {}
    assert m["candidates"][1]["usage"]["billing"] == "subscription"


def test_resume_keeps_frozen_native_credential_route(tmp_path, monkeypatch):
    config = fixture(tmp_path)
    config["profile"] = "default"
    config["candidates"] = [{"id": "raw", "kind": "agent", "harness": "codex"}]
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "subscription_file", lambda *args: tmp_path / "fake-auth")
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: True)
    initial = quickstart.preflight(config, tmp_path).require_plan().manifest
    assert initial["candidates"][0]["usage"]["metering"] == "openai-relay"
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: False)
    # A missing API key must not silently change an archived run to subscription.
    prepared = quickstart.preflight(config, tmp_path, existing=initial, credentials=False).require_plan().manifest
    assert prepared == initial
    check = quickstart.preflight(config, tmp_path, existing=initial)
    assert not check.plan and any("OPENAI_API_KEY" in i["message"] for i in check.issues)


def test_legacy_native_projects_and_unified_defaults_keep_same_manifest(tmp_path, monkeypatch):
    config = fixture(tmp_path)
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: sample-skill\n---\nUse this.\n", encoding="utf-8")
    config.update(profile="default", candidates=[{"kind": "skill", "path": "skill"}, {"kind": "agent"}])
    legacy = {"profile": "default", "skills": ["skill"], "baseline": True,
              "tasks": "./tasks", "verifier": "./verify.py"}
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: False)
    monkeypatch.setattr(quickstart, "subscription_file", lambda *args: tmp_path / "fake-auth")
    assert quickstart.preflight(config, tmp_path).require_plan().manifest == quickstart.preflight(legacy, tmp_path).require_plan().manifest


def test_verifier_kind_change_does_not_resurrect_shared_script(tmp_path):
    config = fixture(tmp_path)
    (tmp_path / "tasks/one/task.yaml").write_text("verifier: {kind: manual}\n", encoding="utf-8")
    config["tasks"]["entries"] = {"one": {"verifier": {"kind": "script"}}}
    check = quickstart.preflight(config, tmp_path)
    assert not check.plan
    assert any(i["field"] == "tasks/one.verifier" and "exactly one" in i["message"] for i in check.issues)


def test_explicit_native_metering_never_switches_to_subscription(tmp_path, monkeypatch):
    config = fixture(tmp_path)
    config.update(profile="default", candidates=[{"id": "raw", "kind": "agent", "harness": "codex"}])
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: False)
    monkeypatch.setattr(quickstart, "subscription_file", lambda *args: tmp_path / "fake-auth")
    initial = quickstart.preflight(config, tmp_path).require_plan().manifest
    assert initial["candidates"][0]["usage"]["billing"] == "subscription"
    config["candidates"][0]["usage"] = {"metering": "openai-relay"}
    for old in (None, initial):
        plan = quickstart.preflight(config, tmp_path, existing=old, credentials=False).require_plan()
        assert plan.manifest["candidates"][0]["usage"]["metering"] == "openai-relay"
        assert plan.manifest["candidates"][0].get("credential_mode") != "subscription"
        assert plan.manifest["fingerprint"] != initial["fingerprint"]
        missing = quickstart.preflight(config, tmp_path, existing=old)
        assert not missing.plan and any("OPENAI_API_KEY" in i["message"] for i in missing.issues)
    config["candidates"][0]["usage"]["billing"] = "subscription"
    assert not quickstart.preflight(config, tmp_path, credentials=False).plan


@pytest.mark.parametrize("usage", [{"metering": "anthropic-relay"}, {"format": "claude-code"}])
def test_auto_harness_respects_explicit_usage(tmp_path, monkeypatch, usage):
    config = fixture(tmp_path)
    config.update(profile="default", candidates=[{"id": "raw", "kind": "agent"}])
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: False)
    monkeypatch.setattr(quickstart, "subscription_file", lambda *args: tmp_path / "fake-auth")
    initial = quickstart.preflight(config, tmp_path).require_plan().manifest
    assert initial["candidates"][0]["harness"] == "codex"
    config["candidates"][0]["usage"] = usage
    (tmp_path / "rubric.md").write_text("Check output", encoding="utf-8")
    config["verifier"] = {"kind": "agent", "rubric": "rubric.md", "usage": usage}
    for old in (None, initial):
        m = quickstart.preflight(config, tmp_path, existing=old, credentials=False).require_plan().manifest
        assert m["candidates"][0]["harness"] == m["tasks"][0]["reviewer"]["agent"] == "claude-code"


def test_task_image_inference_is_independent_of_task_source(tmp_path, monkeypatch):
    config = fixture(tmp_path)
    (tmp_path / "rubric.md").write_text("Check output", encoding="utf-8")
    config.update(profile="default", verifier={"kind": "agent", "rubric": "rubric.md"})
    monkeypatch.setattr(quickstart, "inspect_image", lambda tag, frozen: frozen or "sha256:" + "1" * 64)
    monkeypatch.setattr(quickstart, "docker_program", lambda *args, **kwargs: True)
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: True)
    override = {"image": "test:v1"}
    config["tasks"]["entries"] = {"one": override}
    expected = quickstart.preflight(config, tmp_path, credentials=False).require_plan().manifest
    assert expected["tasks"][0]["reviewer"]["usage"]["metering"] == "openai-relay"
    assert expected["tasks"][0]["reviewer"].get("runtime") != "local"
    del config["tasks"]["entries"]
    local = tmp_path / "tasks/one/task.yaml"
    local.write_text(yaml.safe_dump(override), encoding="utf-8")
    assert quickstart.preflight(config, tmp_path, credentials=False).require_plan().manifest == expected
    local.unlink()
    (tmp_path / "taskset.yaml").write_text(yaml.safe_dump({"directory": "./tasks", "entries": {"one": override}}), encoding="utf-8")
    config["tasks"] = {"file": "taskset.yaml"}
    assert quickstart.preflight(config, tmp_path, credentials=False).require_plan().manifest == expected


@pytest.mark.parametrize("profile,billing", [("local-codex", "subscription"), ("local-api", "api")])
def test_legacy_auto_mixed_run_resumes_only_on_exact_manifest(tmp_path, monkeypatch, profile, billing):
    fixture(tmp_path)
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: sample-skill\n---\nUse this.\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: billing == "api")
    monkeypatch.setattr(quickstart, "subscription_file", lambda *args: tmp_path / "fake-auth")
    legacy = {"profile": profile, "skills": ["skill"], "workflows": [{"name": "wf", "path": "workflow.py"}],
              "baseline": True, "tasks": "tasks", "verifier": "verify.py"}
    old = quickstart.preflight(legacy, tmp_path, config_path=tmp_path / "auto.yaml").require_plan()
    out = tmp_path / "old-run"
    out.mkdir()
    prepare_run(old, out)
    assert old.manifest["candidates"][1]["usage"]["billing"] == billing
    args = ["auto", "--profile", profile, "--skill", "skill", "--workflow", "wf=workflow.py", "--with-baseline",
            "--tasks", "tasks", "--verifier", "verify.py", "--prepare-only"]
    assert main([*args, "-o", str(out)]) == 0
    assert load_manifest(out) == old.manifest
    fresh = tmp_path / "fresh-run"
    assert main([*args, "-o", str(fresh)]) == 0
    assert load_manifest(fresh)["candidates"][1].get("usage", {}) == {}
    (tmp_path / "workflow.py").write_text("print('changed')\n", encoding="utf-8")
    assert main([*args, "-o", str(out)]) != 0
    assert load_manifest(out) == old.manifest


@pytest.mark.parametrize("args", [["--model", "command-model"], ["--model=command-model"]])
def test_model_in_explicit_agent_command_is_recorded(tmp_path, monkeypatch, args):
    config = fixture(tmp_path)
    config["candidates"] = [{"id": "raw", "kind": "agent", "harness": "codex",
                             "command": ["codex", "exec", *args, "-"]}]
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: True)
    m = quickstart.preflight(config, tmp_path).require_plan().manifest
    assert m["candidates"][0]["model"] == "command-model"
    config["candidates"][0]["model"] = "auto"
    assert quickstart.preflight(config, tmp_path).require_plan().manifest["candidates"][0]["model"] == "command-model"


@pytest.mark.parametrize("args", [["--model"], ["--model="], ["--model", "-"], ["--model=a", "--model=b"]])
def test_invalid_model_flag_in_explicit_agent_command_is_rejected(tmp_path, monkeypatch, args):
    config = fixture(tmp_path)
    config["candidates"] = [{"id": "raw", "kind": "agent", "harness": "codex", "command": ["codex", "exec", *args]}]
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: True)
    check = quickstart.preflight(config, tmp_path)
    assert not check.plan and any(i["field"] == "candidates[0].command" and "model" in i["message"] for i in check.issues)


@pytest.mark.parametrize("field,value", [("environment", {"date": date(2026, 12, 5)}), ("artifact_ref", date(2026, 12, 5))])
def test_check_json_returns_structured_errors_for_non_json_candidate_fields(tmp_path, capsys, field, value):
    config = fixture(tmp_path)
    config["candidates"][0][field] = value
    assert main(["check", str(write(tmp_path, config)), "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert not result["ok"] and any(i["field"] == f"candidates[0].{field}" for i in result["issues"])


def test_benchflow_requires_model_and_uses_native_verifier_timeout(tmp_path, capsys):
    config = fixture(tmp_path)
    config["candidates"] = [{"id": "model-agent", "kind": "benchflow", "agent": "codex"}]
    config["verifier"] = {"kind": "benchflow"}
    config["tasks"]["entries"] = {"one": {"backend": "benchflow", "benchflow_target": "tasks/one"}}
    missing = quickstart.preflight(config, tmp_path)
    assert not missing.plan and any("model" in i["message"] for i in missing.issues)
    config["candidates"][0]["model"] = "example-model"
    assert main(["check", str(write(tmp_path, config)), "--json"]) == 0
    task = json.loads(capsys.readouterr().out)["tasks"][0]
    assert task["verifier_kind"] == "benchflow" and task["verifier_timeout_seconds"] is None
    config["tasks"]["entries"]["one"]["verifier_timeout_seconds"] = 45
    assert not quickstart.preflight(config, tmp_path).plan
    del config["tasks"]["entries"]["one"]["verifier_timeout_seconds"]
    config["candidates"] = [{"id": "oracle", "kind": "benchflow", "agent": "oracle"}]
    assert quickstart.preflight(config, tmp_path).plan


def test_check_displays_workflow_model_and_static_resources(tmp_path, capsys):
    config = fixture(tmp_path)
    config["candidates"][0]["model"] = "example-model"
    config["tasks"]["entries"] = {"one": {"resources": ["gpu0", "gpu1"]}}
    path = write(tmp_path, config)
    assert main(["check", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["tasks"][0]["resources"] == ["gpu0", "gpu1"]
    assert main(["check", str(path)]) == 0
    output = capsys.readouterr().out
    assert "wf | workflow | example-model |" in output and "one | gpu0, gpu1 |" in output
