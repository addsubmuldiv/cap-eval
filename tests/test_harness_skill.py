import json
from pathlib import PurePosixPath, PureWindowsPath
import subprocess
from types import SimpleNamespace

import pytest

from cap_eval.sandbox import command_sandbox
from cap_eval.execution import runner
from cap_eval.execution.harness import skill_activation
from cap_eval.native_harness import skill_installation
from cap_eval.storage import EvalError, path_digest


def package(root, frontmatter="name: verify-totals\ndescription: Check order totals"):
    root.mkdir()
    (root / "SKILL.md").write_text(f"---\n{frontmatter}\n---\nInspect the input.\n", encoding="utf-8")
    (root / "reference.txt").write_text("selected skill asset", encoding="utf-8")
    return root


def spec(artifact, harness="codex"):
    return {"id": "proposal", "kind": "skill", "harness": harness,
            "artifact": {"sha256": path_digest(artifact), "path": "artifacts/proposal"}}


@pytest.mark.parametrize(("harness", "relative"), [("codex", ".agents"), ("claude-code", ".claude"), ("claude", ".claude")])
def test_frozen_name_selects_the_harness_user_skill_directory(tmp_path, harness, relative):
    artifact = package(tmp_path / "artifact")
    home = tmp_path / "private-home"
    assert skill_installation(spec(artifact, harness), artifact, home) == home / relative / "skills/verify-totals"
    assert not home.exists()


def test_windows_codex_uses_private_codex_home_and_linux_keeps_native_agents_home(tmp_path):
    artifact = package(tmp_path / "artifact")
    win = PureWindowsPath("C:/trial/home")
    posix = PurePosixPath("/trial/home")
    assert skill_installation(spec(artifact), artifact, win, local=True) == win / ".codex/skills/verify-totals"
    assert skill_installation(spec(artifact), artifact, posix, local=True) == posix / ".agents/skills/verify-totals"
    assert skill_installation(spec(artifact, "claude-code"), artifact, win, local=True) == win / ".claude/skills/verify-totals"


@pytest.mark.parametrize("name", ["../other", "/host/root", "a/b", "nul", "two skills"])
def test_rejects_names_that_cannot_be_used_as_a_skill_directory(tmp_path, name):
    artifact = package(tmp_path / "artifact", f"name: '{name}'")
    with pytest.raises(EvalError, match="name"):
        skill_installation(spec(artifact), artifact, tmp_path / "home")


def test_rejects_changed_or_multiple_skills_and_unfrozen_sources(tmp_path):
    artifact = package(tmp_path / "artifact")
    frozen = spec(artifact)
    (artifact / "reference.txt").write_text("changed")
    with pytest.raises(EvalError, match="frozen"):
        skill_installation(frozen, artifact, tmp_path / "home")
    with pytest.raises(EvalError, match="frozen"):
        skill_installation({**frozen, "artifact": None}, artifact, tmp_path / "home")
    package(artifact / "peer")
    with pytest.raises(EvalError, match="one SKILL.md"):
        skill_installation(spec(artifact), artifact, tmp_path / "home")
    (artifact / "SKILL.md").unlink()
    with pytest.raises(EvalError, match="one SKILL.md"):
        skill_installation(spec(artifact), artifact, tmp_path / "home")


def test_raw_workflow_or_custom_harness_has_no_automatic_install(tmp_path):
    artifact = package(tmp_path / "artifact")
    skill = spec(artifact)
    for item, directory in (({**skill, "kind": "native"}, artifact), ({**skill, "kind": "workflow"}, artifact),
                            ({**skill, "harness": "custom"}, artifact), (skill, None), (None, artifact)):
        assert skill_installation(item, directory, PurePosixPath("/home/agent")) is None


@pytest.mark.parametrize(("harness", "target"), [("codex", ".agents"), ("claude-code", ".claude")])
def test_candidate_only_mounts_the_selected_native_skill_readonly(tmp_path, monkeypatch, harness, target):
    artifact = package(tmp_path / "selected")
    package(tmp_path / "other")
    attempt = tmp_path / "attempt"
    work = attempt / "workspace"
    work.mkdir(parents=True)
    prompt = attempt / "prompt"
    prompt.write_text("public")
    candidate = spec(artifact, harness)
    context = SimpleNamespace(candidate=candidate, config_dir=tmp_path, attempt_dir=attempt, workspace=work,
                              prompt=prompt, model="model", slot=SimpleNamespace(task_id="t", candidate_id="s", repeat=1))
    creates = []

    def docker(args, **options):
        if args[0] == "create":
            creates.append(args)
        return "exited 0" if args[0] == "inspect" else ""

    monkeypatch.setattr(command_sandbox, "checked_docker", docker)
    monkeypatch.setattr(command_sandbox.subprocess, "run", lambda args, **kwargs: subprocess.CompletedProcess(args, 0))
    options = {"sandbox": {"image": "sha256:" + "a" * 64}, "artifact": artifact}
    result = command_sandbox.run_docker_phase(["mock-cli"], [], context, "candidate", 2, **options)
    install_path = f"/home/capeval/{target}/skills/verify-totals"
    assert result["skill_installation"] == {"harness": harness, "name": "verify-totals", "path": install_path,
                                           "method": "read-only-bind", "trigger_status": "unknown"}
    assert command_sandbox.bind(artifact, install_path)[1] in creates[0]
    assert command_sandbox.bind(artifact, "/artifact")[1] in creates[0]
    assert str(tmp_path / "other") not in " ".join(creates[0])
    verifier = command_sandbox.run_docker_phase(["mock-grade"], [], context, "verifier", 2, **options)
    assert "skill_installation" not in verifier and str(artifact) not in " ".join(creates[1])


CLAUDE = ["claude", "-p", "--output-format", "stream-json", "--verbose"]
INSTALLED = {"name": "verify-totals", "harness": "claude-code", "trigger_status": "unknown"}


def event(role, block, **metadata):
    return {"type": role, "session_id": "session-one", "message": {"role": role, "content": [block]}, **metadata}


def skill_call(identifier, name="verify-totals", tool="Skill", **metadata):
    return event("assistant", {"type": "tool_use", "id": identifier, "name": tool, "input": {"skill": name}}, **metadata)


def tool_result(identifier, *, error=False, **metadata):
    block = {"type": "tool_result", "tool_use_id": identifier, "content": "finished"}
    if error:
        block["is_error"] = True
    return event("user", block, **metadata)


def test_runner_checks_the_selected_skill_in_native_stream_and_preserves_verdict(tmp_path, monkeypatch):
    events = [skill_call("one"), tool_result("one"), skill_call("one"), tool_result("one"),
              skill_call("two"), tool_result("two", tool_use_result={"success": True}),
              skill_call("denied"), tool_result("denied", error=True),
              skill_call("error"), tool_result("error", tool_use_result={"success": False}),
              skill_call("other", "plugin:verify-totals"), tool_result("other"),
              skill_call("read", tool="Read"), tool_result("read"), skill_call("pending"),
              skill_call("replayed"), tool_result("replayed", isReplay=True),
              skill_call("cross"), tool_result("cross", session_id="another-session"),
              skill_call("ambiguous"), skill_call("ambiguous", "another-skill"), tool_result("ambiguous"),
              skill_call("conflict"), tool_result("conflict"), tool_result("conflict", error=True),
              skill_call("child", parent_tool_use_id="parent"), tool_result("child")]

    def run_command(argv, files, context, phase, timeout, **options):
        outcome = {"argv": argv, "status": "exited", "returncode": 0}
        if phase == "candidate":
            stdout = tmp_path / "candidate.stdout.log"
            stdout.write_bytes(b"ordinary CLI output\n{broken JSON\n"
                               + b"\n".join(json.dumps(item).encode() for item in events) + b"\n{truncated")
            return {**outcome, "skill_installation": INSTALLED}
        (tmp_path / "verdict.json").write_text('{"verdict":"pass"}', encoding="utf-8")
        return outcome

    monkeypatch.setattr(runner, "run_command", run_command)
    result = runner.command_trial({"timeout_seconds": 5, "verifier_timeout_seconds": 5},
                                  {"verifier": ["grade"], "verifier_files": []},
                                  {"entry": CLAUDE, "entry_files": [], "usage": {"format": "claude-code"}},
                                  SimpleNamespace(attempt_dir=tmp_path, model="fixture"))
    assert result["verdict"] == "pass"
    assert result["activation"] == {"installation": INSTALLED, "trigger_status": "confirmed", "invocations": 2,
                                    "source": "claude-code:stream-json", "tool_use_ids": ["one", "two"]}


@pytest.mark.parametrize("argv,harness", [
    (["wrapper", *CLAUDE], "claude-code"), (["claude", "-p", "--output-format=json"], "claude-code"),
    (["claude", "-p", "--", "--output-format", "stream-json"], "claude-code"),
    (["claude", "--output-format", "stream-json"], "claude-code"), (CLAUDE, "codex"),
    ([*CLAUDE, "--output-format", "text"], "claude-code"),
])
def test_other_commands_and_formats_never_gain_invocations_from_json_looking_stdout(tmp_path, argv, harness):
    log = tmp_path / "candidate.stdout.log"
    log.write_text("\n".join(map(json.dumps, [skill_call("real"), tool_result("real")])), encoding="utf-8")
    result = skill_activation({**INSTALLED, "harness": harness}, argv, log)
    assert result["trigger_status"] == "unknown" and result["invocations"] is None and result["source"] is None


def test_missing_malformed_oversized_and_unpaired_events_stay_unknown(tmp_path, monkeypatch):
    from cap_eval.execution import harness
    monkeypatch.setattr(harness, "MAX_EVENT_BYTES", 512)
    log = tmp_path / "missing"
    command = [r"C:\Tools\claude.cmd", "--print", "--output-format=stream-json"]
    assert skill_activation(INSTALLED, command, log)["trigger_status"] == "unknown"
    events = [tool_result("early"), skill_call("early"), event("user", {"type": "text", "text": "/skills/verify-totals"}),
              {"type": "system", "subtype": "init", "skills": ["verify-totals"]},
              skill_call("bad"), tool_result("bad", session_id=["invalid"]), {"message": []}, []]
    log.write_bytes(b"\xff\xfebroken\n" + b" " * 1024 + json.dumps(skill_call("large")).encode() + b"\n"
                    + b"\n".join(json.dumps(item).encode() for item in [tool_result("large"), *events]))
    assert skill_activation(INSTALLED, command, log)["invocations"] is None
    with log.open("ab") as stream:
        stream.write(b"\n" + json.dumps(skill_call("complete")).encode() + b"\n" + json.dumps(tool_result("complete")).encode())
    assert skill_activation(INSTALLED, command, log)["tool_use_ids"] == ["complete"]
