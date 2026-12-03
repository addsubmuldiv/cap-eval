import json
from copy import deepcopy
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

from scripts import a2_adapter, a2_runtime


class LocalA2:
    root = PurePosixPath("/staged/a2")
    device = "0"

    def __init__(self):
        self.calls = []
        self.transfers = []
        self.identity = {"coverage": "partial", "method": a2_runtime.METHOD, "image": "sha256:" + "a" * 64,
                         "host": {"hostname_sha256": "a" * 64}, "device": {"physical_index": "0", "device_number": "236:0"},
                         "mounts": [{"source": "/runtime/venv", "target": "/runtime/venv", "used_by_verifier": True}],
                         "runtime": {"triton_backend": "ascend", "tensor_check": "pass", "device_name": "Ascend910B3"}}
        self.environments = {phase: {"phase": phase, "status": "matched", "before": deepcopy(self.identity),
                                     "after": deepcopy(self.identity), "before_seconds": 1.25, "after_seconds": 0.75}
                             for phase in ("candidate", "verifier")}
        self.verdict = {"verdict": "pass", "host_dependencies": self.identity}
        self.candidate_exit = 0
        self.timing = {"schema_version": 1, "image": self.identity["image"], "device": self.device,
                       "agent_dispatched": True, "model_channel_exposed": True,
                       "setup_seconds": 2.25, "agent_wall_seconds": 2.5, "teardown_seconds": 1.25}

    def check_payload(self):
        pass

    def host_script(self, action, trial, *args):
        return [action, trial, *args]

    def ssh(self, args, **options):
        self.calls.append((args, options))
        return subprocess.CompletedProcess(args, self.candidate_exit if args[0] == "docker-candidate" else 0)

    def transfer(self, local, remote, *, download=False):
        self.transfers.append((local, remote, download))
        if download and remote.name == "precision.json":
            local.write_text(json.dumps(self.verdict), encoding="utf-8")
        if download and remote.name in ("candidate-runtime.json", "precision.runtime.json"):
            phase = "candidate" if remote.name == "candidate-runtime.json" else "verifier"
            local.write_text(json.dumps(self.environments[phase]), encoding="utf-8")
        if download and remote.name == "candidate-timing.json":
            if self.timing is None:
                raise a2_adapter.A2Error("Timing file was lost")
            local.write_text(json.dumps({"trial": remote.parent.name, **self.timing}), encoding="utf-8")

    @contextmanager
    def reverse_forward(self, port):
        assert port == 1234
        yield 17897


@pytest.fixture
def a2(tmp_path, monkeypatch):
    host = LocalA2()
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Implement the exact task.", encoding="utf-8")
    for key, value in {
        "CAP_EVAL_ATTEMPT_DIR": tmp_path,
        "CAP_EVAL_CANDIDATE_ID": "proposal.v2",
        "CAP_EVAL_PROMPT_FILE": prompt,
        "CAP_EVAL_USAGE_FILE": tmp_path / "usage.json",
        "CAP_EVAL_VERDICT_FILE": tmp_path / "verdict.json",
        "CAP_EVAL_MODEL": "configured-model",
        "CAP_EVAL_TIMEOUT_SECONDS": "300",
        "CAP_EVAL_A2_IMAGE": "sha256:" + "a" * 64,
    }.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.setattr(a2_adapter, "A2Host", lambda: host)
    return host, tmp_path


def run_adapter(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["a2_adapter.py", *args])
    return a2_adapter.main()


@pytest.mark.parametrize("command", [
    ["codex", "exec", "--json", "-m", "{model}", "-"],
    ["claude", "-p", "--output-format", "stream-json", "--verbose", "--model", "{model}"],
])
def test_native_agent_command_for_an_arbitrary_candidate(a2, monkeypatch, command):
    host, attempt = a2

    def unexpected_gateway_call(*args):
        pytest.fail("native authentication must use the staged CLI environment")

    monkeypatch.setattr(a2_adapter, "gateway_credentials", unexpected_gateway_call)
    assert run_adapter(monkeypatch, "candidate", "--sandbox", "host", "--gateway", "native",
                       "--", *command, "literal argument ; $HOME") == 0
    receipt = json.loads((attempt / "a2-trial.json").read_text(encoding="utf-8"))
    trial = receipt["trial"]
    assert trial.startswith("proposal.v2-")
    assert host.transfers == [(attempt / "prompt.md", host.root / "trials" / trial / "prompt.md", False)]
    assert host.calls[1][0] == [
        "agent-cli", trial, "0", "300", command[0],
        *(["-c", 'web_search="disabled"'] if command[0] == "codex" else ["--disallowedTools=WebSearch,WebFetch"]),
        *("configured-model" if arg == "{model}" else arg for arg in command[1:]),
        "literal argument ; $HOME",
    ]
    assert host.calls[1][1]["stdin"] == subprocess.DEVNULL

    assert run_adapter(monkeypatch, "verify") == 0
    assert host.calls[2][0] == ["docker-verify", trial, "sha256:" + "a" * 64, ""]
    assert (attempt / "delivery" / "submission.py", host.root / "trials" / trial / "delivery/submission.py", True) in host.transfers


@pytest.mark.parametrize(("candidate", "options", "action"), [
    ("mindspeed", [], "candidate"),
    ("cannbot.v2", ["--workflow", "cannbot"], "candidate"),
    ("claude.v2", ["--gateway", "anthropic-relay", "--", "claude", "-p"], "agent-cli"),
])
def test_anthropic_relay_supports_existing_workflows_and_direct_cli(a2, monkeypatch, candidate, options, action):
    host, attempt = a2
    monkeypatch.setenv("CAP_EVAL_CANDIDATE_ID", candidate)
    monkeypatch.setattr(a2_adapter, "gateway_credentials", lambda env: ("https://example.test", ("X-Api-Key", "test")))
    server = SimpleNamespace(server_port=1234, shutdown=lambda: None, server_close=lambda: None)
    monkeypatch.setattr(a2_adapter, "start_relay", lambda *_: server)

    assert run_adapter(monkeypatch, "candidate", "--sandbox", "host", *options) == 0
    receipt = json.loads((attempt / "a2-trial.json").read_text(encoding="utf-8"))
    trial = receipt["trial"]
    argv, ssh_options = host.calls[1]
    expected = ["17897", "300", "claude", "--disallowedTools=WebSearch,WebFetch", "-p"] if action == "agent-cli" else [
        candidate.split(".")[0], "configured-model", "17897", "300",
    ]
    assert argv == [action, trial, *expected]
    assert ssh_options["input"].endswith("\n")
    assert (attempt / "usage.json").is_file()
    assert run_adapter(monkeypatch, "verify") == 0
    assert host.calls[2][0] == ["docker-verify", trial, "sha256:" + "a" * 64, receipt["workflow"] or ""]


def test_generic_candidate_rejects_paths_as_candidate_ids(a2, monkeypatch):
    host, _ = a2
    monkeypatch.setenv("CAP_EVAL_CANDIDATE_ID", "../not-a-candidate")
    assert run_adapter(monkeypatch, "candidate", "--", "codex", "exec", "-") == 70
    assert host.calls == []


def test_docker_candidate_and_verifier_use_one_frozen_image(a2, monkeypatch):
    host, attempt = a2
    image = "sha256:" + "a" * 64
    monkeypatch.setenv("CAP_EVAL_A2_IMAGE", image)
    assert run_adapter(monkeypatch, "candidate", "--", "codex", "exec", "-") == 0
    receipt = json.loads((attempt / "a2-trial.json").read_text())
    assert host.calls[1][0][:3] == ["docker-candidate", receipt["trial"], image]
    assert run_adapter(monkeypatch, "verify") == 0
    assert host.calls[2][0] == ["docker-verify", receipt["trial"], image, "", a2_runtime.identity_digest(host.identity)]
    isolation = json.loads((attempt / "verdict.json").read_text())["isolation"]
    assert isolation["image"] == image and isolation["verifier"] == "separate-container"
    assert isolation["host_dependencies"] == host.identity and host.identity["coverage"] == "partial"
    assert json.loads((attempt / "a2-verifier-runtime.json").read_text()) == host.environments["verifier"]
    timing = json.loads((attempt / "candidate-timing.json").read_text())
    assert timing["agent_wall_seconds"] == 2.5 and timing["source"] == "a2-docker-exec"
    assert timing["setup_seconds"] >= 2.25 and timing["teardown_seconds"] >= 1.25


def test_reports_remote_preflight_diagnostic_without_charging_agent_time(a2, monkeypatch):
    host, attempt = a2
    host.candidate_exit = 70
    host.timing.update(agent_dispatched=False, model_channel_exposed=False, agent_wall_seconds=0, setup_seconds=18.5)
    host.environments["candidate"] = {"status": "failed", "reason": "ACL driver: assigned device is busy"}
    assert run_adapter(monkeypatch, "candidate", "--", "codex", "exec", "-") == 70
    assert json.loads((attempt / "verdict.json").read_text()) == {
        "verdict": "infra_error", "reason": "ACL driver: assigned device is busy"}
    timing = json.loads((attempt / "candidate-timing.json").read_text())
    assert timing["setup_seconds"] >= 18.5 and timing["agent_wall_seconds"] == 0 and timing["agent_dispatched"] is False
    usage = json.loads((attempt / "usage.json").read_text())
    assert usage["source"] == "a2:no_model_call" and usage["coverage"] == "complete" and usage["by_model"] == {}
    assert json.loads((attempt / "a2-no-model-call.json").read_text()) == usage
    assert "host_dependencies" not in json.loads((attempt / "sandbox-runtime.json").read_text())


@pytest.mark.parametrize("missing", ["remote timing", "wrong trial", "ssh disconnect"])
def test_no_zero_inferred_from_a_remote_error_or_missing_samples(a2, monkeypatch, missing):
    from cap_eval.execution.trials import read_usage

    host, attempt = a2
    host.candidate_exit = 255 if missing == "ssh disconnect" else 70
    host.environments["candidate"] = {"status": "failed", "reason": "Driver unavailable EL0005"}
    if missing == "remote timing":
        host.timing = None
    else:
        host.timing.update(agent_dispatched=False, model_channel_exposed=False, agent_wall_seconds=0, trial="wrong")
    assert run_adapter(monkeypatch, "candidate", "--", "codex", "exec", "-") == 70
    assert read_usage(attempt / "usage.json")["coverage"] == "unknown"
    assert not (attempt / "a2-no-model-call.json").exists() and not (attempt / "candidate-timing.json").exists()


def test_ssh_failure_before_candidate_dispatch_is_measured_as_setup(a2, monkeypatch):
    host, attempt = a2
    def inaccessible():
        raise a2_adapter.A2Error("Could not read staged A2 files over SSH (exit 255)")
    monkeypatch.setattr(host, "check_payload", inaccessible)
    assert run_adapter(monkeypatch, "candidate", "--", "codex", "exec", "-") == 70
    timing = json.loads((attempt / "candidate-timing.json").read_text())
    assert not host.calls and timing["agent_wall_seconds"] == 0 and timing["source"] == "a2-adapter-before-dispatch"
    assert json.loads((attempt / "usage.json").read_text())["source"] == "a2:no_model_call"


@pytest.mark.parametrize(("agent_dispatched", "model_exposed", "calls", "coverage", "source"), [
    (False, False, 0, "complete", "a2:no_model_call"),
    (False, True, 0, "complete", "a2:no_model_call"),
    (False, True, 1, "complete", "anthropic_gateway"),
    (True, True, 1, "complete", "anthropic_gateway"),
    (True, True, 0, "unknown", "anthropic_gateway"),
])
def test_relay_teardown_keeps_observed_usage_and_only_certifies_no_dispatch(
        a2, monkeypatch, agent_dispatched, model_exposed, calls, coverage, source):
    from cap_eval.accounting.metering import AnthropicUsage
    from cap_eval.execution.trials import read_usage

    host, attempt = a2
    host.candidate_exit = 70
    host.timing.update(agent_dispatched=agent_dispatched, model_channel_exposed=model_exposed,
                       agent_wall_seconds=2.5 if agent_dispatched else 0)
    host.environments["candidate"] = {"status": "failed", "reason": "ACL driver: EL0005"}
    monkeypatch.setattr(a2_adapter, "gateway_credentials", lambda env: ("https://example.test", ("X-Api-Key", "test")))
    def start(base, auth, token, ledger):
        if calls:
            measured = AnthropicUsage()
            measured.read_json(b'{"id":"example","model":"m","usage":{"input_tokens":4,"output_tokens":2,'
                               b'"cache_creation_input_tokens":0,"cache_read_input_tokens":0}}')
            ledger.finish(ledger.begin(), 200, measured)
        return SimpleNamespace(server_port=1234, shutdown=lambda: None, server_close=ledger.close)
    monkeypatch.setattr(a2_adapter, "start_relay", start)
    assert run_adapter(monkeypatch, "candidate", "--gateway", "anthropic-relay", "--", "claude", "-p") == 70
    timing = json.loads((attempt / "candidate-timing.json").read_text())
    assert timing["agent_wall_seconds"] == host.timing["agent_wall_seconds"] and timing["setup_seconds"] >= 2.25
    usage = read_usage(attempt / "usage.json")
    assert (usage["source"], usage["coverage"], usage["requests"]) == (source, coverage, calls)
    assert (attempt / "a2-no-model-call.json").exists() == (source == "a2:no_model_call")
    if calls:
        assert usage["by_model"]["m"]["output_tokens"] == 2


def test_normal_trial_and_report_consume_preflight_zero_receipts(a2, monkeypatch):
    from cap_eval.reporting import report
    from cap_eval.execution import runner

    host, attempt = a2
    host.candidate_exit = 70
    host.timing.update(agent_dispatched=False, model_channel_exposed=False, agent_wall_seconds=0, setup_seconds=20)
    host.environments["candidate"] = {"status": "failed", "reason": "ACL driver: EL0005"}
    monkeypatch.setenv("CAP_EVAL_VERDICT_FILE", str(attempt / "candidate-verdict.json"))
    def execute(argv, files, context, phase, timeout, **kwargs):
        assert phase == "candidate" and kwargs["adapter"] == "a2"
        return {"duration_seconds": 27, "status": "exited", "returncode": run_adapter(monkeypatch, *argv)}
    monkeypatch.setattr(runner, "run_command", execute)
    context = runner.ExecutionContext(attempt, attempt, attempt, attempt / "prompt.md", "m",
                                      runner.Slot("case", "proposal.v2", 1))
    trial = runner.command_trial({"timeout_seconds": 120},
                                 {"adapter": "a2", "verifier": []},
                                 {"entry": ["candidate", "--", "codex", "exec", "-"], "entry_files": []}, context)
    assert trial["verdict"] == "infra_error" and "EL0005" in trial["reason"]
    timing = report.trial_timing(trial)
    assert timing["candidate_seconds"] == 0 and timing["adapter_wall_seconds"] == 27 and timing["setup_seconds"] >= 20
    assert report.summarize_usage([trial["usage"]])["total_tokens"] == 0


def test_cap_eval_cli_reports_zero_for_proven_failure_before_ssh(tmp_path, monkeypatch):
    from cap_eval.cli import main

    # The real isolated adapter rejects this target locally, before opening any SSH connection.
    monkeypatch.setenv("CAP_EVAL_A2_TARGET", "invalid host alias with spaces")
    monkeypatch.setenv("CAP_EVAL_A2_ROOT", "/staged/a2")
    output = tmp_path / "run"
    config = Path(__file__).resolve().parents[1] / "benchmarks/a2/eval.yaml"
    assert main(["run", str(config), "--only", "mindspeed", "-o", str(output)]) == 0
    record = json.loads(next((output / "trials").rglob("record.json")).read_text(encoding="utf-8"))
    assert record["verdict"] == "infra_error" and "CAP_EVAL_A2_TARGET" in record["reason"]
    assert record["execution"]["agent_wall_seconds"] == 0 and record["usage"]["source"] == "a2:no_model_call"
    report = json.loads((output / "report.json").read_text(encoding="utf-8"))
    cell = report["matrix"][0]["results"]["mindspeed"]
    assert cell["timing"]["candidate_seconds"] == 0 and cell["timing"]["adapter_wall_seconds"] > 0


def test_verifier_checks_protected_before_and_after_against_candidate(a2, monkeypatch):
    host, attempt = a2
    assert run_adapter(monkeypatch, "candidate", "--", "codex", "exec", "-") == 0
    for label in ("before", "after"):
        host.environments["verifier"][label]["host"]["hostname_sha256"] = "b" * 64
    assert run_adapter(monkeypatch, "verify") == 2
    verdict = json.loads((attempt / "verdict.json").read_text())
    assert verdict["verdict"] == "infra_error" and "measurements differ" in verdict["reason"]


@pytest.mark.parametrize("mutation", ["health", "device", "duration", "after"])
def test_candidate_rejects_incomplete_or_unstable_receipts(a2, monkeypatch, mutation):
    host, attempt = a2
    receipt = host.environments["candidate"]
    if mutation == "duration":
        receipt["after_seconds"] = -1
    elif mutation == "after":
        del receipt["after"]
    else:
        for label in ("before", "after"):
            if mutation == "health":
                receipt[label]["runtime"]["tensor_check"] = "unavailable"
            else:
                receipt[label]["device"]["physical_index"] = "1"
    assert run_adapter(monkeypatch, "candidate", "--", "codex", "exec", "-") == 70
    assert json.loads((attempt / "verdict.json").read_text())["verdict"] == "infra_error"


def test_default_sandbox_requires_pinned_image_before_remote_execution(a2, monkeypatch):
    host, _ = a2
    monkeypatch.delenv("CAP_EVAL_A2_IMAGE")
    assert run_adapter(monkeypatch, "candidate", "--", "codex", "exec", "-") == 70
    assert not host.calls


def test_codex_web_search_cannot_be_changed_in_a_fixed_launch():
    with pytest.raises(a2_adapter.A2Error, match="web_search"):
        a2_adapter.launch_command(["codex", "exec", "--search"], "model", LocalA2.root, LocalA2.root / "trial")


def test_container_sources_match_the_pinned_commit(tmp_path):
    from scripts.a2_container import stage_sources

    repo = tmp_path / "sources/mindspeed"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "code.py").write_text("original")
    subprocess.run(["git", "-C", str(repo), "add", "code.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.com",
                    "-c", "commit.gpgsign=false", "commit", "-qm", "fixture"], check=True)
    revision = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    (repo / "code.py").write_text("changed")
    staged = tmp_path / "trial/sources"
    stage_sources(tmp_path, staged, "mindspeed", {"mindspeed": revision})
    assert (staged / "mindspeed/code.py").read_text() == "original"
    assert not (staged / "mindspeed/.git").exists()
