"""Bridge a CapEval command trial to the staged A2 environment over SSH."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import queue
import re
import secrets
import shlex
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cap_eval.accounting.metering import UsageLedger, gateway_credentials, start_relay
from cap_eval.sandbox.sandbox_network import fixed_cli_argv
from cap_eval.storage import EvalError, read_json, write_json

if __package__:
    from . import a2_runtime
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import a2_runtime


PAYLOAD_FILES = (
    "scripts/a2-host.sh",
    "scripts/a2_container.py",
    "scripts/a2_runtime.py",
    "cap_eval/__init__.py",
    "cap_eval/sandbox/__init__.py",
    "cap_eval/sandbox/sandbox_network.py",
    "benchmarks/a2/workflow.sh",
    "benchmarks/a2/verify.py",
    "benchmarks/a2/submission_worker.py",
    "benchmarks/a2/fixture/bias_relu.py",
    "benchmarks/a2/fixture/bias_relu.json",
)
WORKFLOW_RECIPES = ("mindspeed", "cannbot")
CANDIDATE_ID = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}"


class A2Error(RuntimeError):
    pass


class A2Host:
    def __init__(self):
        self.target = os.environ["CAP_EVAL_A2_TARGET"]
        self.root = PurePosixPath(os.environ["CAP_EVAL_A2_ROOT"])
        self.device = os.environ.get("CAP_EVAL_A2_DEVICE", "0")
        self.port = int(os.environ.get("CAP_EVAL_A2_SSH_PORT", "22"))
        self.relay_port = int(os.environ.get("CAP_EVAL_A2_RELAY_PORT", "17897"))
        if not re.fullmatch(r"(?:[\w][\w.-]*@)?[\w][\w.:-]*", self.target):
            raise A2Error("CAP_EVAL_A2_TARGET must be an SSH user/host or alias.")
        if not self.root.is_absolute() or ".." in self.root.parts or str(self.root) == "/":
            raise A2Error("CAP_EVAL_A2_ROOT must be the absolute path to the staged workspace.")
        if not self.device.isdecimal() or not all(1 <= port <= 65535 for port in (self.port, self.relay_port)):
            raise A2Error("Invalid A2 device or port.")

    @property
    def options(self) -> list[str]:
        return [
            "-F", "none", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "UpdateHostKeys=no", "-o", "ConnectTimeout=12", "-o", "ServerAliveInterval=20",
            "-o", "ServerAliveCountMax=2",
        ]

    def ssh(self, args: list[str], **kwargs) -> subprocess.CompletedProcess:
        command = [
            "ssh", *self.options, "-p", str(self.port), self.target,
            shlex.join([str(arg) for arg in args]),
        ]
        return subprocess.run(command, check=False, **kwargs)

    def transfer(self, local: Path, remote: PurePosixPath, *, download: bool = False) -> None:
        if download:
            local.parent.mkdir(parents=True, exist_ok=True)
        endpoints = [str(local), f"{self.target}:{remote}"]
        if download:
            endpoints.reverse()
        result = subprocess.run(
            ["scp", "-q", *self.options, "-P", str(self.port), *endpoints], check=False, timeout=45,
        )
        if result.returncode:
            raise A2Error("A2 evidence or task transfer failed.")

    def host_script(self, action: str, trial: str, *args) -> list[str]:
        return ["bash", self.root / "payload/scripts/a2-host.sh", action, self.root, trial, self.device, *args]

    def check_payload(self) -> None:
        project = Path(__file__).resolve().parents[1]
        expected = [hashlib.sha256((project / name).read_bytes()).hexdigest() for name in PAYLOAD_FILES]
        remote = [self.root / "payload" / name for name in PAYLOAD_FILES]
        result = self.ssh(["sha256sum", *remote], capture_output=True, text=True, timeout=20)
        if result.returncode:
            detail = result.stderr.strip().splitlines()
            hint = f": {detail[-1][:512]}" if detail else ""
            raise A2Error(f"Could not read staged A2 files over SSH (exit {result.returncode}){hint}")
        received = [line.split(maxsplit=1)[0] for line in result.stdout.splitlines() if line]
        if received != expected:
            different = [name for i, name in enumerate(PAYLOAD_FILES) if i >= len(received) or received[i] != expected[i]]
            raise A2Error("A2 payload digest mismatch: " + ", ".join(different or ["unexpected output"]))

    @contextmanager
    def reverse_forward(self, local_port: int):
        command = [
            "ssh", *self.options, "-o", "ExitOnForwardFailure=yes", "-T", "-p", str(self.port),
            "-R", f"127.0.0.1:{self.relay_port}:127.0.0.1:{local_port}", self.target,
            "echo cap-eval-forward-ready; exec cat >/dev/null",
        ]
        with subprocess.Popen(
            command, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True,
        ) as process:
            ready: queue.Queue = queue.Queue()

            def drain():
                while line := process.stdout.readline():
                    if line.strip() == "cap-eval-forward-ready":
                        ready.put(True)
                ready.put(False)

            reader = threading.Thread(target=drain, daemon=True)
            reader.start()
            try:
                if not ready.get(timeout=20):
                    raise A2Error(f"Could not open the authorized A2 SSH relay port {self.relay_port}.")
                yield self.relay_port
            except queue.Empty as error:
                raise A2Error("Timed out opening the A2 reverse SSH model tunnel.") from error
            finally:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=10)
                reader.join(timeout=2)


@dataclass(frozen=True)
class CandidateLaunch:
    workflow: str | None
    gateway: str
    command: list[str]
    sandbox: str


def parse_launch(name: str, args: list[str]) -> CandidateLaunch:
    separator = args.index("--") if "--" in args else len(args)
    command = args[separator + 1:]
    parser = argparse.ArgumentParser(prog="a2_adapter.py candidate", add_help=False, exit_on_error=False)
    parser.add_argument("--workflow", choices=WORKFLOW_RECIPES)
    parser.add_argument("--gateway", choices=("native", "anthropic-relay"))
    parser.add_argument("--sandbox", choices=("docker", "host"), default="docker")
    options, unknown = parser.parse_known_args(args[:separator])
    workflow = options.workflow
    if not workflow and not command and separator == len(args) and name in WORKFLOW_RECIPES:
        workflow = name
    if unknown or bool(workflow) == bool(command) or (separator < len(args) and not command):
        raise A2Error("Use candidate [--gateway MODE] -- COMMAND [ARG ...] or candidate --workflow RECIPE.")
    if command and (not command[0] or any("\0" in arg for arg in command)):
        raise A2Error("An agent command needs an executable and arguments without NUL bytes.")
    claude = command and PurePosixPath(command[0]).name == "claude"
    gateway = options.gateway or ("anthropic-relay" if workflow or claude else "native")
    if options.sandbox == "docker" and gateway == "native" and (workflow or claude):
        raise A2Error("Select the Anthropic relay for Claude Code in the offline A2 container")
    return CandidateLaunch(workflow, gateway, command, options.sandbox)


def launch_command(command: list[str], model: str, root: PurePosixPath, target: PurePosixPath) -> list[str]:
    substitutions = {
        "{model}": model,
        "{a2_workspace}": str(target / "workspace"),
        "{a2_prompt}": str(target / "prompt.md"),
        "{a2_sources}": str(root / "sources"),
    }
    markers = re.compile("|".join(map(re.escape, substitutions)))
    result = [markers.sub(lambda match: substitutions[match[0]], arg) for arg in command]
    try:
        return fixed_cli_argv(result)[0]
    except ValueError as exc:
        raise A2Error(str(exc)) from exc


@contextmanager
def trial_relay(host: A2Host, attempt: Path):
    usage_path = Path(os.environ["CAP_EVAL_USAGE_FILE"])
    base, auth = gateway_credentials(os.environ)
    token = secrets.token_urlsafe(32)
    ledger = UsageLedger(attempt / "model-requests.jsonl", snapshot_path=usage_path)
    server = start_relay(base, auth, token, ledger)
    try:
        with host.reverse_forward(server.server_port) as port:
            yield str(port), {"input": f"{token}\n", "text": True, "encoding": "utf-8"}
    finally:
        server.shutdown()
        server.server_close()
        ledger.close()


def matching_environment(receipt, phase, image, device):
    if not isinstance(receipt, dict):
        raise A2Error(f"Invalid A2 {phase} runtime receipt")
    identity = receipt.get("before")
    if receipt.get("status") != "matched":
        raise A2Error(receipt.get("reason") or f"The A2 {phase} runtime check failed")
    if (receipt.get("phase") != phase or not isinstance(identity, dict) or identity != receipt.get("after")
            or identity.get("coverage") != "partial" or identity.get("method") != a2_runtime.METHOD
            or identity.get("image") != image
            or not all(isinstance(identity.get(k), dict) for k in ("host", "device", "runtime"))
            or not identity["host"].get("hostname_sha256") or not identity["device"].get("device_number")
            or identity["device"].get("physical_index") != device
            or not isinstance(identity.get("mounts"), list) or not identity["mounts"]
            or identity["runtime"].get("tensor_check") != "pass"
            or identity["runtime"].get("triton_backend") not in ("ascend", "npu")
            or not identity["runtime"].get("device_name")):
        raise A2Error(f"The A2 {phase} lacks matching host, device and runtime measurements")
    for key in ("before_seconds", "after_seconds"):
        if type(receipt.get(key)) not in (int, float) or not math.isfinite(receipt[key]) or receipt[key] < 0:
            raise A2Error(f"The A2 {phase} did not time its runtime check")
    return identity


def remote_timing(value, trial, device, image, exit_code):
    keys = ("setup_seconds", "agent_wall_seconds", "teardown_seconds")
    if (not isinstance(value, dict) or type(value.get("schema_version")) is not int or value["schema_version"] != 1
            or value.get("trial") != trial
            or value.get("device") != device or value.get("image") != image
            or type(value.get("agent_dispatched")) is not bool or type(value.get("model_channel_exposed")) is not bool
            or any(type(value.get(k)) not in (int, float) or not math.isfinite(value[k]) or value[k] < 0 for k in keys)
            or (not value["agent_dispatched"] and (exit_code != 70 or value["agent_wall_seconds"] != 0))
            or (value["agent_dispatched"] and not value["model_channel_exposed"])):
        raise A2Error("Missing or inconsistent timing from the A2 trial controller")
    return value


def record_no_call(attempt, model_channel_exposed):
    path = Path(os.environ.get("CAP_EVAL_USAGE_FILE", attempt / "usage.json"))
    empty_relay = False
    if path.is_file():
        try:
            prior = read_json(path)
        except EvalError:
            return
        # Preserve any requests, even when their usage is unknown or they arrived during workflow setup.
        empty_relay = (isinstance(prior, dict) and prior.get("source") == "anthropic_gateway"
                       and type(prior.get("requests")) is int and prior["requests"] == 0
                       and prior.get("unresolved_requests") == 0 and prior.get("by_model") == {}
                       and not prior.get("observations") and not prior.get("reported_amounts"))
        if not empty_relay:
            return
    if model_channel_exposed and not empty_relay:
        return
    usage = {"source": "a2:no_model_call", "coverage": "complete", "by_model": {}, "observations": [],
             "requests": 0, "provenance": "host_controller", "reason": "Agent was not dispatched",
             "request_timing": {"model_wait_seconds": 0, "measured_requests": 0, "first_token_measured_requests": 0,
                                "requests": []}}
    write_json(attempt / "a2-no-model-call.json", usage)
    write_json(path, usage)


class CandidateAccounting:
    def __init__(self):
        self.started = time.monotonic()
        self.dispatched = self.returned = self.cleanup = None
        self.timing = None
        self.source = "a2-docker-exec"

    def begin_local_cleanup(self):
        self.cleanup = time.monotonic()

    def finish(self, attempt):
        now = time.monotonic()
        if self.dispatched is None:
            # Local checks or staging failed before the SSH invocation that can start a candidate.
            split = self.cleanup if self.cleanup is not None else now
            receipt = {"source": "a2-adapter-before-dispatch", "agent_dispatched": False, "model_channel_exposed": False,
                       "setup_seconds": split - self.started, "agent_wall_seconds": 0, "teardown_seconds": now - split}
        elif self.timing is not None and self.returned is not None:
            receipt = {**self.timing, "source": self.source}
            remote_wall = sum(receipt[key] for key in ("setup_seconds", "agent_wall_seconds", "teardown_seconds"))
            # The round trip includes SSH launch/return overhead outside the remote controller's clock.
            ssh_overhead = max(0, self.returned - self.dispatched - remote_wall)
            receipt["ssh_overhead_seconds"] = ssh_overhead
            receipt["setup_seconds"] += self.dispatched - self.started + ssh_overhead
            receipt["teardown_seconds"] += now - self.returned
        else:
            return  # SSH was dispatched but there is no complete controller receipt.
        write_json(attempt / "candidate-timing.json", receipt)
        if not receipt["agent_dispatched"]:
            record_no_call(attempt, receipt["model_channel_exposed"])


def candidate(host: A2Host | None, attempt: Path, arguments: list[str] | None = None) -> int:
    accounting = CandidateAccounting()
    try:
        return dispatch_candidate(host or A2Host(), attempt, arguments or [], accounting)
    finally:
        # The relay has finished writing its ledger before a proven zero is published.
        accounting.finish(attempt)


def dispatch_candidate(host: A2Host, attempt: Path, arguments: list[str], accounting: CandidateAccounting) -> int:
    name = os.environ["CAP_EVAL_CANDIDATE_ID"]
    if not re.fullmatch(CANDIDATE_ID, name):
        raise A2Error("Invalid A2 candidate ID.")
    launch = parse_launch(name, arguments)
    image = os.environ.get("CAP_EVAL_A2_IMAGE")
    docker = launch.sandbox == "docker"
    if (docker or image is not None) and not re.fullmatch(r"sha256:[0-9a-f]{64}", image or ""):
        raise A2Error("CAP_EVAL_A2_IMAGE must be the immutable Docker image ID staged on A2")
    revisions = {}
    if docker and launch.workflow:
        manifest = read_json(attempt.parents[4] / "manifest.json")
        candidate_spec = next(item for item in manifest["candidates"] if item["id"] == name)
        revisions[launch.workflow] = candidate_spec["artifact_ref"].rpartition("@")[2]
        if launch.workflow == "cannbot":
            for key in ("skills", "knowledge"):
                revisions["cannbot-" + key] = candidate_spec["environment"][key]
        if not all(re.fullmatch(r"[0-9a-f]{40}", rev) for rev in revisions.values()):
            raise A2Error("The A2 workflow and dependencies must identify exact Git revisions")
    trial = f"{name}-{secrets.token_hex(8)}"
    target = host.root / "trials" / trial
    model = os.environ["CAP_EVAL_MODEL"]
    timeout = str(max(1, int(os.environ["CAP_EVAL_TIMEOUT_SECONDS"])))
    host.check_payload()
    with ExitStack() as resources:
        port, ssh_options = "0", {"stdin": subprocess.DEVNULL}
        if launch.gateway == "anthropic-relay":
            port, ssh_options = resources.enter_context(trial_relay(host, attempt))
        resources.callback(accounting.begin_local_cleanup)
        prepared = host.ssh(host.host_script("prepare", trial), timeout=30)
        if prepared.returncode:
            raise A2Error("Could not prepare an isolated A2 trial directory.")
        write_json(attempt / "a2-trial.json", {"trial": trial, "device": host.device, "workflow": launch.workflow,
                                               "image": image, "sandbox": launch.sandbox})
        write_json(attempt / "sandbox-runtime.json", {"engine": launch.sandbox, "image": image if docker else None,
                   "network": ("model-only" if docker else "host"), "model_channel": launch.gateway if docker else None,
                   "web_search": "disabled-by-claude-cli" if launch.workflow else fixed_cli_argv(launch.command)[1],
                   "verifier": "separate-container", "verifier_image": image, "devices": [host.device]})
        host.transfer(Path(os.environ["CAP_EVAL_PROMPT_FILE"]), target / "prompt.md")
        if docker:
            command = launch_command(launch.command, model, host.root, target)
            args = host.host_script("docker-candidate", trial, image, launch.workflow or "", model, port, timeout,
                                    os.environ.get("CAP_EVAL_A2_CODEX_AUTH", ""), json.dumps(revisions), *command)
        elif launch.workflow:
            args = host.host_script("candidate", trial, launch.workflow, model, port, timeout)
        else:
            command = launch_command(launch.command, model, host.root, target)
            args = host.host_script("agent-cli", trial, port, timeout, *command)
        accounting.dispatched = time.monotonic()
        result = host.ssh(args, **ssh_options)
        accounting.returned = time.monotonic()
        if result.returncode == 255:
            raise A2Error("The A2 SSH connection failed.")
        if docker:
            timing_error = None
            try:
                timing_file = attempt / "a2-controller-timing.json"
                host.transfer(timing_file, target / "candidate-timing.json", download=True)
                accounting.timing = remote_timing(read_json(timing_file), trial, host.device, image, result.returncode)
            except (OSError, A2Error, EvalError, subprocess.SubprocessError) as error:
                timing_error = error
            evidence_file = attempt / "a2-candidate-runtime.json"
            host.transfer(evidence_file, target / "candidate-runtime.json", download=True)
            environment = read_json(evidence_file)
            identity = matching_environment(environment, "candidate", image, host.device)
            isolation_path = attempt / "sandbox-runtime.json"
            isolation = read_json(isolation_path)
            write_json(isolation_path, {**isolation, "host_dependencies": identity})
            if result.returncode == 70:
                raise A2Error(environment.get("reason") or "The isolated A2 agent launcher failed.")
            if timing_error:
                raise timing_error
        else:
            if result.returncode == 70:
                raise A2Error("The A2 agent launcher failed.")
            accounting.source = "a2-host-ssh-command"
            accounting.timing = {"setup_seconds": 0, "agent_wall_seconds": accounting.returned - accounting.dispatched,
                                 "teardown_seconds": 0, "agent_dispatched": True, "model_channel_exposed": True}
    return result.returncode


def verify(host: A2Host, attempt: Path) -> int:
    metadata = read_json(attempt / "a2-trial.json")
    trial = metadata.get("trial") if isinstance(metadata, dict) else None
    if not isinstance(trial, str) or not re.fullmatch(rf"{CANDIDATE_ID}-[a-f0-9]{{16}}", trial):
        raise A2Error("Invalid A2 trial directory in the execution receipt.")
    name = trial.rsplit("-", 1)[0]
    if name != os.environ.get("CAP_EVAL_CANDIDATE_ID", name):
        raise A2Error("The A2 execution receipt belongs to a different candidate.")
    workflow = metadata.get("workflow", name if name in WORKFLOW_RECIPES else None)
    if workflow is not None and workflow not in WORKFLOW_RECIPES:
        raise A2Error("Invalid A2 workflow in the execution receipt.")
    host.check_payload()
    image = metadata.get("image") or os.environ.get("CAP_EVAL_A2_IMAGE")
    if not isinstance(image, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise A2Error("Isolated A2 verification needs the staged immutable CAP_EVAL_A2_IMAGE")
    receipt = attempt / "sandbox-runtime.json"
    isolation = read_json(receipt) if receipt.is_file() else {}
    expected = isolation.get("host_dependencies")
    if metadata.get("sandbox") == "docker" and (not isinstance(expected, dict) or expected.get("method") != a2_runtime.METHOD):
        raise A2Error("Missing the A2 candidate's trusted runtime measurement")
    checks = [a2_runtime.identity_digest(expected)] if expected else []
    if expected and "configured_command" in expected["runtime"]:
        checks.append(expected["runtime"]["configured_command"]["command"])
    args = host.host_script("docker-verify", trial, image, workflow or "", *checks)
    result = host.ssh(args)
    if result.returncode not in (0, 1, 2):
        raise A2Error(f"The A2 verifier controller or SSH connection failed (exit {result.returncode}).")
    target = host.root / "trials" / trial
    verdict = Path(os.environ["CAP_EVAL_VERDICT_FILE"])
    host.transfer(verdict, target / "precision.json", download=True)
    result_data = read_json(verdict)
    if isolation:
        if expected:
            runtime_path = attempt / "a2-verifier-runtime.json"
            host.transfer(runtime_path, target / "precision.runtime.json", download=True)
            if result_data.get("verdict") != "infra_error":
                verified = matching_environment(read_json(runtime_path), "verifier", image, host.device)
                if result_data.get("host_dependencies") != expected or verified != expected:
                    result_data = {"verdict": "infra_error", "reason": "A2 verifier and candidate host/device measurements differ"}
        result_data["isolation"] = isolation
        write_json(verdict, result_data)
    has_delivery = host.ssh(["test", "-f", target / "delivery/submission.py"], capture_output=True, timeout=15)
    if has_delivery.returncode == 0:
        host.transfer(attempt / "delivery/submission.py", target / "delivery/submission.py", download=True)
    return 2 if result_data.get("verdict") == "infra_error" else result.returncode


def main() -> int:
    try:
        arguments = sys.argv[1:]
        if arguments and arguments[0] == "candidate":
            return candidate(None, Path(os.environ["CAP_EVAL_ATTEMPT_DIR"]), arguments[1:])
        if arguments == ["verify"]:
            return verify(A2Host(), Path(os.environ["CAP_EVAL_ATTEMPT_DIR"]))
        raise A2Error("Use 'candidate' or 'verify' as the A2 adapter action.")
    except (A2Error, argparse.ArgumentError, EvalError, KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"A2 adapter: {error}", file=sys.stderr)
        if "CAP_EVAL_VERDICT_FILE" in os.environ:
            write_json(Path(os.environ["CAP_EVAL_VERDICT_FILE"]), {"verdict": "infra_error", "reason": str(error)})
        return 70


if __name__ == "__main__":
    raise SystemExit(main())
