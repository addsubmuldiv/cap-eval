from contextlib import ExitStack, contextmanager
import csv
import hashlib
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from cap_eval import command_sandbox as sandbox
from cap_eval.cli import main
from cap_eval.storage import EvalError, file_digest


IMAGE = "sha256:" + "b" * 64


def mounts(argv):
    result = {}
    for i, value in enumerate(argv):
        if value == "--mount":
            parts = next(csv.reader([argv[i + 1]]))
            fields = dict(part.split("=", 1) for part in parts if "=" in part)
            result[fields["dst"]] = (Path(fields["src"]), "readonly" in parts)
    return result


@pytest.fixture
def context(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    attempt = tmp_path / "trials/task/candidate/1/attempt-0001"
    attempt.mkdir(parents=True)
    work = attempt / "workspace"
    work.mkdir()
    prompt = attempt / "task.md"
    prompt.write_text("public")
    for name in ("candidate.py", "grade.py", "private.txt"):
        (config / name).write_text(name)
    return SimpleNamespace(config_dir=config, attempt_dir=attempt, workspace=work, prompt=prompt, model="fixture",
                           slot=SimpleNamespace(task_id="task", candidate_id="candidate", repeat=1))


def run(context, phase, **kwargs):
    name = "candidate.py" if phase == "candidate" else "grade.py"
    return sandbox.run_docker_phase(["{python}", "{root}/" + name],
                                    [{"path": name, "sha256": file_digest(context.config_dir / name)}],
                                    context, phase, 2, sandbox={"image": IMAGE, "network": "none"}, **kwargs)


def test_phase_mounts_and_host_owned_metering(context, monkeypatch, tmp_path):
    creates = []
    artifact = tmp_path / "candidate-artifact"
    artifact.mkdir()
    official = context.attempt_dir / "usage.json"
    official.write_text('{"source":"trusted host"}')
    monkeypatch.setenv("ONLY_FOR_CANDIDATE", "private value")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "upstream-secret")

    def docker(args, **options):
        if args[0] == "create":
            creates.append(args)
            assert "upstream-secret" not in str(args)
            assert "private value" not in str(args)
        if args[0] == "inspect":
            return "exited 0"
        return ""

    def attach(args, **options):
        assert args[:3] == ["docker", "start", "--attach"]
        staging = mounts(creates[-1])["/output"][0]
        (staging / "verdict.json").write_text('{"verdict":"pass"}')
        (staging / "model-requests.jsonl").write_text("forged ledger")
        (staging / "candidate.stdout.log").write_text("forged log")
        (staging / "usage.json").write_text('{"coverage":"complete","source":"provider","by_model":{}}')
        options["stdout"].write(b"captured stdout")
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(sandbox, "checked_docker", docker)
    monkeypatch.setattr(sandbox.subprocess, "run", attach)
    options = {"artifact": artifact, "pass_env": ("ONLY_FOR_CANDIDATE", "ANTHROPIC_API_KEY")}
    candidate = run(context, "candidate", **options)
    assert candidate["status"] == "exited" and candidate["returncode"] == 0
    assert all(candidate[key] >= 0 for key in ("setup_seconds", "agent_wall_seconds", "teardown_seconds"))
    assert "ONLY_FOR_CANDIDATE" in creates[0] and "ANTHROPIC_API_KEY" not in creates[0]
    assert candidate["isolation"]["forwarded_env"] == ["ONLY_FOR_CANDIDATE"]
    assert "docker_host" not in candidate["isolation"]
    assert not (context.attempt_dir / "model-requests.jsonl").exists()
    assert not (context.attempt_dir / "verdict.json").exists()
    assert json.loads(official.read_text()) == {"source": "trusted host"}
    assert json.loads((context.attempt_dir / "candidate-reported-usage.json").read_text())["source"] == "self_reported"
    assert (context.attempt_dir / "candidate.stdout.log").read_bytes() == b"captured stdout"

    verifier = run(context, "verifier", **options)
    assert verifier["isolation"]["image"] == candidate["isolation"]["image"] == IMAGE
    assert "forwarded_env" not in verifier["isolation"]
    assert "ONLY_FOR_CANDIDATE" not in creates[1]
    assert "ANTHROPIC_API_KEY" not in creates[1]
    assert "agent_wall_seconds" not in verifier
    assert json.loads((context.attempt_dir / "verdict.json").read_text()) == {"verdict": "pass"}
    roles = [mounts(command) for command in creates]
    assert set(roles[0]) == {"/workspace", "/output", "/prompt/task.md", "/artifact", sandbox.ROOT + "/candidate.py"}
    assert set(roles[1]) == {"/workspace", "/output", sandbox.ROOT + "/grade.py"}
    assert roles[0]["/workspace"] == (context.workspace, False)
    assert roles[1]["/workspace"] == (context.workspace, True)
    assert roles[0]["/artifact"] == (artifact, True)
    assert all(src != context.config_dir and src not in context.attempt_dir.parents and src != context.attempt_dir
               for phase in roles for src, _ in phase.values())
    assert all(phase["/output"][0].exists() is False for phase in roles)
    assert all("--init" not in command for command in creates)
    assert all(command[command.index("--network") + 1] == "none" for command in creates)
    assert all(command[command.index("--entrypoint") + 1] == "python3" for command in creates)


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_timeout_removes_container_and_cleanup_failure_is_infra(context, monkeypatch, cleanup_fails):
    calls = []

    def docker(args, **kwargs):
        calls.append(args[0])
        if args[0] == "rm" and cleanup_fails:
            raise EvalError("cannot remove stopped container")
        return ""

    def timeout(args, **options):
        raise subprocess.TimeoutExpired(args, options["timeout"])

    monkeypatch.setattr(sandbox, "checked_docker", docker)
    monkeypatch.setattr(sandbox.subprocess, "run", timeout)
    outcome = run(context, "candidate")
    assert calls == (["create", "rm"] if cleanup_fails else ["create", "rm", "info"])
    assert outcome["status"] == ("start_error" if cleanup_fails else "timeout")
    assert ("isolation" in outcome) == (not cleanup_fails)


def test_container_start_failure_preserves_daemon_error_and_removes_container(context, monkeypatch):
    calls = []
    detail = 'exec: "docker-init": executable file not found in $PATH'

    def docker(args, **options):
        calls.append(args[0])
        if args[0] == "inspect":
            assert "{{.State.Error}}" in args[2]
            return "created 128 " + detail
        return ""

    monkeypatch.setattr(sandbox, "checked_docker", docker)
    monkeypatch.setattr(sandbox.subprocess, "run", lambda args, **opts: subprocess.CompletedProcess(args, 128))
    outcome = run(context, "candidate")
    assert calls == ["create", "inspect", "rm"]
    assert outcome["status"] == "start_error" and detail in outcome["reason"]


@pytest.mark.parametrize("protocol,url_key,token_key", [
    ("anthropic-relay", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"),
    ("openai-relay", "OPENAI_BASE_URL", "OPENAI_API_KEY"),
    ("gemini-relay", "GOOGLE_GEMINI_BASE_URL", "GEMINI_API_KEY"),
])
def test_only_one_provider_credential_and_fixed_port_reach_container(context, monkeypatch, protocol, url_key, token_key):
    monkeypatch.setattr(sandbox.sys, "platform", "linux")
    for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.setenv(key, "upstream")
    monkeypatch.setenv("UNRELATED_SECRET", "other")
    seen = {}

    @contextmanager
    def local_metering(env, directory, destination, **opts):
        assert set(env) <= set(sandbox.UPSTREAM_ENV[protocol])
        assert opts["protocol"] == protocol
        yield {url_key: "http://127.0.0.1:1234/v1", token_key: "trial-only", "GOOGLE_API_KEY": "trial-only"}

    @contextmanager
    def socket(*, relay_port):
        assert relay_port == 1234
        yield context.attempt_dir / "model.sock"

    monkeypatch.setattr(sandbox, "local_metering", local_metering)
    monkeypatch.setattr(sandbox.sandbox_network, "model_socket", socket)
    with ExitStack() as stack:
        binds, command = sandbox.network_args("relay", ["candidate"], stack, context, {"metering": protocol}, {}, seen)
    assert command[-2:] == [protocol, "candidate"]
    assert seen[token_key] == "trial-only" and "upstream" not in seen.values()
    assert set(mounts(binds)) == {sandbox.sandbox_network.SCRIPT, sandbox.sandbox_network.SOCKET}


def test_mutable_image_rejected_and_changed_entry_detected_before_launch(context):
    argv = ["{python}", "{root}/candidate.py"]
    files = [{"path": "candidate.py", "sha256": "0" * 64}]
    for image, reason in (("demo:latest", "immutable"), (IMAGE, "changed")):
        result = sandbox.run_docker_phase(argv, files, context, "candidate", 1, sandbox={"image": image})
        assert result["status"] == "start_error" and reason in result["reason"]


def test_host_fingerprint_selects_only_stable_fields_and_hashes_daemon_id(monkeypatch):
    data = {"id": "unique-fixture-daemon", "architecture": "aarch64", "cpus": 64,
            "memory_bytes": 1000000, "kernel": "5.10.0", "os_type": "linux", "server_version": "18.09.0",
            "HTTPProxy": "do-not-store", "Name": "private-hostname"}
    def info(args, **options):
        assert args[:2] == ["info", "--format"]
        assert "HTTPProxy" not in args[2] and ".Name" not in args[2] and "{{json .}}" not in args[2]
        return json.dumps(data)

    monkeypatch.setattr(sandbox, "checked_docker", info)
    expected = {"daemon_id_sha256": hashlib.sha256(data["id"].encode()).hexdigest(), "architecture": "aarch64",
                "cpus": 64, "memory_bytes": 1000000, "kernel": "5.10.0", "os_type": "linux", "server_version": "18.09.0"}
    assert sandbox.docker_host() == expected
    data["Name"] = "renamed"
    assert sandbox.docker_host() == expected
    data["id"] = "another-daemon"
    assert sandbox.docker_host()["daemon_id_sha256"] != expected["daemon_id_sha256"]
    data["cpus"] = None
    assert sandbox.docker_host() is None


def test_relay_credentials_are_never_reported_as_forwarded_environment(tmp_path, context, monkeypatch):
    def network(mode, args, stack, ctx, meter, capture, inherited):
        inherited["OPENAI_API_KEY"] = "trial-only"
        return [], args

    def docker(args, **options):
        return "exited 0" if args[0] == "inspect" else ""

    monkeypatch.setattr(sandbox, "network_args", network)
    monkeypatch.setattr(sandbox, "checked_docker", docker)
    monkeypatch.setattr(sandbox.subprocess, "run", lambda *args, **options: None)
    monkeypatch.setenv("EXPERIMENT_SETTING", "custom-value")
    monkeypatch.setenv("OPENAI_API_KEY", "raw-upstream")
    result = run(context, "candidate", pass_env=["EXPERIMENT_SETTING", "OPENAI_API_KEY", "UNSET_FOR_FIXTURE", "HOME"])
    assert result["isolation"]["forwarded_env"] == ["EXPERIMENT_SETTING"]
    assert "raw-upstream" not in str(result) and "trial-only" not in str(result) and "custom-value" not in str(result)


@pytest.mark.parametrize("observed_image", [IMAGE, "sha256:" + "f" * 64])
def test_legacy_docker_checks_the_local_and_created_image_before_start(context, monkeypatch, observed_image):
    events = []
    def docker(args, **options):
        if args[0] == "create":
            events.append("create")
            assert IMAGE in args
            if "--pull=never" in args:
                raise EvalError("Docker create failed: unknown flag: --pull")
        elif args[:2] == ["image", "inspect"]:
            events.append("local image")
            assert args[-1] == IMAGE
            return IMAGE
        elif args[0] == "inspect":
            if args[2] == "{{.Image}}":
                events.append("container image")
                return observed_image
            return "exited 0"
        elif args[0] == "rm":
            events.append("cleanup")
        return ""

    monkeypatch.setattr(sandbox, "checked_docker", docker)
    monkeypatch.setattr(sandbox.subprocess, "run", lambda *args, **options: events.append("start"))
    result = run(context, "candidate")
    assert result["status"] == ("exited" if observed_image == IMAGE else "start_error")
    assert events == ["create", "local image", "create", "container image",
                      *(["start"] if observed_image == IMAGE else []), "cleanup"]


@pytest.mark.parametrize("overrides", [
    ["--search"], ["--config", 'web_search = "live"'], ["-cweb_search=cached"],
    ["--enable", "web_search_request"], ["--config=features.web_search_request=true"],
])
def test_controlled_command_rejects_conflicting_codex_options_before_docker(context, overrides):
    result = sandbox.run_docker_phase(["codex", "exec", *overrides, "-"], [], context, "candidate", 2,
                                      sandbox={"image": IMAGE})
    assert result["status"] == "start_error" and "web_search" in result["reason"]
    assert not (context.attempt_dir / "candidate.stdout.log").exists()


def test_claude_denials_survive_later_cli_options_and_wrappers_are_unverified(context, monkeypatch):
    commands = []

    def record(args, **kwargs):
        if args[0] == "create":
            commands.append(args)
        return "exited 0" if args[0] == "inspect" else ""

    def attach(args, **options):
        assert "--interactive" in args and options["stdin"].read() == b"public"
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(sandbox, "checked_docker", record)
    monkeypatch.setattr(sandbox.subprocess, "run", attach)
    result = sandbox.run_docker_phase(["claude", "-p", "--disallowed-tools=Bash", "--disallowedTools", "Write"],
                                      [], context, "candidate", 2, sandbox={"image": IMAGE})
    assert result["isolation"]["web_search"] == "disabled-by-claude-cli"
    assert "--disallowed-tools=WebSearch,WebFetch,Bash" in commands[0]
    assert commands[0][-3:] == ["--disallowedTools", "WebSearch,WebFetch", "Write"]
    assert sandbox.sandbox_network.fixed_cli_argv(["custom-workflow", "codex", "exec"])[1] == "unverified-custom-command"


def test_cli_uses_separate_phase_files_and_reports_only_the_trusted_verdict(tmp_path, monkeypatch):
    (tmp_path / "seed").mkdir()
    (tmp_path / "prompt.md").write_text("shared request")
    for name in ("entry.py", "verify.py", "hidden.txt"):
        (tmp_path / name).write_text("fixture")
    # JSON is also valid YAML. Pinning a private file never grants candidate visibility.
    config = tmp_path / "eval.yaml"
    config.write_text(json.dumps({"schema_version": 1, "model": "m", "timeout_seconds": 4,
        "sandbox": {"image": IMAGE, "network": "none"}, "pinned_files": ["hidden.txt"],
        "candidates": [{"id": "test", "artifact_ref": "v1", "entry": ["{python}", "{root}/entry.py"],
                        "usage": {"format": "codex"}}],
        "tasks": [{"id": "case", "prompt": "prompt.md", "workspace": "seed",
                   "verifier": ["{python}", "{root}/verify.py"]}]}))
    created = []
    system_run = subprocess.run

    def docker(args, **options):
        if args[0] == "create":
            created.append(mounts(args))
        return "exited 0" if args[0] == "inspect" else ""

    def attach(args, **options):
        if not isinstance(args, list) or args[:2] != ["docker", "start"]:
            return system_run(args, **options)
        phase = created[-1]
        out = phase["/output"][0]
        work, readonly = phase["/workspace"]
        if not readonly:
            assert sandbox.ROOT + "/verify.py" not in phase and sandbox.ROOT + "/hidden.txt" not in phase
            (work / "submission").write_text("candidate result")
            (out / "verdict.json").write_text('{"verdict":"pass"}')
            (out / "usage.json").write_text('{"coverage":"complete","source":"provider","by_model":{}}')
            options["stdout"].write(b'{"type":"turn.completed","usage":{"input_tokens":123,"output_tokens":777}}\n')
        else:
            assert sandbox.ROOT + "/entry.py" not in phase and (work / "submission").is_file()
            (out / "verdict.json").write_text('{"verdict":"fail","reason":"independent score"}')
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(sandbox, "checked_docker", docker)
    monkeypatch.setattr(sandbox.subprocess, "run", attach)
    run_dir = tmp_path / "run"
    assert main(["run", str(config), "-o", str(run_dir)]) == 0
    record = json.loads(next(run_dir.rglob("record.json")).read_text(encoding="utf-8"))
    assert record["verdict"] == "fail" and record["reason"] == "independent score"
    assert record["usage"]["coverage"] == "unknown"
    assert record["isolation"]["web_search"] == "unverified-custom-command"
    assert record["isolation"]["image"] == IMAGE and record["isolation"]["verifier"] == "separate-container"
    assert main(["report", str(run_dir)]) == 0 and len(created) == 2


def test_relay_sandbox_marks_custom_workflow_web_search_disabled_by_host_relay(context, monkeypatch):
    seen = {}

    def fake_network(mode, args, stack, ctx, meter, capture, inherited, **kwargs):
        seen["mode"] = mode
        seen["kwargs"] = kwargs
        return [], args

    monkeypatch.setattr(sandbox, "network_args", fake_network)
    monkeypatch.setattr(sandbox, "checked_docker", lambda args, **opts: "exited 0" if args[0] == "inspect" else "")
    monkeypatch.setattr(sandbox.subprocess, "run", lambda *args, **opts: subprocess.CompletedProcess(args, 0))
    result = sandbox.run_docker_phase(
        ["{python}", "{root}/candidate.py"],
        [{"path": "candidate.py", "sha256": file_digest(context.config_dir / "candidate.py")}],
        context, "candidate", 2, sandbox={"image": IMAGE, "network": "relay"},
        meter={"metering": "anthropic-relay"}, cache_key="capeval-abc",
    )
    assert result["status"] == "exited"
    assert result["isolation"]["web_search"] == "disabled-by-host-relay"
    assert seen == {"mode": "relay", "kwargs": {"cache_key": "capeval-abc"}}
