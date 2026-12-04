import json
from pathlib import Path

import pytest
import yaml

from cap_eval.cli import main
from cap_eval.planning import quickstart
from cap_eval.planning.config import load_mapping, load_manifest, load_plan
from cap_eval.planning.profiles import config_path, merge_config, load_software
from cap_eval.storage import EvalError


def write_profiles(profiles, default):
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"default_profile": default, "profiles": profiles}), encoding="utf-8")
    return path


def test_config_lifecycle_and_no_overwrite(capsys):
    path = config_path()
    assert main(["config", "show"]) == 0
    assert "built-in defaults" in capsys.readouterr().out
    assert not path.exists()
    assert main(["config", "init"]) == 0
    original = path.read_bytes()
    assert main(["config", "init"]) == 1
    assert path.read_bytes() == original
    assert main(["config", "use", "local-claude"]) == 0
    assert load_mapping(path)["default_profile"] == "local-claude"
    assert main(["config", "show", "--profile", "local-codex"]) == 0
    assert "local-codex" in capsys.readouterr().out
    assert main(["config", "use", "bogus"]) == 1
    assert load_mapping(path)["default_profile"] == "local-claude"


def test_resolution_precedence_and_legacy():
    business = {"skills": ["skill"], "tasks": "tasks", "verifier": {"rubric": "acceptance.md"}, "model": "project-model", "defaults": {"timeout_seconds": 9}}
    assert merge_config(business) == (business, None)
    merged, name = merge_config({**business, "profile": "default"})
    assert name == "local-auto"
    assert merged["verifier"]["runtime"] == "local"
    write_profiles({"team": {"runtime": "docker", "image": "review:v1", "machines": ["ssh://team"], "harness": "codex", "model": "machine-model", "credential_mode": "api", "defaults": {"timeout_seconds": 600, "verifier_timeout_seconds": 700}, "pricing": "prices.json", "reviewer": {"model": "judge-model"}}, "laptop": {"harness": "claude-code", "credential_mode": "subscription"}}, "team")
    merged, name = merge_config(business)
    assert name == "team"
    assert merged["model"] == "project-model"
    assert merged["defaults"] == {"timeout_seconds": 9, "verifier_timeout_seconds": 700}
    assert merged["pricing"] == str(config_path().parent / "prices.json")
    assert merged["machines"] == ["ssh://team"]
    assert merged["verifier"] == {"agent": "codex", "model": "judge-model", "runtime": "docker", "usage": {"billing": "api"}, "rubric": "acceptance.md"}
    merged, name = merge_config({**business, "profile": "team"}, "laptop")
    assert name == "laptop" and merged["harness"] == "claude-code"
    assert merged["trusted_local_subscription"] is True
    assert merged["usage"]["billing"] == "subscription"
    assert merge_config({**business, "profile": "team"}, "none") == (business, None)
    full = {"tasks": [], "candidates": []}
    assert merge_config(full) == (full, None)
    with pytest.raises(EvalError, match="compact YAML"):
        merge_config({**full, "profile": "team"})


@pytest.mark.parametrize("invalid,match", [
    ({"skills": ["not-business"]}, "infrastructure"),
    ({"credential_mode": "bad"}, "credential_mode"),
    ({"runtime": "docker", "image": "x", "credential_mode": "subscription"}, "trusted local"),
    ({"runtime": "docker", "image": ""}, "requires image"),
    ({"env": {"OPENAI_API_KEY": "mock-secret"}}, "host environment"),
    ({"reviewer": {"rubric": "private.md"}}, "infrastructure"),
])
def test_reject_bad_profiles(invalid, match):
    write_profiles({"bad": invalid}, "bad")
    with pytest.raises(EvalError, match=match):
        load_software()


def test_profile_check_uses_available_authenticated_cli(monkeypatch, capsys):
    assert main(["config", "init"]) == 0
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: False)
    monkeypatch.setattr(quickstart, "subscription_file", lambda kind: Path("fake-auth") if kind == "claude-code" else None)
    capsys.readouterr()
    assert main(["config", "check", "--json"]) == 0
    output = capsys.readouterr().out
    data = json.loads(output)
    assert data["profile"] == "local-auto"
    assert data["candidates"][0]["id"] == "raw-claude-code"
    assert data["tasks"][0]["verifier"] == "agent · claude-code"
    assert data["tasks"][0]["verifier_kind"] == "agent"
    assert main(["config", "check", "--profile", "local-api"]) == 1
    assert "credentials" in capsys.readouterr().out


def test_actual_offline_run_inherits_and_freezes_profile(tmp_path, monkeypatch, capsys):
    write_profiles({"local": {"runtime": "local", "model": "auto", "defaults": {"timeout_seconds": 20}}}, "local")
    target = tmp_path / "project"
    assert main(["init", str(target), "--template", "script"]) == 0
    monkeypatch.chdir(target)
    config = load_mapping(Path("eval.yaml"))
    config.pop("profile")
    Path("eval.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    capsys.readouterr()
    assert main(["check", "--json"]) == 0
    output = capsys.readouterr().out
    assert json.loads(output)["profile"] == "local"
    assert load_plan(Path("eval.yaml")).manifest["timeout_seconds"] == 20
    assert main(["run", "-o", "out"]) == 0
    manifest = load_manifest(Path("out"))
    assert manifest["quickstart"]["profile"] == "local"
    assert manifest["timeout_seconds"] == 20
    write_profiles({"local": {"runtime": "local", "defaults": {"timeout_seconds": 40}}}, "local")
    assert main(["run", "-o", "out"]) == 1
    assert load_manifest(Path("out")) == manifest
    assert main(["check", "--profile", "none"]) == 0


def test_auto_export_keeps_profile_reference(tmp_path, monkeypatch):
    assert main(["config", "init"]) == 0
    target = tmp_path / "project"
    assert main(["init", str(target), "--template", "skill"]) == 0
    monkeypatch.chdir(target)
    monkeypatch.setattr(quickstart, "harness_executable", lambda kind, *args: kind == "codex")
    monkeypatch.setattr(quickstart, "subscription_file", lambda kind: Path("fake-auth"))
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: False)
    assert main(["auto", "--skill", "skills/word-count", "--with-baseline", "--tasks", "tasks", "--verifier", "verify.py", "--profile", "local-codex", "--dry-run", "--write-config", "export.yaml"]) == 0
    exported = load_mapping(Path("export.yaml"))
    assert exported["profile"] == "local-codex"
    assert not {"harness", "model", "usage", "trusted_local_subscription"}.intersection(exported)
    assert main(["check", "export.yaml"]) == 0
    assert not Path("runs").exists()


def test_legacy_explicit_docker_overrides_local_defaults():
    write_profiles({"local": {"runtime": "local", "harness": "codex", "credential_mode": "subscription", "reviewer": {"runtime": "local"}}}, "local")
    project = {"skills": ["skill"], "tasks": "tasks", "image": "custom:v1", "verifier": {"agent": "codex", "rubric": "acceptance.md"}}
    merged, _ = merge_config(project)
    assert merged["trusted_local_subscription"] is False
    assert merged["usage"]["billing"] == "api"
    assert merged["verifier"]["usage"]["billing"] == "api"
    assert merged["verifier"]["runtime"] == "docker"


def test_reviewer_subscription_can_be_independent_of_candidate_api():
    write_profiles({"mixed": {"runtime": "local", "harness": "codex", "credential_mode": "api", "reviewer": {"agent": "claude-code", "credential_mode": "subscription"}}}, "mixed")
    merged, _ = merge_config({"skills": ["skill"], "tasks": "tasks", "verifier": {"rubric": "acceptance.md"}})
    assert merged["trusted_local_subscription"] is True
    assert merged["usage"]["billing"] == "api"
    assert merged["verifier"]["usage"]["billing"] == "subscription"
