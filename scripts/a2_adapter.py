"""Bridge a CapEval command trial to the staged A2 environment over SSH."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import re
import secrets
import shlex
import subprocess
import sys
import threading
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cap_eval.metering import UsageLedger, gateway_credentials, start_relay
from cap_eval.storage import EvalError, read_json, write_json


PAYLOAD_FILES = (
    "scripts/a2-host.sh",
    "scripts/a2_container.py",
    "cap_eval/__init__.py",
    "cap_eval/sandbox_network.py",
    "benchmarks/a2/workflow.sh",
    "benchmarks/a2/verify.py",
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
        received = [line.split(maxsplit=1)[0] for line in result.stdout.splitlines() if line]
        if result.returncode or received != expected:
            raise A2Error("The staged A2 workflow, fixture or verifier differs from the local files.")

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
    parser.add_argument("--sandbox", choices=("docker", "host"), default="host")
    options, unknown = parser.parse_known_args(args[:separator])
    workflow = options.workflow
    if not args and name in WORKFLOW_RECIPES:
        workflow = name
    if unknown or bool(workflow) == bool(command) or (separator < len(args) and not command):
        raise A2Error("Use candidate [--gateway MODE] -- COMMAND [ARG ...] or candidate --workflow RECIPE.")
    if command and (not command[0] or any("\0" in arg for arg in command)):
        raise A2Error("An agent command needs an executable and arguments without NUL bytes.")
    return CandidateLaunch(workflow, options.gateway or ("anthropic-relay" if workflow else "native"), command, options.sandbox)


def launch_command(command: list[str], model: str, root: PurePosixPath, target: PurePosixPath) -> list[str]:
    substitutions = {
        "{model}": model,
        "{a2_workspace}": str(target / "workspace"),
        "{a2_prompt}": str(target / "prompt.md"),
        "{a2_sources}": str(root / "sources"),
    }
    markers = re.compile("|".join(map(re.escape, substitutions)))
    return [markers.sub(lambda match: substitutions[match[0]], arg) for arg in command]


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
        write_json(usage_path, ledger.snapshot())


def candidate(host: A2Host, attempt: Path, arguments: list[str] | None = None) -> int:
    name = os.environ["CAP_EVAL_CANDIDATE_ID"]
    if not re.fullmatch(CANDIDATE_ID, name):
        raise A2Error("Invalid A2 candidate ID.")
    launch = parse_launch(name, arguments or [])
    image = os.environ.get("CAP_EVAL_A2_IMAGE", "") if launch.sandbox == "docker" else None
    if image is not None and not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise A2Error("CAP_EVAL_A2_IMAGE must be the immutable Docker image ID staged on A2")
    revisions = {}
    if image and launch.workflow:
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
    timeout = str(max(1, int(os.environ["CAP_EVAL_TIMEOUT_SECONDS"]) - 45))
    host.check_payload()
    with ExitStack() as resources:
        port, ssh_options = "0", {"stdin": subprocess.DEVNULL}
        if launch.gateway == "anthropic-relay":
            port, ssh_options = resources.enter_context(trial_relay(host, attempt))
        prepared = host.ssh(host.host_script("prepare", trial), timeout=30)
        if prepared.returncode:
            raise A2Error("Could not prepare an isolated A2 trial directory.")
        write_json(attempt / "a2-trial.json", {"trial": trial, "device": host.device, "workflow": launch.workflow,
                                               "image": image})
        write_json(attempt / "sandbox-runtime.json", {"engine": launch.sandbox, "image": image,
                   "network": ("model-only" if image else "host"), "verifier": "separate-container" if image else "host",
                   "devices": [host.device]})
        host.transfer(Path(os.environ["CAP_EVAL_PROMPT_FILE"]), target / "prompt.md")
        if image:
            command = launch_command(launch.command, model, host.root, target)
            args = host.host_script("docker-candidate", trial, image, launch.workflow or "", model, port, timeout,
                                    os.environ.get("CAP_EVAL_A2_CODEX_AUTH", ""), json.dumps(revisions), *command)
        elif launch.workflow:
            args = host.host_script("candidate", trial, launch.workflow, model, port, timeout)
        else:
            command = launch_command(launch.command, model, host.root, target)
            args = host.host_script("agent-cli", trial, port, timeout, *command)
        result = host.ssh(args, **ssh_options)
        if result.returncode in (70, 255):
            raise A2Error("The agent launcher or the A2 SSH connection failed.")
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
    image = metadata.get("image")
    args = (host.host_script("docker-verify", trial, image, workflow or "") if image
            else host.host_script("verify", trial, workflow or ""))
    result = host.ssh(args)
    if result.returncode == 255:
        raise A2Error("A2 SSH disconnected during verification.")
    target = host.root / "trials" / trial
    verdict = Path(os.environ["CAP_EVAL_VERDICT_FILE"])
    host.transfer(verdict, target / "precision.json", download=True)
    receipt = attempt / "sandbox-runtime.json"
    if receipt.is_file():
        result_data = read_json(verdict)
        result_data["isolation"] = read_json(receipt)
        write_json(verdict, result_data)
    has_delivery = host.ssh(["test", "-f", target / "delivery/submission.py"], capture_output=True, timeout=15)
    if has_delivery.returncode == 0:
        host.transfer(attempt / "delivery/submission.py", target / "delivery/submission.py", download=True)
    return result.returncode


def main() -> int:
    try:
        arguments = sys.argv[1:]
        if arguments and arguments[0] == "candidate":
            return candidate(A2Host(), Path(os.environ["CAP_EVAL_ATTEMPT_DIR"]), arguments[1:])
        if arguments == ["verify"]:
            return verify(A2Host(), Path(os.environ["CAP_EVAL_ATTEMPT_DIR"]))
        raise A2Error("Use 'candidate' or 'verify' as the A2 adapter action.")
    except (A2Error, argparse.ArgumentError, EvalError, KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"A2 adapter: {error}", file=sys.stderr)
        if sys.argv[1:] == ["verify"] and "CAP_EVAL_VERDICT_FILE" in os.environ:
            write_json(Path(os.environ["CAP_EVAL_VERDICT_FILE"]), {"verdict": "infra_error", "reason": str(error)})
        return 70


if __name__ == "__main__":
    raise SystemExit(main())
