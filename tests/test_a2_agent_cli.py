import json
import subprocess
import sys
from contextlib import contextmanager
from pathlib import PurePosixPath
from types import SimpleNamespace

import pytest

from scripts import a2_adapter


class LocalA2:
    root = PurePosixPath("/staged/a2")
    device = "0"

    def __init__(self):
        self.calls = []
        self.transfers = []

    def check_payload(self):
        pass

    def host_script(self, action, trial, *args):
        return [action, trial, *args]

    def ssh(self, args, **options):
        self.calls.append((args, options))
        return subprocess.CompletedProcess(args, 0)

    def transfer(self, local, remote, *, download=False):
        self.transfers.append((local, remote, download))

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
    assert run_adapter(monkeypatch, "candidate", "--", *command, "literal argument ; $HOME") == 0
    receipt = json.loads((attempt / "a2-trial.json").read_text(encoding="utf-8"))
    trial = receipt["trial"]
    assert trial.startswith("proposal.v2-")
    assert host.transfers == [(attempt / "prompt.md", host.root / "trials" / trial / "prompt.md", False)]
    assert host.calls[1][0] == [
        "agent-cli", trial, "0", "255",
        *("configured-model" if arg == "{model}" else arg for arg in command),
        "literal argument ; $HOME",
    ]
    assert host.calls[1][1]["stdin"] == subprocess.DEVNULL

    assert run_adapter(monkeypatch, "verify") == 0
    assert host.calls[2][0] == ["verify", trial, ""]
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

    assert run_adapter(monkeypatch, "candidate", *options) == 0
    receipt = json.loads((attempt / "a2-trial.json").read_text(encoding="utf-8"))
    trial = receipt["trial"]
    argv, ssh_options = host.calls[1]
    expected = ["17897", "255", "claude", "-p"] if action == "agent-cli" else [
        candidate.split(".")[0], "configured-model", "17897", "255",
    ]
    assert argv == [action, trial, *expected]
    assert ssh_options["input"].endswith("\n")
    assert (attempt / "usage.json").is_file()
    assert run_adapter(monkeypatch, "verify") == 0
    assert host.calls[2][0] == ["verify", trial, receipt["workflow"] or ""]


def test_generic_candidate_rejects_paths_as_candidate_ids(a2, monkeypatch):
    host, _ = a2
    monkeypatch.setenv("CAP_EVAL_CANDIDATE_ID", "../not-a-candidate")
    assert run_adapter(monkeypatch, "candidate", "--", "codex", "exec", "-") == 70
    assert host.calls == []
