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


@pytest.mark.parametrize("harness", [None, "auto", "claude-code", "codex"])
def test_project_directory_and_only_skip_an_unselected_cli(tmp_path, monkeypatch, capsys, harness):
    config = fixture(tmp_path)
    candidate = {"id": "baseline", "kind": "agent"}
    if harness is not None:
        candidate["harness"] = harness
    config["candidates"].append(candidate)
    write(tmp_path, config)
    probed = []
    monkeypatch.setattr(quickstart, "check_harness", lambda name, *args, **kwargs: probed.append(name))
    assert main(["check", str(tmp_path), "--json"]) == 1
    assert "on the execution host" in capsys.readouterr().out
    assert probed
    probed.clear()
    assert main(["check", str(tmp_path), "--only", "wf", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["scale"]["trials"] == 1
    out = tmp_path / "run"
    assert main(["run", str(tmp_path), "--only", "typo", "-o", str(out)]) == 1
    captured = capsys.readouterr()
    assert "Unknown --only candidate: typo" in captured.err and "Plan:" not in captured.err
    assert not out.exists()
    assert main(["run", str(tmp_path), "--only", "wf", "-o", str(out)]) == 0
    assert probed == []


def test_auto_export_creates_parent_after_preflight_and_never_writes_invalid_config(tmp_path, monkeypatch, capsys):
    fixture(tmp_path)
    monkeypatch.chdir(tmp_path)
    output = tmp_path / "new" / "nested" / "eval.yaml"
    args = ["auto", "--profile", "none", "--workflow", "wf=workflow.py", "--tasks", "tasks",
            "--verifier", "verify.py", "--dry-run", "--write-config", str(output)]
    assert main([*args, "--only", "typo"]) == 1
    assert "Unknown --only candidate" in capsys.readouterr().out
    assert not output.parent.exists()
    assert main(args) == 0
    assert load_mapping(output)["candidates"][0]["id"] == "wf"
    capsys.readouterr()
    original = output.read_bytes()
    assert main([*args, "--json"]) == 1
    summary = json.loads(capsys.readouterr().out)
    assert not summary["ok"] and summary["tasks"][0]["id"] == "one"
    assert any(issue["field"] == "--write-config" and "Config already exists" in issue["message"]
               for issue in summary["issues"])
    assert output.read_bytes() == original


@pytest.mark.parametrize(("prefix", "program", "script"), [
    (["python"], "{python}", "workflow.py"),
    (["python", "-X", "dev"], "{python}", "workflow.py"),
    (["bash", "-eu"], "bash", "workflow.sh"),
    (["env", "python"], "env", "workflow.py"),
    (["env", "LANG=C", "python"], "env", "workflow.py"),
])
def test_workflow_pins_its_entry_but_keeps_other_paths_relative(tmp_path, prefix, program, script):
    from cap_eval.planning.config import checked_verifier_entry

    (tmp_path / script).write_text("fixture entry", encoding="utf-8")
    (tmp_path / "README.md").write_text("project documentation", encoding="utf-8")
    argv = [*prefix, script, "--out", "README.md", "--in", "{root}/README.md"]
    expected = [program, *prefix[1:], f"{{root}}/{script}", "--out", "README.md", "--in", "{root}/README.md"]
    assert quickstart.workflow_command(argv, tmp_path, "workflow") == expected
    assert checked_verifier_entry(expected) == expected


def test_cli_uses_saved_openai_key_only_as_an_environment_fallback(tmp_path, monkeypatch):
    import os
    from cap_eval import cli

    monkeypatch.setenv("CAP_EVAL_SECRETS_DIR", str(tmp_path))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    (tmp_path / "openai-api-key").write_text("local-fixture", encoding="ascii")
    observed = []
    monkeypatch.setattr(cli, "check_command", lambda _args: observed.append(os.environ.get("OPENAI_API_KEY")) or 0)
    def report_call(_args):
        observed.append(os.environ.get("OPENAI_API_KEY"))
        return tmp_path / "report.md"
    monkeypatch.setattr(cli, "update_run", report_call)
    assert cli.main(["check"]) == 0
    assert cli.main(["report", str(tmp_path)]) == 0
    assert cli.main(["report", str(tmp_path), "--standard"]) == 0
    assert cli.main(["analyze-failures", str(tmp_path), "--image", "example", "--model", "example"]) == 0
    assert "OPENAI_API_KEY" not in os.environ
    monkeypatch.setenv("OPENAI_API_KEY", "explicit-fixture")
    assert cli.main(["check"]) == 0
    assert observed == ["local-fixture", "local-fixture", None, "local-fixture", "explicit-fixture"]


def use_model_profile(config, model, *, reviewer=None):
    profile = config_path()
    profile.parent.mkdir(parents=True, exist_ok=True)
    settings = {"runtime": "local", "model": model}
    if reviewer is not None:
        settings["reviewer"] = reviewer
        settings["trusted_local_subscription"] = True
    profile.write_text(yaml.safe_dump({"default_profile": "selected", "profiles": {"selected": settings}}), encoding="utf-8")
    config["profile"] = "selected"


@pytest.mark.parametrize("field", ["project", "candidate", "verifier", "task_verifier", "report_agent"])
def test_authored_model_settings_belong_in_profile(tmp_path, field):
    config = fixture(tmp_path)
    use_model_profile(config, "chosen-model")
    if field == "project":
        config["model"] = "auto"
    elif field == "candidate":
        config["candidates"][0]["model"] = "auto"
    elif field == "verifier":
        config["verifier"]["model"] = "auto"
    elif field == "task_verifier":
        (tmp_path / "tasks/one/task.yaml").write_text("verifier: {model: auto}\n", encoding="utf-8")
    else:
        config["report_agent"] = {"model": "auto"}
    check = quickstart.preflight(config, tmp_path)
    assert check.plan is None and any("selected Profile" in issue["message"] for issue in check.issues)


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
                                    "two": {"prompt": "./another.md"}}
    path = write(tmp_path, config)
    m = load_plan(path).manifest
    one, two = m["tasks"]
    assert one["timeout_seconds"] == 33 and one["resources"] == ["gpu0"]
    assert one["verifier"] == ["{python}", "{root}/other.py"]
    assert two["id"] == "two" and two["verifier"] == ["{python}", "{root}/verify.py"]
    assert m["timeout_seconds"] == 40 and m["verifier_timeout_seconds"] == 22 and m["repeats"] == 2


def test_agent_and_skill_share_profile_model_with_task_verifier_profile(tmp_path, monkeypatch):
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
    config["candidates"] = [{"id": "skill-a", "kind": "skill", "path": str(skill)},
                            {"id": "raw-agent", "kind": "agent", "harness": "claude-code"}]
    config["reference"] = "raw-agent"
    config["tasks"]["entries"] = {"one": {"verifier": {"kind": "agent", "rubric": "./rubric.md"}}}
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: False)
    monkeypatch.setattr(quickstart, "subscription_file", lambda *args: tmp_path / "fake-auth")
    check = quickstart.preflight(config, tmp_path)
    manifest = check.require_plan().manifest
    a, b = manifest["candidates"]
    assert (manifest["model"], a["harness"], b["harness"]) == ("base-model", "codex", "claude-code")
    assert a["entry"][a["entry"].index("--model") + 1] == "base-model"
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
    use_model_profile(config, "candidate-model", reviewer={"agent": "claude-code", "model": "judge-b", "credential_mode": "subscription"})
    config["verifier"] = {"kind": "agent", "agent": "claude-code", "rubric": "rubric.md"}
    (tmp_path / "tasks/one/task.yaml").write_text("verifier:\n  rubric: specific.md\n", encoding="utf-8")
    config["tasks"]["entries"] = {"one": {"verifier": inline_kind}}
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


def test_explicit_native_command_inherits_profile_model(tmp_path, monkeypatch):
    config = fixture(tmp_path)
    use_model_profile(config, "test-model")
    config["candidates"] = [{"id": "agent", "kind": "agent", "harness": "codex",
                             "command": ["codex", "exec", "--json", "-"]}]
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: True)
    m = quickstart.preflight(config, tmp_path).require_plan().manifest
    assert m["candidates"][0]["entry"] == [
        "codex", "-c", "sandbox_workspace_write.network_access=true", "--model", "test-model", "exec", "--json", "-",
    ]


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


def test_legacy_native_projects_and_unified_defaults_resume_same_manifest(tmp_path, monkeypatch):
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
    old = quickstart.preflight(legacy, tmp_path).require_plan().manifest
    assert quickstart.preflight(config, tmp_path, existing=old).require_plan().manifest == old
    assert quickstart.preflight(config, tmp_path).require_plan().manifest["candidates"][1]["id"] == "raw-agent"


def test_verifier_kind_change_does_not_resurrect_shared_script(tmp_path):
    config = fixture(tmp_path)
    (tmp_path / "tasks/one/task.yaml").write_text("verifier: {kind: agent, rubric: rubric.md}\n", encoding="utf-8")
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


@pytest.mark.parametrize("args", [["--model", "other"], ["--model=other"], ["-mother"], ["-c", "model='other'"], ["--profile=other"]])
def test_model_override_in_explicit_agent_command_is_rejected(tmp_path, monkeypatch, args):
    config = fixture(tmp_path)
    config["candidates"] = [{"id": "raw", "kind": "agent", "harness": "codex", "command": ["codex", "exec", *args]}]
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: True)
    check = quickstart.preflight(config, tmp_path)
    assert not check.plan and any(i["field"] == "candidates[0].command" and "Profile" in i["message"] for i in check.issues)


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
    use_model_profile(config, "example-model")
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
    use_model_profile(config, "example-model")
    config["tasks"]["entries"] = {"one": {"resources": ["gpu0", "gpu1"]}}
    path = write(tmp_path, config)
    assert main(["check", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["tasks"][0]["resources"] == ["gpu0", "gpu1"]
    assert main(["check", str(path)]) == 0
    output = capsys.readouterr().out
    assert "wf | workflow | example-model |" in output and "one | gpu0, gpu1 |" in output


def test_implicit_unified_profile_matches_auto_and_explicit_default(tmp_path, monkeypatch, capsys):
    config = fixture(tmp_path)
    config.pop("profile")
    config["candidates"] = [{"kind": "agent"}]
    monkeypatch.setattr(quickstart, "harness_executable", lambda kind, *args: kind == "claude-code")
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: False)
    monkeypatch.setattr(quickstart, "subscription_file", lambda *args: tmp_path / "fake-auth")
    plan = quickstart.preflight(config, tmp_path).require_plan().manifest
    assert plan == quickstart.preflight({**config, "profile": "default"}, tmp_path).require_plan().manifest
    assert plan["quickstart"]["profile"] == "local-auto"
    assert plan["candidates"][0]["id"] == "raw-agent"
    assert plan["candidates"][0]["usage"]["billing"] == "subscription"
    assert not config_path().exists()
    monkeypatch.chdir(tmp_path)
    assert main(["auto", "--with-baseline", "--tasks", "tasks", "--verifier", "verify.py", "--dry-run"]) == 0
    assert "raw-agent" in capsys.readouterr().out
    assert not quickstart.preflight({**config, "profile": "none"}, tmp_path).plan


def test_stable_raw_agent_id_and_reference_across_harnesses(tmp_path, monkeypatch):
    from cap_eval.reporting.report import comparison_reference
    config = fixture(tmp_path)
    config["candidates"] = [{"kind": "agent"}]
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: True)
    for harness in ("codex", "claude-code"):
        monkeypatch.setattr(quickstart, "harness_executable", lambda kind, *args: kind == harness)
        m = quickstart.preflight(config, tmp_path).require_plan().manifest
        assert m["candidates"][0]["id"] == "raw-agent"
        assert m["candidates"][0]["harness"] == harness
        assert comparison_reference(m) == "raw-agent"
    config["candidates"] = [{"kind": "agent", "harness": "codex"}, {"kind": "agent", "harness": "claude-code"}]
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    duplicate = quickstart.preflight(config, tmp_path)
    assert not duplicate.plan and any("raw-agent" in issue["message"] for issue in duplicate.issues)


def test_legacy_unprofiled_auto_resume_preserves_profile_and_raw_id(tmp_path, monkeypatch):
    fixture(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: True)
    legacy = {"workflows": [{"name": "wf", "path": "workflow.py"}], "baseline": True,
              "tasks": "tasks", "verifier": "verify.py"}
    old = quickstart.preflight(legacy, tmp_path, config_path=tmp_path / "auto.yaml").require_plan()
    assert "profile" not in old.manifest["quickstart"] and old.manifest["candidates"][1]["id"] == "raw-codex"
    out = tmp_path / "old-run"
    out.mkdir()
    prepare_run(old, out)
    args = ["auto", "--workflow", "wf=workflow.py", "--with-baseline", "--tasks", "tasks", "--verifier", "verify.py", "--prepare-only"]
    assert main([*args, "-o", str(out)]) == 0
    assert load_manifest(out) == old.manifest
    fresh = tmp_path / "fresh"
    assert main([*args, "-o", str(fresh)]) == 0
    m = load_manifest(fresh)
    assert m["quickstart"]["profile"] == "local-auto" and m["candidates"][1]["id"] == "raw-agent"
    assert main([*args, "--profile", "default", "-o", str(out)]) != 0
    (tmp_path / "workflow.py").write_text("print('different')\n", encoding="utf-8")
    assert main([*args, "-o", str(out)]) != 0
    assert load_manifest(out) == old.manifest


@pytest.mark.parametrize("initial_api", [False, True])
def test_resume_freezes_per_task_reviewer_route(tmp_path, monkeypatch, initial_api):
    config = fixture(tmp_path)
    (tmp_path / "rubric.md").write_text("Check output", encoding="utf-8")
    config.update(profile="default", verifier={"kind": "agent", "rubric": "rubric.md"})
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "subscription_file", lambda kind: tmp_path / "fake-auth" if kind == "codex" else None)
    monkeypatch.setattr(quickstart, "relay_ready", lambda meter, usage: initial_api and meter == "openai-relay")
    first = quickstart.preflight(config, tmp_path).require_plan().manifest
    expected = "api" if initial_api else "subscription"
    assert first["tasks"][0]["reviewer"]["credential_mode"] == expected
    # Environment changes: both the other CLI's API and the opposite credential route
    # may now be available. A historical auto choice is still frozen.
    monkeypatch.setattr(quickstart, "relay_ready", lambda meter, usage: not initial_api or meter == "anthropic-relay")
    same = quickstart.preflight(config, tmp_path, existing=first, credentials=False).require_plan().manifest
    assert same == first
    if initial_api:
        assert not quickstart.preflight(config, tmp_path, existing=first).plan
    else:
        monkeypatch.setattr(quickstart, "subscription_file", lambda *args: None)
        missing = quickstart.preflight(config, tmp_path, existing=first)
        assert not missing.plan and any("login" in i["message"] for i in missing.issues)
    config["verifier"]["usage"] = {"metering": "anthropic-relay"}
    changed = quickstart.preflight(config, tmp_path, existing=first, credentials=False).require_plan().manifest
    assert changed["tasks"][0]["reviewer"]["agent"] == "claude-code"
    assert changed["fingerprint"] != first["fingerprint"]


def test_auto_credential_selection_prefers_api_across_available_harnesses(tmp_path, monkeypatch):
    config = fixture(tmp_path)
    (tmp_path / "rubric.md").write_text("Check output", encoding="utf-8")
    config.update(profile="default", candidates=[{"kind": "agent"}], verifier={"kind": "agent", "rubric": "rubric.md"})
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "subscription_file", lambda kind: tmp_path / "fake-auth" if kind == "codex" else None)
    monkeypatch.setattr(quickstart, "relay_ready", lambda meter, usage: meter == "anthropic-relay")
    m = quickstart.preflight(config, tmp_path).require_plan().manifest
    assert m["candidates"][0]["harness"] == "claude-code"
    assert m["candidates"][0]["usage"]["metering"] == "anthropic-relay"
    assert m["tasks"][0]["reviewer"]["agent"] == "claude-code"
    config["candidates"][0]["harness"] = "codex"
    m = quickstart.preflight(config, tmp_path).require_plan().manifest
    assert m["candidates"][0]["usage"]["billing"] == "subscription"
    assert m["tasks"][0]["reviewer"]["agent"] == "claude-code"


@pytest.mark.parametrize("kind", ["agent", "skill"])
def test_explicit_native_command_infers_auto_harness_and_rejects_conflict(tmp_path, monkeypatch, kind):
    config = fixture(tmp_path)
    use_model_profile(config, "mock-model")
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: sample-skill\n---\nUse this.\n", encoding="utf-8")
    row = {"kind": kind, "command": ["claude", "-p"]}
    if kind == "skill":
        row["path"] = "skill"
    config["candidates"] = [row]
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: True)
    m = quickstart.preflight(config, tmp_path).require_plan().manifest
    assert m["candidates"][0]["harness"] == "claude-code"
    assert m["model"] == "mock-model"
    assert m["candidates"][0]["entry"] == ["claude", "--model", "mock-model", "-p"]
    row["harness"] = "codex"
    assert not quickstart.preflight(config, tmp_path).plan
    del row["harness"]
    row["usage"] = {"metering": "openai-relay"}
    assert not quickstart.preflight(config, tmp_path).plan


@pytest.mark.parametrize("inherited", [False, True])
def test_reject_subscription_with_api_metering_for_workflow(tmp_path, monkeypatch, inherited):
    config = fixture(tmp_path)
    config["candidates"][0]["usage"] = {"metering": "openai-relay"}
    target = config if inherited else config["candidates"][0]
    target.setdefault("usage", {})["billing"] = "subscription"
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: True)
    check = quickstart.preflight(config, tmp_path)
    assert not check.plan and any("subscription billing or API relay" in i["message"] for i in check.issues)


def test_explicit_third_party_subscription_gateway_uses_api_route(tmp_path, monkeypatch, capsys):
    config = fixture(tmp_path)
    (tmp_path / "rubric.md").write_text("Check output", encoding="utf-8")
    gateway = {"provider": "zhipu", "metering": "anthropic-relay", "billing": "subscription"}
    config.update(profile="local-api", verifier={"kind": "agent", "rubric": "rubric.md", "usage": gateway})
    config["candidates"][0]["usage"] = gateway
    config["candidates"].append({"kind": "agent", "usage": gateway})
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: True)
    monkeypatch.setattr(quickstart, "subscription_file", lambda *args: None)
    m = quickstart.preflight(config, tmp_path).require_plan().manifest
    assert all(c["usage"]["billing"] == "subscription" and c["usage"]["metering"] == "anthropic-relay"
               and c.get("credential_mode") != "subscription" for c in m["candidates"])
    assert m["candidates"][1]["harness"] == "claude-code"
    assert m["tasks"][0]["reviewer"]["credential_mode"] == "api"
    assert main(["check", str(write(tmp_path, config))]) == 0
    assert "subscription (API relay)" in capsys.readouterr().out
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: False)
    assert quickstart.preflight(config, tmp_path, existing=m, credentials=False).require_plan().manifest == m
    assert not quickstart.preflight(config, tmp_path).plan


@pytest.mark.parametrize("inherited", [False, True])
def test_benchflow_rejects_unsupported_relay_metering(tmp_path, monkeypatch, inherited):
    config = fixture(tmp_path)
    use_model_profile(config, "mock-model")
    config["candidates"] = [{"id": "native", "kind": "benchflow", "agent": "codex"}]
    config["tasks"]["entries"] = {"one": {"backend": "benchflow", "benchflow_target": "tasks/one"}}
    config["verifier"] = {"kind": "benchflow"}
    target = config if inherited else config["candidates"][0]
    target["usage"] = {"metering": "openai-relay"}
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: True)
    check = quickstart.preflight(config, tmp_path)
    assert not check.plan and any("BenchFlow" in i["message"] and "metering" in i["message"] for i in check.issues)
    target["usage"] = {"billing": "api"}
    assert quickstart.preflight(config, tmp_path).plan


@pytest.mark.parametrize("verifier", [{"path": "verify-other.py"}, {"command": ["python", "{root}/verify-other.py"]}])
def test_auto_export_outside_project_preserves_task_override_paths(tmp_path, monkeypatch, verifier):
    root = tmp_path / "project"
    root.mkdir()
    fixture(root)
    (root / "other.md").write_text("Alternative prompt", encoding="utf-8")
    initial = root / "initial"
    initial.mkdir()
    (initial / "seed.txt").write_text("seed", encoding="utf-8")
    (root / "verify-other.py").write_text((root / "verify.py").read_text(encoding="utf-8"), encoding="utf-8")
    (root / "tasks/one/task.yaml").write_text(yaml.safe_dump({"prompt": "other.md", "workspace": "initial",
        "verifier": {"kind": "script", **verifier}, "metrics": {"quality": "higher"}}), encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    # A same-named grader at the export destination must never be substituted.
    (elsewhere / "verify-other.py").write_text("raise RuntimeError('wrong grader')\n", encoding="utf-8")
    exported = elsewhere / "eval.yaml"
    monkeypatch.chdir(root)
    assert main(["auto", "--workflow", "wf=workflow.py", "--tasks", "tasks", "--verifier", "verify.py", "--dry-run", "--write-config", str(exported)]) == 0
    assert main(["check", str(exported)]) == 0
    out = tmp_path / "run"
    assert main(["run", str(exported), "-o", str(out)]) == 0
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert report["candidates"][0]["passed_runs"] == 1
    task = load_manifest(out)["tasks"][0]
    assert task["metrics"] == {"quality": "higher"}
    assert task["verifier_files"][0]["path"].endswith("project/verify-other.py")


def test_auto_export_rebases_agent_verifier_assets(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    fixture(root)
    (root / "rubric.md").write_text("Check output", encoding="utf-8")
    (root / "skill").mkdir()
    (root / "skill/SKILL.md").write_text("---\nname: review-skill\n---\nReview.\n", encoding="utf-8")
    (root / "tool.py").write_text("pass\n", encoding="utf-8")
    (root / "tasks/one/task.yaml").write_text(yaml.safe_dump({"verifier": {"kind": "agent", "rubric": "rubric.md",
        "skills": ["skill"], "tools": {"gate": "tool.py"}}}), encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    path = elsewhere / "eval.yaml"
    monkeypatch.chdir(root)
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: True)
    assert main(["auto", "--workflow", "wf=workflow.py", "--tasks", "tasks", "--verifier", "verify.py", "--dry-run", "--write-config", str(path)]) == 0
    plan = load_plan(path)
    reviewer = plan.manifest["tasks"][0]["reviewer"]
    assert plan.sources[Path(reviewer["rubrics"][0]["path"])][0] == root / "rubric.md"
    assert plan.sources[Path(reviewer["skills"][0]["artifact"]["path"])][0] == root / "skill"
    assert plan.sources[Path(reviewer["tools"][0]["script"]["path"])][0] == root / "tool.py"


@pytest.mark.parametrize("mode", ["docker", "adapter"])
def test_auto_export_root_dependent_configs_are_not_relocated(tmp_path, monkeypatch, capsys, mode):
    root = tmp_path / "project"
    root.mkdir()
    fixture(root)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    output = elsewhere / "eval.yaml"
    monkeypatch.chdir(root)
    args = ["auto", "--workflow", "wf=workflow.py", "--tasks", "tasks", "--verifier", "verify.py", "--dry-run", "--write-config", str(output)]
    if mode == "docker":
        args += ["--image", "placeholder:v1"]
    else:
        (root / "tasks/one/task.yaml").write_text("adapter: test-adapter\n", encoding="utf-8")
    assert main(args) == 1
    assert not output.exists()
    assert "original project directory" in capsys.readouterr().out
