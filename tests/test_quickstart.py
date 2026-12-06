import json
import os
import shlex
import sys

import pytest

from cap_eval.cli import main
from cap_eval.planning import quickstart
from cap_eval.storage import read_json


def sample(root):
    task = root / "tasks" / "one"
    task.mkdir(parents=True)
    (task / "prompt.md").write_text("make answer", encoding="utf-8")
    (task / "task.yaml").write_text("timeout_seconds: 11\nverifier_timeout_seconds: 12\n", encoding="utf-8")
    (root / "workflow.py").write_text(
        "import os\nfrom pathlib import Path\n"
        "assert os.environ['CAP_EVAL_TIMEOUT_SECONDS'] == '11'\n"
        "Path('answer').write_text(Path(os.environ['CAP_EVAL_PROMPT_FILE']).read_text())\n",
        encoding="utf-8",
    )
    (root / "verify.py").write_text(
        "import os\nfrom pathlib import Path\n"
        "assert os.environ['CAP_EVAL_TIMEOUT_SECONDS'] == '12'\n"
        "assert Path(os.environ['CAP_EVAL_WORKSPACE'], 'answer').read_text() == 'make answer'\n"
        "Path(os.environ['CAP_EVAL_VERDICT_FILE']).write_text('{\"verdict\": \"pass\"}')\n",
        encoding="utf-8",
    )
    config = root / "eval.yaml"
    config.write_text("workflows:\n  - name: review\n    path: workflow.py\ntasks: tasks\nverifier: verify.py\n",
                      encoding="utf-8")
    return config


def test_compact_check_run_resume_and_auto(tmp_path, monkeypatch, capsys):
    config = sample(tmp_path)
    out = tmp_path / "evaluation"
    assert main(["check", str(config), "--json"]) == 0
    check = json.loads(capsys.readouterr().out)
    assert check["tasks"][0]["timeout_seconds"] == 11
    assert not out.exists()

    assert main(["run", str(config), "-o", str(out)]) == 0
    assert main(["run", str(config), "-o", str(out)]) == 0
    record, = out.glob("trials/*/*/*/*/record.json")
    assert read_json(record)["verdict"] == "pass"
    assert read_json(out / "manifest.json")["infra_retries"] == 1

    monkeypatch.chdir(tmp_path)
    # Explicitly select the same unprofiled conditions as the legacy compact YAML.
    assert main(["auto", "--workflow", "review=workflow.py", "--tasks", "tasks",
                 "--verifier", "verify.py", "--profile", "none", "-o", "auto-output"]) == 0
    assert read_json(tmp_path / "auto-output" / "manifest.json")["fingerprint"] == read_json(out / "manifest.json")["fingerprint"]


def test_check_shows_independent_input_errors(tmp_path, capsys):
    config = tmp_path / "eval.yaml"
    config.write_text("skills: [missing-skill]\nworkflows:\n  - name: review\n    path: absent.py\n"
                      "tasks: missing-tasks\nverifier: absent-verifier.py\n", encoding="utf-8")
    assert main(["check", str(config), "--json"]) == 1
    issues = json.loads(capsys.readouterr().out)["issues"]
    assert {item["field"] for item in issues} == {"skills[0]", "workflows[0].path", "tasks", "verifier"}


def test_windows_native_codex_prefers_mxc_with_workspace_write_and_preserves_old_archives(monkeypatch):
    monkeypatch.setattr(quickstart.sys, "platform", "win32")
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: True)
    config = {"harness": "codex"}
    check = quickstart.Check()
    preference = "features.prefer_mxc=true"

    local = quickstart.native_template(config, None, check, None)["entry"]
    assert preference in local and local[local.index("--sandbox") + 1] == "workspace-write"
    container = quickstart.native_template(config, {"image": "test"}, check, None)["entry"]
    assert preference not in container and container[container.index("--sandbox") + 1] == "danger-full-access"

    old_container = local[:1] + local[3:]
    prior = {"quickstart": {"harness": "codex"}, "candidates": [{"harness": "codex", "entry": old_container}]}
    assert quickstart.native_template(config, {"image": "test"}, check, prior)["entry"] == old_container
    prior["candidates"][0]["entry"] = local
    assert quickstart.native_template(config, None, check, prior)["entry"] == local
    benchflow = {"candidates": [{"harness": "codex", "entry": None}]}
    assert quickstart.native_template(config, None, check, benchflow)["entry"] == old_container


@pytest.mark.parametrize("failure", [False, True])
def test_codex_command_preflight_reports_actual_container_probe(monkeypatch, failure):
    observed = []

    def probe(sandbox, executable, mode, *, remote):
        observed.append((sandbox["image"], executable, mode, remote))
        if failure:
            raise quickstart.EvalError("bwrap: No permissions to create a new namespace")

    monkeypatch.setattr(quickstart, "probe_codex_command", probe)
    check = quickstart.Check()
    candidate = {"id": "raw", "harness": "codex", "entry": ["codex", "exec", "--sandbox=workspace-write"]}
    quickstart.probe_candidate_commands(check, {"image": "test"}, [candidate], (), dynamic=False)
    assert observed == [("test", "codex", "workspace-write", None)]
    assert check.summary()["command_probes"] == [{"host": "local", "mode": "workspace-write", "ok": not failure}]
    assert bool(check.issues) is failure
    if failure:
        assert check.issues[0]["field"] == "codex.sandbox" and check.issues[0]["severity"] == "error"


def test_skill_and_baseline_use_isolated_homes_and_stdin(tmp_path, monkeypatch):
    sample(tmp_path)
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: sample-skill\n---\nUse this.\n", encoding="utf-8")
    (tmp_path / "verify.py").write_text(
        "import os\nfrom pathlib import Path\n"
        "has_skill = Path(os.environ['CAP_EVAL_WORKSPACE'], 'answer').read_text() == 'True'\n"
        "assert has_skill == (os.environ['CAP_EVAL_CANDIDATE_ID'] == 'sample-skill')\n"
        "Path(os.environ['CAP_EVAL_VERDICT_FILE']).write_text('{\"verdict\": \"pass\"}')\n",
        encoding="utf-8",
    )
    cli = tmp_path / "client.py"
    cli.write_text(
        "import os, sys\nfrom pathlib import Path\n"
        "installed = Path(os.environ['CLAUDE_CONFIG_DIR'], 'skills', 'sample-skill', 'SKILL.md').is_file()\n"
        "prompt = sys.stdin.read()\n"
        "assert prompt.startswith('make answer') and ('/sample-skill' in prompt) == installed\n"
        "Path('answer').write_text(str(installed))\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        (tmp_path / "claude.cmd").write_text(f'@"{sys.executable}" "{cli}" %*\n', encoding="utf-8")
    else:
        shim = tmp_path / "claude"
        shim.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(cli))} \"$@\"\n", encoding="utf-8")
        shim.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-host-key")
    monkeypatch.chdir(tmp_path)
    assert main(["auto", "--skill", "skill", "--harness", "claude-code", "--with-baseline",
                 "--tasks", "tasks", "--verifier", "verify.py", "-o", "auto-output"]) == 0
    records = {record["candidate_id"]: record["verdict"] for record in
               map(read_json, (tmp_path / "auto-output").glob("trials/*/*/*/*/record.json"))}
    assert records == {"raw-agent": "pass", "sample-skill": "pass"}


def test_resume_inspects_frozen_id_instead_of_changed_tag(tmp_path, monkeypatch):
    config = sample(tmp_path)
    with config.open("a", encoding="utf-8") as stream:
        stream.write("image: eval:dev\n")
    calls = []
    frozen = "sha256:" + "1" * 64
    tag_value = frozen

    def docker(args):
        if args[0] == "run":
            assert args[-3:] == ['command -v "$1"', "capeval", "python3"]
            return "python3"
        target = args[-1]
        calls.append(target)
        return tag_value if target == "eval:dev" else target

    monkeypatch.setattr(quickstart, "checked_docker", docker)
    out = tmp_path / "run"
    cmd = ["run", str(config), "-o", str(out), "--prepare-only"]
    assert main(cmd) == 0
    tag_value = "sha256:" + "2" * 64
    assert main(cmd) == 0
    assert calls == ["eval:dev", frozen]
    assert read_json(out / "manifest.json")["tasks"][0]["sandbox"]["image"] == frozen


@pytest.mark.parametrize("remote", [False, True])
def test_compact_freezes_training_container_options(tmp_path, monkeypatch, remote):
    from cap_eval.sandbox.resource_pool import HostStatus

    path = sample(tmp_path)
    digest = "sha256:" + "1" * 64
    config = quickstart.load_mapping(path)
    options = {
        "shm_size": "8g", "pids_limit": 4096, "tmpfs_exec": True,
        "init_shell": ". /opt/ascend/set_env.sh", "env": {"CANN_HOME": "/opt/ascend"},
    }
    check = quickstart.preflight({**config, **options}, tmp_path, credentials=False)
    assert any(issue["field"] == "image" for issue in check.issues)
    config.update(image="eval:dev", **options)
    if remote:
        config["machines"] = ["ssh://worker"]
        monkeypatch.setattr(quickstart.resource_pool, "probe_host",
                            lambda host, *args, **kwargs: HostStatus(host, digest, (), ("python3",), "a" * 64))
    else:
        monkeypatch.setattr(quickstart, "inspect_image", lambda *args: digest)
        monkeypatch.setattr(quickstart, "docker_program", lambda *args: True)

    sandbox = quickstart.preflight(config, tmp_path, credentials=False).require_plan().manifest["tasks"][0]["sandbox"]
    assert {key: sandbox[key] for key in options} == options
    check = quickstart.preflight({**config, "env": {"HOME": "/override"}}, tmp_path, credentials=False)
    assert any("sandbox.env cannot override reserved variable: HOME" in issue["message"] for issue in check.issues)


def test_duplicate_candidate_ids_are_reported_with_other_errors(tmp_path, capsys):
    config = sample(tmp_path)
    with config.open("r+", encoding="utf-8") as stream:
        contents = stream.read()
        stream.seek(0)
        stream.write(contents.replace("tasks: tasks", "  - name: Review\n    path: workflow.py\ntasks: tasks")
                     .replace("verify.py", "missing.py"))
    assert main(["check", str(config), "--json"]) == 1
    issues = json.loads(capsys.readouterr().out)["issues"]
    assert any("Duplicate candidates id: Review" in issue["message"] for issue in issues)
    assert any(issue["field"] == "verifier" for issue in issues)


def test_compact_verifier_cannot_be_part_of_the_candidate_workspace(tmp_path, capsys):
    config = sample(tmp_path)
    workspace = tmp_path / "tasks" / "one" / "workspace"
    workspace.mkdir()
    (tmp_path / "verify.py").rename(workspace / "verify.py")
    config.write_text(config.read_text().replace("verifier: verify.py", "verifier: tasks/one/workspace/verify.py"))
    assert main(["check", str(config), "--json"]) == 1
    issues = json.loads(capsys.readouterr().out)["issues"]
    assert any("contains a verifier file" in issue["message"] for issue in issues)


def test_terminal_progress_keeps_report_path_on_stdout(tmp_path, monkeypatch, capsys):
    config = sample(tmp_path)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    out = tmp_path / "run"
    assert main(["run", str(config), "-o", str(out)]) == 0
    streams = capsys.readouterr()
    assert streams.out.strip() == str(out / "report-latest.md")
    assert "one/review #1  local" in streams.err
    assert "candidate" in streams.err and "verifier" in streams.err
    assert "1/1  pass 1" in streams.err
    assert main(["run", str(config), "-o", str(out)]) == 0
    assert "reused 1" in capsys.readouterr().err


def test_check_rejects_docker_image_without_python(tmp_path, monkeypatch, capsys):
    config = sample(tmp_path)
    with config.open("a", encoding="utf-8") as stream:
        stream.write("image: example:dev\n")

    def docker(args):
        if args[0] == "image":
            return "sha256:" + "d" * 64
        raise quickstart.EvalError("python3 not found")

    monkeypatch.setattr(quickstart, "checked_docker", docker)
    assert main(["check", str(config), "--json"]) == 1
    assert any("Install python3" in issue["message"] for issue in json.loads(capsys.readouterr().out)["issues"])


def test_check_reports_unavailable_docker_for_standard_config(tmp_path, monkeypatch, capsys):
    sample(tmp_path)
    (tmp_path / "workspace").mkdir()
    image = "sha256:" + "2" * 64
    config = tmp_path / "standard.yaml"
    config.write_text(
        "schema_version: 1\nmodel: local\ntimeout_seconds: 10\n"
        f"sandbox: {{image: {image}}}\n"
        "candidates: [{id: review, artifact_ref: v1, entry: ['{python}', '{root}/workflow.py']}]\n"
        "tasks: [{id: one, prompt: tasks/one/prompt.md, workspace: workspace}]\n",
        encoding="utf-8",
    )

    def docker(args):
        raise FileNotFoundError("no docker")

    monkeypatch.setattr(quickstart, "checked_docker", docker)
    assert main(["check", str(config), "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["machines"][0]["status"] == "unavailable"
    assert "Install Docker" in result["issues"][0]["message"]


@pytest.mark.parametrize(("network", "extra", "field", "detail"), [
    ("none", "usage: {metering: openai-relay}\n", "usage", "Set sandbox.network to relay"),
    ("codex", "usage: {metering: openai-relay}\n", "usage", "Set sandbox.network to relay"),
    ("relay", "", "credentials", "anthropic-relay"),
])
def test_standard_preflight_matches_sandbox_metering_modes(tmp_path, monkeypatch, capsys, network, extra, field, detail):
    sample(tmp_path)
    (tmp_path / "workspace").mkdir()
    image = "sha256:" + "3" * 64
    config = tmp_path / "standard.yaml"
    config.write_text(
        "schema_version: 1\nmodel: local\ntimeout_seconds: 10\n"
        f"sandbox: {{image: {image}, network: {network}}}\n{extra}"
        "candidates: [{id: review, artifact_ref: v1, entry: ['{python}', '{root}/workflow.py']}]\n"
        "tasks: [{id: one, prompt: tasks/one/prompt.md, workspace: workspace}]\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(quickstart, "checked_docker", lambda args: image)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-openai-key")
    assert main(["check", str(config), "--json"]) == 1
    issues = json.loads(capsys.readouterr().out)["issues"]
    assert any(issue["field"] == field and detail in issue["message"] for issue in issues)


def test_subscription_reuses_login_in_ephemeral_home(tmp_path, monkeypatch):
    config = sample(tmp_path)
    with config.open("a", encoding="utf-8") as stream:
        stream.write("harness: codex\nbaseline: true\nusage: {billing: subscription}\n")
    auth = tmp_path / "auth.json"
    auth.write_text('{"tokens":{"access_token":"synthetic-credential"}}', encoding="utf-8")
    monkeypatch.setenv("CAP_EVAL_CODEX_AUTH_FILE", str(auth))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    cli = tmp_path / "client.py"
    cli.write_text(
        "import os\nfrom pathlib import Path\n"
        "assert 'synthetic-credential' in Path(os.environ['CODEX_HOME'], 'auth.json').read_text()\n"
        "assert 'OPENAI_API_KEY' not in os.environ\n"
        "Path('answer').write_text('make answer')\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        (tmp_path / "codex.cmd").write_text(f'@"{sys.executable}" "{cli}" %*\n', encoding="utf-8")
    else:
        shim = tmp_path / "codex"
        shim.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(cli))} \"$@\"\n", encoding="utf-8")
        shim.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    out = tmp_path / "run"
    assert main(["run", str(config), "--only", "raw-codex", "-o", str(out)]) == 1
    assert not out.exists()
    with config.open("a", encoding="utf-8") as stream:
        stream.write("trusted_local_subscription: true\n")
    assert main(["run", str(config), "--only", "raw-codex", "-o", str(out)]) == 0
    record, = out.glob("trials/*/*/*/*/record.json")
    assert read_json(record)["verdict"] == "pass"
    assert not list(out.rglob("auth.json"))
    assert "synthetic-credential" not in record.read_text()


def test_unavailable_remote_does_not_probe_local_harness(tmp_path, monkeypatch):
    path = sample(tmp_path)
    config = quickstart.load_mapping(path)
    config.update(machines=["ssh://worker"], image="eval:dev", baseline=True, harness="codex")
    monkeypatch.setattr(quickstart.shutil, "which", lambda *_: pytest.fail("unexpected local CLI probe"))
    result = quickstart.preflight(config, tmp_path, connections={"ssh://worker": OSError("offline")})
    assert any(issue["field"] == "machines" and issue["severity"] == "error" for issue in result.issues)


def test_linux_local_preflight_accepts_single_file_mount(tmp_path, monkeypatch):
    path = sample(tmp_path)
    config = quickstart.load_mapping(path)
    asset = tmp_path / "runtime.txt"
    asset.write_text("runtime settings", encoding="utf-8")
    # The configuration uses POSIX Docker paths. Only the existence check needs a Windows mapping.
    source = "/assets/runtime.txt"
    from pathlib import Path
    monkeypatch.setattr(quickstart, "Path", lambda value: asset if value == source else Path(value))
    monkeypatch.setattr(quickstart.sys, "platform", "linux")
    monkeypatch.setattr(quickstart, "checked_docker", lambda argv: "sha256:" + "a" * 64)
    config.update(image="test", mounts=[{"source": source, "target": "/runtime.txt"}])
    check = quickstart.preflight(config, tmp_path, credentials=False)
    assert check.require_plan().manifest["tasks"][0]["sandbox"]["mounts"][0]["source"] == source


@pytest.mark.parametrize("path_kind", ["absolute-file", "relative-directory", "relative-file", "home-file"])
def test_external_skill_references_snapshot_entire_skill(tmp_path, monkeypatch, path_kind):
    import yaml
    project = tmp_path / "project"
    config_path = sample(project)
    skill = tmp_path / "existing-repo" / "a-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: external-skill\n---\nUse this.\n", encoding="utf-8")
    (skill / "scripts").mkdir()
    (skill / "scripts" / "helper.py").write_text("print('helper')", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    references = {"absolute-file": str(skill / "SKILL.md"), "relative-directory": "../existing-repo/a-skill", "relative-file": "../existing-repo/a-skill/SKILL.md", "home-file": "~/existing-repo/a-skill/SKILL.md"}
    config = quickstart.load_mapping(config_path)
    config.pop("workflows")
    config.update(skills=[references[path_kind]], harness="codex", baseline=True)
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    monkeypatch.setattr(quickstart, "harness_executable", lambda *args: True)
    out = tmp_path / "output"
    assert main(["run", str(config_path), "--prepare-only", "-o", str(out)]) == 0
    manifest = read_json(out / "manifest.json")
    candidate = manifest["candidates"][0]
    assert candidate["id"] == "external-skill"
    archived = out / "inputs" / candidate["artifact"]["path"]
    assert (archived / "SKILL.md").is_file()
    assert (archived / "scripts" / "helper.py").is_file()
    assert not (project / "skills").exists()


def test_external_workflow_file_runs_without_copy(tmp_path):
    import yaml
    project = tmp_path / "project"
    config_path = sample(project)
    external = tmp_path / "existing-repo"
    external.mkdir()
    script = external / "workflow.py"
    script.write_bytes((project / "workflow.py").read_bytes())
    config = quickstart.load_mapping(config_path)
    config["workflows"] = [{"name": "external", "path": str(script)}]
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    out = tmp_path / "output"
    assert main(["run", str(config_path), "-o", str(out)]) == 0
    manifest = read_json(out / "manifest.json")
    assert manifest["candidates"][0]["entry"][1] == str(script)
    record, = out.glob("trials/*/*/*/*/record.json")
    assert read_json(record)["verdict"] == "pass"


@pytest.mark.parametrize("mode", ["argv", "argv-text", "stdin", "file", "env"])
def test_blackbox_workflow_preserves_original_input_contract(tmp_path, mode):
    import yaml
    project = tmp_path / "evaluation"
    config_path = sample(project)
    external = tmp_path / "existing-repo"
    external.mkdir()
    script = external / "run.py"
    scripts = {
        "argv": "import sys\nfrom pathlib import Path\nPath(sys.argv[2]).write_text(Path(sys.argv[1]).read_text())\n",
        "argv-text": "import sys\nfrom pathlib import Path\nPath('answer').write_text(sys.argv[1])\n",
        "stdin": "import sys\nfrom pathlib import Path\nPath('answer').write_text(sys.stdin.read())\n",
        "file": "from pathlib import Path\nPath('answer').write_text(Path('inputs/task.md').read_text())\n",
        "env": "import os\nfrom pathlib import Path\nPath(os.environ['RESULT_FILE']).write_text(Path(os.environ['TASK_FILE']).read_text())\n",
    }
    script.write_text(scripts[mode], encoding="utf-8")
    original = script.read_bytes()
    workflow = {"name": "original", "command": ["python", "../existing-repo/run.py"]}
    if mode == "argv":
        workflow["command"] += ["{prompt}", "{workspace}/answer"]
    if mode == "argv-text":
        workflow["command"] += ["{prompt_text}"]
    if mode == "stdin":
        workflow["stdin"] = "prompt"
    if mode == "file":
        workflow["prompt_file"] = "inputs/task.md"
    if mode == "env":
        workflow["env"] = {"TASK_FILE": "{prompt}", "RESULT_FILE": "{workspace}/answer"}
    config = quickstart.load_mapping(config_path)
    config["workflows"] = [workflow]
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    run = tmp_path / "run"
    assert main(["check", str(config_path)]) == 0
    assert main(["run", str(config_path), "-o", str(run)]) == 0
    record, = run.glob("trials/*/*/*/*/record.json")
    assert read_json(record)["verdict"] == "pass"
    assert script.read_bytes() == original
    manifest = read_json(run / "manifest.json")
    assert manifest["candidates"][0]["entry_files"]
    assert "workflow_input" in manifest["candidates"][0]


@pytest.mark.parametrize("workflow,match", [
    ({"command": "python run.py"}, "list"),
    ({"command": ["python"], "path": "workflow.py"}, "exactly one"),
    ({"command": ["python"], "stdin": "other"}, "stdin"),
    ({"command": ["python"], "prompt_file": "../outside.md"}, "workspace-relative"),
    ({"command": ["python"], "prompt_file": "C:/outside.md"}, "workspace-relative"),
    ({"command": ["python"], "env": {"CAP_EVAL_MODEL": "override"}}, "non-credential"),
    ({"command": ["no-such-capeval-executable"]}, "Executable not found"),
    ({"command": ["python", "./missing.py"]}, "entry file does not exist"),
])
def test_invalid_workflow_input_has_preflight_error(tmp_path, workflow, match):
    config_path = sample(tmp_path)
    config = quickstart.load_mapping(config_path)
    config["workflows"] = [{"name": "bad", **workflow}]
    check = quickstart.preflight(config, tmp_path, credentials=False)
    assert check.plan is None
    assert any(match in issue["message"] for issue in check.issues)


def test_workflow_prompt_file_never_overwrites_fixture(tmp_path):
    config_path = sample(tmp_path)
    workspace = tmp_path / "tasks/one/workspace"
    workspace.mkdir()
    (workspace / "task.md").write_text("original", encoding="utf-8")
    config = quickstart.load_mapping(config_path)
    config["workflows"][0]["prompt_file"] = "task.md"
    check = quickstart.preflight(config, tmp_path, credentials=False)
    assert check.plan is None
    assert any("overwrite" in issue["message"] for issue in check.issues)
    assert (workspace / "task.md").read_text() == "original"
