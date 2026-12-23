from contextlib import ExitStack, contextmanager
import csv
import hashlib
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from cap_eval.sandbox import command_sandbox as sandbox
from cap_eval.cli import main
from cap_eval.storage import EvalError, file_digest, path_digest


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
    assert [command[command.index("--network") + 1] for command in creates] == ["bridge", "none"]
    assert candidate["isolation"]["internet"] == "docker-bridge"
    assert all(command[command.index("--entrypoint") + 1] == "python3" for command in creates)


@pytest.mark.parametrize("leased", [False, True])
def test_reviewer_has_readonly_submission_private_skill_and_separate_relay(context, monkeypatch, tmp_path, leased):
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: separate-review\n---\nReview.\n", encoding="utf-8")
    profile = {"kind": "skill", "harness": "codex", "artifact": {"sha256": path_digest(skill)}}
    context.candidate = {"harness": "codex", "prompt_stdin": True}
    creates = []
    routes = []
    spec = {
        "image": IMAGE, "network": "relay", "devices": ["/dev/davinci0"], "device_groups": "auto",
        "env": {"ASCEND_RT_VISIBLE_DEVICES": "0", "NVIDIA_VISIBLE_DEVICES": "all",
                "CUDA_VISIBLE_DEVICES": "0", "TRAINING_ENV": "/opt/toolchain"},
    }
    lease = object()
    if leased:
        spec.update(_lease=lease, _lease_token="a" * 32, _card_keys=["nvidia:card-0"], _gpus=["card-0"])

    def network(mode, args, stack, context, meter, capture, inherited, **kwargs):
        routes.append((mode, meter))
        return [], args

    def execute(create, name, image, env, timeout, stdin, stdout, stderr, outcome, clocks, **kwargs):
        creates.append(create)
        assert stdin.read() == b"public"
        assert kwargs.get("lease") is (lease if leased else None)
        outcome["returncode"] = 0

    monkeypatch.setattr(sandbox, "network_args", network)
    monkeypatch.setattr(sandbox, "execute_container", execute)
    monkeypatch.setattr(sandbox, "docker_host", lambda remote: None)
    outcome = sandbox.run_docker_phase(["codex", "exec", "-"], [], context, "reviewer", 2,
                                       sandbox=spec,
                                       meter={"metering": "openai-relay"}, review_skills=[(skill, profile)])
    assert outcome["returncode"] == 0
    create, = creates
    assert mounts(create)["/workspace"] == (context.workspace, True)
    assert mounts(create)[sandbox.HOME + "/.agents/skills/separate-review"] == (skill, True)
    assert create[create.index("--workdir") + 1] == "/tmp"
    assert routes == [("relay", {"metering": "openai-relay"})]
    assert "CAP_EVAL_CODEX_HTTP_RELAY=1" in create
    assert not {"--device", "--gpus", "--group-add"}.intersection(create)
    assert all(not arg.startswith("capeval.cards=") for arg in create)
    assert ("capeval.lease=" + "a" * 32 in create) is leased
    assert {"NVIDIA_VISIBLE_DEVICES=void", "ASCEND_RT_VISIBLE_DEVICES=", "CUDA_VISIBLE_DEVICES=",
            "TRAINING_ENV=/opt/toolchain"}.issubset(create)
    assert "devices" not in outcome["isolation"] and spec["devices"] == ["/dev/davinci0"]


def test_review_docker_create_and_attach_share_the_deadline(monkeypatch):
    clock = 10.0
    calls = []

    def docker(args, **options):
        nonlocal clock
        calls.append((args[0], options["timeout"]))
        if args[0] == "create":
            clock += 0.7
        return "exited 0"

    def attach(args, **options):
        calls.append(("attach", options["timeout"]))
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(sandbox, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(sandbox, "checked_docker", docker)
    monkeypatch.setattr(sandbox.subprocess, "run", attach)
    outcome = {}
    sandbox.execute_container(["create"], "trial", IMAGE, {}, 1, subprocess.DEVNULL, None, None,
                              outcome, {}, deadline=11.0)
    assert [item[0] for item in calls] == ["create", "attach", "inspect", "rm"]
    assert [item[1] for item in calls] == pytest.approx([1, 0.3, 0.3, 5])
    assert outcome["returncode"] == 0


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_timeout_keeps_execution_status_when_container_cleanup_fails(context, monkeypatch, cleanup_fails):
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
    assert calls == ["create", "rm", "info"]
    assert outcome["status"] == "timeout"
    assert outcome.get("cleanup_error") == ("cannot remove stopped container" if cleanup_fails else None)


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
def test_controlled_reviewer_rejects_conflicting_codex_options_before_docker(context, overrides):
    result = sandbox.run_docker_phase(["codex", "exec", *overrides, "-"], [], context, "reviewer", 2,
                                      sandbox={"image": IMAGE})
    assert result["status"] == "start_error" and "web_search" in result["reason"]
    assert not (context.attempt_dir / "reviewer.stdout.log").exists()


def test_claude_candidate_preserves_configured_cli_options(context, monkeypatch):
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
    assert result["isolation"]["web_search"] == "allowed"
    assert "--disallowed-tools=Bash" in commands[0]
    assert commands[0][-2:] == ["--disallowedTools", "Write"]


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
    assert record["usage"]["coverage"] == "complete"
    assert record["usage"]["provenance"] == "native_cli"
    assert record["usage"]["by_model"]["m"]["input_tokens"] == 123
    assert record["isolation"]["web_search"] == "allowed"
    assert record["isolation"]["image"] == IMAGE and record["isolation"]["verifier"] == "separate-container"
    assert main(["report", str(run_dir)]) == 0 and len(created) == 2


def test_relay_sandbox_allows_workflow_internet_and_web_search(context, monkeypatch):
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
    assert result["isolation"]["web_search"] == "allowed"
    assert result["isolation"]["internet"] == "docker-bridge"
    assert seen == {"mode": "relay", "kwargs": {"cache_key": "capeval-abc", "block_web_search": False}}


def test_sandbox_config_validates_devices_mounts_env_init_shell_and_ssh_host(tmp_path):
    from cap_eval.planning.config import load_plan

    (tmp_path / "seed").mkdir()
    (tmp_path / "prompt.md").write_text("task", encoding="utf-8")
    (tmp_path / "verify.py").write_text("pass\n", encoding="utf-8")

    def plan_with(sandbox_cfg):
        cfg = tmp_path / "eval.yaml"
        cfg.write_text(json.dumps({
            "schema_version": 1, "model": "m", "timeout_seconds": 30,
            "sandbox": sandbox_cfg,
            "candidates": [{"id": "c", "artifact_ref": "v1", "entry": ["echo", "ok"]}],
            "tasks": [{"id": "t", "prompt": "prompt.md", "workspace": "seed",
                       "verifier": ["{python}", "{root}/verify.py"]}],
        }), encoding="utf-8")
        return load_plan(cfg)

    rich = {
        "image": IMAGE, "network": "relay", "host": "ssh://alice@gpu-node-01:2222",
        "remote_root": "/var/tmp/cap-eval", "relay_port": 18080,
        "devices": ["/dev/davinci0", "/dev/davinci_manager"], "device_groups": "auto",
        "mounts": [{"source": "/usr/local/Ascend", "target": "/usr/local/Ascend", "readonly": True}],
        "env": {"ASCEND_RT_VISIBLE_DEVICES": "0", "OMP_NUM_THREADS": "4"},
        "init_shell": ". /usr/local/Ascend/ascend-toolkit/set_env.sh",
        "shm_size": "8g", "pids_limit": 4096, "tmpfs_exec": True,
    }
    loaded = plan_with(rich).manifest["tasks"][0]["sandbox"]
    assert loaded == rich

    # Minimal local sandbox stays bit-for-bit compact.
    minimal = plan_with({"image": IMAGE}).manifest["tasks"][0]["sandbox"]
    assert minimal == {"image": IMAGE, "network": "none"}

    bad_cases = [
        {"image": IMAGE, "host": "http://bad-host"},
        {"image": IMAGE, "host": "ssh://-badhost"},
        {"image": IMAGE, "host": "ssh://alice:secret@host"},
        {"image": IMAGE, "remote_root": "/tmp/x"},
        {"image": IMAGE, "relay_port": 18080},
        {"image": IMAGE, "devices": ["/etc/passwd"]},
        {"image": IMAGE, "devices": ["/dev/nvidia0", "/dev/nvidia0"]},
        {"image": IMAGE, "device_groups": "invalid"},
        {"image": IMAGE, "mounts": [{"source": "/opt/data", "target": "/opt/data", "readonly": False}]},
        {"image": IMAGE, "mounts": [{"source": "/opt/data", "target": "/workspace/data"}]},
        {"image": IMAGE, "env": {"CAP_EVAL_MODEL": "spoof"}},
        {"image": IMAGE, "env": {"ANTHROPIC_API_KEY": "spoof"}},
        {"image": IMAGE, "shm_size": "bad-size"},
        {"image": IMAGE, "pids_limit": 8},
    ]
    for bad in bad_cases:
        with pytest.raises(EvalError):
            plan_with(bad)


def test_local_sandbox_passes_devices_groups_mounts_env_shm_and_init_shell(context, monkeypatch):
    creates = []

    def docker(args, **options):
        if args[0] == "create":
            creates.append(args)
        if args[0] == "inspect":
            return "exited 0"
        return ""

    monkeypatch.setattr(sandbox, "checked_docker", docker)
    monkeypatch.setattr(sandbox.subprocess, "run", lambda args, **opts: subprocess.CompletedProcess(args, 0))
    monkeypatch.setattr(sandbox, "resolve_device_gids", lambda devs, mode, remote: [2000, 2001])
    spec = {
        "image": IMAGE, "network": "none",
        "devices": ["/dev/nvidia0", "/dev/nvidiactl"], "device_groups": "auto",
        "mounts": [{"source": "/opt/runtime", "target": "/opt/runtime", "readonly": True}],
        "env": {"CUDA_VISIBLE_DEVICES": "0"},
        "init_shell": "export READY=1", "shm_size": "4g", "pids_limit": 2048, "tmpfs_exec": True,
    }
    result = sandbox.run_docker_phase(
        ["{python}", "{root}/candidate.py"],
        [{"path": "candidate.py", "sha256": file_digest(context.config_dir / "candidate.py")}],
        context, "candidate", 5, sandbox=spec,
    )
    assert result["status"] == "exited" and result["returncode"] == 0
    cmd = creates[0]
    assert "--shm-size" in cmd and cmd[cmd.index("--shm-size") + 1] == "4g"
    assert "--pids-limit=2048" in cmd
    tmp = next(item for item in cmd if item.startswith("/tmp:"))
    assert {"rw", "exec", "nosuid", "nodev", "mode=1777"} <= set(tmp.split(":")[1].split(","))
    assert "size=" in tmp
    assert [cmd[i + 1] for i, v in enumerate(cmd) if v == "--device"] == ["/dev/nvidia0", "/dev/nvidiactl"]
    assert [cmd[i + 1] for i, v in enumerate(cmd) if v == "--group-add"] == ["2000", "2001"]
    assert mounts(cmd)["/opt/runtime"] == (Path("/opt/runtime"), True)
    assert "CUDA_VISIBLE_DEVICES=0" in cmd
    ep = cmd.index("--entrypoint")
    assert cmd[ep + 1:ep + 6] == ["/bin/bash", IMAGE, "-c", 'export READY=1 && exec "$@"', "capeval-init"]
    assert result["isolation"]["devices"] == ["/dev/nvidia0", "/dev/nvidiactl"]
    assert result["isolation"]["mounts"] == ["/opt/runtime"]
    assert len(result["isolation"]["init_shell"]) == 64


@pytest.mark.parametrize("bad_usage", [False, True])
def test_remote_ssh_sandbox_uploads_runs_with_reverse_relay_and_downloads_outputs(context, monkeypatch, bad_usage):
    from cap_eval.sandbox import remote_docker

    creates = []
    env_files = {}
    uploads = []
    sockets = []

    class FakeRemote(remote_docker.RemoteHost):
        def run(self, remote_argv, *, timeout=30, input_bytes=None, check=True):
            return subprocess.CompletedProcess(remote_argv, 0, b"", b"")

        def docker(self, args, *, timeout=30):
            if args[0] == "create":
                creates.append(args)
            elif args[0] == "inspect":
                return "exited 0"
            elif args[0] == "info":
                return json.dumps({
                    "id": "remote-daemon-1", "architecture": "aarch64", "cpus": 64,
                    "memory_bytes": 1024**3, "kernel": "5.10.0", "os_type": "linux", "server_version": "24.0",
                })
            return ""

        def remote_ids(self):
            return 1001, 1001

        def device_gids(self, devices):
            return [1001, 1002]

        def upload_path(self, local_path, remote_dir, *, arcname=None):
            uploads.append((Path(local_path).name, remote_dir, arcname))

        def write_text(self, remote_path, content, *, mode="600"):
            env_files[remote_path] = (content, mode)

        def download_dir(self, remote_dir, local_dir):
            (local_dir / "result.txt").write_text("from-remote", encoding="utf-8")

        def download_file(self, remote_path, local_path, *, max_bytes):
            if remote_path.endswith("/output/diagnostics.json"):
                local_path.write_text("[invalid" if bad_usage else '{"review_rejections":2}', encoding="utf-8")
                return True
            if bad_usage and len(creates) == 1 and remote_path.endswith("/output/usage.json"):
                assert (context.workspace / "result.txt").is_file()
                raise sandbox.EvalError("Receipt exceeds size limit")
            if remote_path.endswith("verdict.json"):
                local_path.write_text('{"verdict":"pass","reason":"remote ok"}', encoding="utf-8")
                return True
            return False

        @contextmanager
        def remote_socket(self, remote_script, remote_socket, *, local_relay_port):
            sockets.append((remote_script, remote_socket, local_relay_port))
            yield remote_socket

    @contextmanager
    def fake_metering(env, directory, destination, **opts):
        assert opts["protocol"] == "anthropic-relay" and opts["block_web_search"] is False
        yield {"ANTHROPIC_BASE_URL": "http://127.0.0.1:43210", "ANTHROPIC_AUTH_TOKEN": "ephemeral-secret"}

    monkeypatch.setattr(sandbox, "parse_remote_host", lambda spec, **kw: FakeRemote("alice@gpu-01", 2222, "/tmp/cap", 18080))
    monkeypatch.setattr(sandbox, "local_metering", fake_metering)
    monkeypatch.setattr(sandbox.subprocess, "run", lambda args, **opts: subprocess.CompletedProcess(args, 0))
    spec = {
        "image": IMAGE, "network": "relay", "host": "ssh://alice@gpu-01:2222",
        "devices": ["/dev/davinci0"], "device_groups": "auto", "shm_size": "2g",
        "init_shell": ". /usr/local/Ascend/set_env.sh",
    }
    cand = sandbox.run_docker_phase(
        ["{python}", "{root}/candidate.py"],
        [{"path": "candidate.py", "sha256": file_digest(context.config_dir / "candidate.py")}],
        context, "candidate", 10, sandbox=spec, meter={"metering": "anthropic-relay"},
    )
    assert cand["status"] == "exited" and cand["returncode"] == 0
    if bad_usage:
        assert cand["self_report_error"] == "Receipt exceeds size limit"
        assert "diagnostics_warning" in cand
    else:
        receipt = context.attempt_dir / "candidate-diagnostics.json"
        assert json.loads(receipt.read_text(encoding="utf-8")) == {"review_rejections": 2}
    assert (context.workspace / "result.txt").read_text(encoding="utf-8") == "from-remote"
    assert len(sockets) == 1 and sockets[0][2] == 43210
    assert "ephemeral-secret" not in " ".join(creates[0])
    assert any("ANTHROPIC_AUTH_TOKEN=ephemeral-secret" in text and mode == "600" for text, mode in env_files.values())
    assert "--env-file" in creates[0]
    assert [creates[0][i + 1] for i, v in enumerate(creates[0]) if v == "--group-add"] == ["1002"]
    assert cand["isolation"]["host_mode"] == "ssh"
    assert "gpu-01" not in json.dumps(cand["isolation"]) and "alice" not in json.dumps(cand["isolation"])
    assert cand["isolation"]["docker_host"]["architecture"] == "aarch64"
    assert cand["isolation"]["web_search"] == "allowed"

    ver = sandbox.run_docker_phase(
        ["{python}", "{root}/grade.py"],
        [{"path": "grade.py", "sha256": file_digest(context.config_dir / "grade.py")}],
        context, "verifier", 10, sandbox=spec,
    )
    assert ver["status"] == "exited" and ver["returncode"] == 0
    assert json.loads((context.attempt_dir / "verdict.json").read_text(encoding="utf-8"))["verdict"] == "pass"


def test_remote_download_dir_rejects_tar_path_traversal(tmp_path):
    import io as _io
    import tarfile
    from cap_eval.sandbox.remote_docker import RemoteHost

    buf = _io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        info = tarfile.TarInfo("../escape.txt")
        data = b"malicious"
        info.size = len(data)
        archive.addfile(info, _io.BytesIO(data))

    class MaliciousRemote(RemoteHost):
        def run(self, remote_argv, *, timeout=30, input_bytes=None, check=True):
            return subprocess.CompletedProcess(remote_argv, 0, buf.getvalue(), b"")

    dest = tmp_path / "workspace"
    dest.mkdir()
    with pytest.raises(EvalError, match="Unsafe path"):
        MaliciousRemote("host").download_dir("/tmp/remote", dest)
    assert not (tmp_path / "escape.txt").exists()


def test_remote_download_keeps_previous_workspace_if_publication_fails(tmp_path, monkeypatch):
    import io
    import tarfile
    from cap_eval.sandbox.remote_docker import RemoteHost

    content = io.BytesIO()
    with tarfile.open(fileobj=content, mode="w") as archive:
        info = tarfile.TarInfo("new.txt")
        info.size = 3
        archive.addfile(info, io.BytesIO(b"new"))
    monkeypatch.setattr(RemoteHost, "run", lambda *_a, **_kw: subprocess.CompletedProcess([], 0, content.getvalue()))
    destination = tmp_path / "workspace"
    destination.mkdir()
    (destination / "original.txt").write_bytes(b"original")
    replace = Path.replace

    def fail_publication(path, target):
        if path.name == "download":
            raise PermissionError("test publication failure")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_publication)
    with pytest.raises(PermissionError, match="publication failure"):
        RemoteHost("host").download_dir("/tmp/remote", destination)
    assert (destination / "original.txt").read_bytes() == b"original"
    assert not (destination / "new.txt").exists()


@pytest.mark.parametrize(("engine_state", "started"), [
    ("created 128 fixture runtime could not start", False),
    ("created 0", None),
    ("exited 128 fixture engine error", True),
])
def test_docker_keeps_launch_errors_distinct_from_candidate_exits(context, monkeypatch, engine_state, started):
    def docker(args, **options):
        return engine_state if args[0] == "inspect" else ""

    monkeypatch.setattr(sandbox, "checked_docker", docker)
    monkeypatch.setattr(sandbox.subprocess, "run", lambda args, **options: subprocess.CompletedProcess(args, 128))
    outcome = sandbox.run_docker_phase(["claude", "-p"], [], context, "candidate", 3, sandbox={"image": IMAGE})
    assert outcome["status"] == "start_error"
    assert outcome["candidate_started"] is started


def test_custom_workflow_docker_receives_prompt_on_stdin_and_mapped_env(context, monkeypatch):
    context.candidate = {"kind": "workflow", "workflow_input": {"stdin": "prompt", "env": {"TASK_FILE": "{prompt}", "RESULT_DIR": "{workspace}"}}}
    calls = []
    def execute(create, name, image, env, timeout, stdin, stdout, stderr, outcome, clocks, **kwargs):
        calls.append(create)
        assert stdin.read() == b"public"
        assert "--interactive" in create
        assert "TASK_FILE=/prompt/task.md" in create
        assert "RESULT_DIR=/workspace" in create
        assert create[-3:] == ["node", "public", "/workspace/answer"] or create[-4:] == ["node", image, "public", "/workspace/answer"]
        outcome.update(status="exited", returncode=0, candidate_started=True)
    monkeypatch.setattr(sandbox, "execute_container", execute)
    monkeypatch.setattr(sandbox, "docker_host", lambda remote: None)
    result = sandbox.run_docker_phase(["node", "{prompt_text}", "{workspace}/answer"], [], context, "candidate", 2, sandbox={"image": IMAGE})
    assert result["status"] == "exited" and calls
