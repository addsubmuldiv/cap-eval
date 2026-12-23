"""A trusted local Workflow with tools confined to this trial's leased containers."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import base64
import json
import os
from pathlib import Path
import secrets
import shlex
import socketserver
import subprocess
import sys
import tempfile
from threading import Thread
import time
from uuid import uuid4

from ..storage import EvalError
from . import workspace_delta as delta
from .command_sandbox import apply_init_shell


class ToolUsageError(ValueError):
    """An agent can correct its invocation without invalidating the lease."""


def mapped(value, workspace, artifact):
    if isinstance(value, list):
        return [mapped(x, workspace, artifact) for x in value]
    if isinstance(value, dict):
        return {k: mapped(v, workspace, artifact) for k, v in value.items()}
    if isinstance(value, str):
        for root, target in ((workspace, "/workspace"), (artifact, "/artifact")):
            if root and Path(value).is_absolute() and Path(value).is_relative_to(root):
                relative = Path(value).relative_to(root)
                if ".." in relative.parts:
                    raise ValueError("Path escapes execution root")
                return target + ("/" + relative.as_posix() if relative.parts else "")
    return value


class WorkspaceIndex:
    """Disposable index outside the worktree. Never touch the candidate's own Git state."""

    def __init__(self, root, directory):
        self.root = root
        self.directory = directory
        self.stamps = {}
        self.digests = {}
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_ATTR_NOSYSTEM="1", GIT_LITERAL_PATHSPECS="1")
        self.git("init", "--quiet", "--bare", "--template=", str(directory))
        self.env.update(GIT_DIR=str(directory), GIT_WORK_TREE=str(root))

    def git(self, *args, data=b""):
        return subprocess.run(["git", *args], cwd=self.root, env=self.env, input=data,
                              stdout=subprocess.PIPE, check=True).stdout

    def modified(self):
        if not self.stamps:
            return set()
        names = self.git("diff-files", "--name-only", "-z", "--no-ext-diff", "--")
        return {item.decode("utf-8") for item in names.split(b"\0") if item}

    def update(self, changed, stamps):
        changed.update(self.stamps.keys() - stamps.keys())
        if changed:
            paths = b"".join(name.encode("utf-8") + b"\0" for name in sorted(changed))
            self.git("update-index", "--add", "--remove", "-z", "--stdin", data=paths)
        self.stamps = stamps


class Session:
    def __init__(self, context, group, workers, deadline, index_path):
        self.root = context.workspace.resolve()
        self.artifact = context.artifact.resolve() if context.artifact else None
        self.log = context.attempt_dir / "distributed.log"
        self.group = group
        self.workers = workers
        self.deadline = deadline
        self.previous = None
        self.index = WorkspaceIndex(self.root, index_path)
        self.sync = Path(delta.__file__).read_text(encoding="utf-8")
        self.error = None

    def invoke(self, worker, argv, *, data=None, env=None, timeout=None, init=False):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise EvalError("Trial deadline reached")
        command = ["docker", "exec", "-i", "-w", "/workspace"]
        for key, value in (env or {}).items():
            command.extend(["-e", f"{key}={value}"])
        if init:
            argv = apply_init_shell(argv, self.group.spec.get("init_shell"))
        return worker.remote.run([*command, worker.container, *argv], input_bytes=data,
                                 timeout=min(left, timeout or left), check=False)

    def transfer(self, worker, payload):
        reply = self.invoke(worker, ["python3", "-I", "-c", self.sync], data=json.dumps(payload).encode())
        if reply.returncode:
            raise EvalError(f"Workspace synchronization failed: {reply.stderr.decode(errors='replace')[-800:]}")
        return json.loads(reply.stdout)

    def gate(self, args, env):
        if not self.artifact:
            raise EvalError("A remote gate needs a pinned Workflow artifact")
        if args and args[0] == sys.executable:
            args = args[1:]
            prefix = ["python3", "-B"]
        else:
            prefix = []
        args = mapped(args, self.root, self.artifact)
        if not args or not args[0].startswith("/artifact/"):
            raise EvalError("Gate must be inside the pinned artifact")
        timeout = float(env["MINDSPEED_GATE_TIMEOUT"])
        keys = {"MINDSPEED_WORKFLOW_STATE", "MINDSPEED_WORKFLOW_HANDOFF", "MINDSPEED_GATE_UPSTREAM",
                "MINDSPEED_GATE_OUTPUTS", "MINDSPEED_GATE_OUTPUT"}
        values = {k: mapped(v, self.root, self.artifact) for k, v in env.items() if k in keys}
        variables = env.get("MINDSPEED_WORKFLOW_VARIABLES")
        if variables is None and (self.root / "state_transitions.jsonl").is_file():
            with (self.root / "state_transitions.jsonl").open(encoding="utf-8") as stream:
                variables = json.dumps(json.loads(stream.readline())["variables"])
        if variables:
            values["MINDSPEED_WORKFLOW_VARIABLES"] = json.dumps(
                mapped(json.loads(variables), self.root, self.artifact))
        values.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        return self.invoke(self.workers[0], [*prefix, *args], env=values, timeout=timeout, init=True)

    def check_local(self, current):
        allowed = set(dict(delta.reports(self.root, current))) | set(delta.RUNNER_STATE)
        for name in current.keys() | self.previous.keys():
            if name not in allowed and current.get(name) != self.previous.get(name):
                raise EvalError(f"Unexpected local edit outside Runner reports: {name}")

    def publish(self):
        current = delta.manifest(self.root, self.previous, self.index)
        change = delta.diff(self.root, self.previous or {}, current)
        if self.previous is not None:
            self.check_local(current)
            change["base"] = self.previous
        self.transfer(self.workers[0], change)
        self.previous = current

    def collect(self, reports=False):
        change = self.transfer(self.workers[0], {"before": self.previous, "reports": reports, "check_state": True})
        current = delta.manifest(self.root, self.previous)
        self.check_local(current)
        if not change["files"] and not change["remove"]:
            return
        incoming = self.previous.copy()
        for name in change["remove"]:
            if name not in self.previous:
                raise EvalError("Unexpected remote removal")
            del incoming[name]
        for name in change["files"]:
            incoming[name] = change["manifest"][name]
        change["manifest"] = delta.merge(self.previous, current, incoming)
        change["remove"] = [name for name in change["remove"] if name in current]
        delta.apply(self.root, change)
        self.previous = incoming

    def finish(self):
        if self.previous is not None:
            self.deadline = max(self.deadline, time.monotonic() + 60)
            self.collect()
            self.previous = None

    def distribute(self):
        # Relay deltas through the existing SSH channels, without staging code on disk.
        def copy(worker):
            current = self.transfer(worker, {"inventory": True})
            change = self.transfer(self.workers[0], {"before": current})
            self.transfer(worker, change)
            return change["manifest"]

        with ThreadPoolExecutor(len(self.workers) - 1) as pool:
            copies = list(pool.map(copy, self.workers[1:]))
        primary = self.transfer(self.workers[0], {"inventory": True})
        if any(files != primary for files in copies):
            raise EvalError("Primary workspace changed during distribution")

    def command(self, request):
        op, args = request["op"], request["argv"]
        if not isinstance(args, list) or any(not isinstance(x, str) or "\0" in x for x in args):
            raise ToolUsageError("Expected a list of command arguments")
        if op == "env":
            return subprocess.CompletedProcess([], 0, json.dumps(self.group.topology()).encode() + b"\n", b"")
        if op == "logs":
            return subprocess.CompletedProcess([], 0, self.log.read_bytes()[-65536:], b"")
        if op not in ("exec", "run", "gate", "pull") or not args:
            raise ToolUsageError("Use env, logs, pull FILE, exec -- COMMAND or run -- COMMAND")
        if op == "pull":
            if len(args) != 1:
                raise ToolUsageError("pull accepts a relative /output path")
            try:
                delta.checked(self.root, args[0])
            except ValueError as exc:
                raise ToolUsageError(str(exc)) from exc
            args = ["python3", "-I", "-c", PULL, args[0]]
        elif op != "gate":
            if args[0] != "--" or len(args) < 2:
                raise ToolUsageError("Expected -- COMMAND")
            args = mapped(args[1:], self.root, self.artifact)
        nodes = self.workers if op == "run" else self.workers[:1]
        if self.previous is None or op == "gate":
            self.publish()
        if op == "gate":
            result = self.gate(args, request["env"])
            self.collect(reports=True)
        elif len(nodes) == 1:
            data = base64.b64decode(request["stdin"], validate=True) if "stdin" in request else None
            result = self.invoke(nodes[0], args, data=data, init=True)
        else:
            self.distribute()
            with ThreadPoolExecutor(len(nodes)) as pool:
                results = list(pool.map(lambda w: self.invoke(w, args, init=True), nodes))
            result = subprocess.CompletedProcess(args, next((r.returncode for r in results if r.returncode), 0),
                                                 b"".join(r.stdout for r in results),
                                                 b"".join(r.stderr for r in results))
        with self.log.open("ab") as stream:
            stream.write(f"[{op}] exit={result.returncode}\n".encode())
            stream.write(result.stdout + result.stderr + b"\n")
        return result


PULL = """
from pathlib import Path
import shutil, sys
root = Path('/output')
source = root / sys.argv[1]
if not source.is_file() or source.resolve() != source:
    raise ValueError('Expected a regular file in /output')
target = Path('/workspace') / sys.argv[1]
if target.resolve() != target:
    raise ValueError('Cannot pull through a link')
target.parent.mkdir(parents=True, exist_ok=True)
shutil.copy2(source, target)
"""


@contextmanager
def local_tools(context, group, timeout, env):
    deadline = time.monotonic() + timeout
    token, gate_token = secrets.token_hex(32), secrets.token_hex(32)
    with tempfile.TemporaryDirectory() as empty, group.worker_job(
            Path(empty), ["sleep", str(int(timeout) + 90)], uuid4().hex, deadline,
            development=True, artifact=context.artifact) as workers:
        for worker in workers:
            worker.remote.docker(["start", worker.container])
        session = Session(context, group, workers, deadline, Path(env["HOME"]) / "sync.git")

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.connection.settimeout(5)
                try:
                    req = json.loads(self.rfile.readline(1024 * 1024))
                    expected = gate_token if req["op"] == "gate" else token
                    if not secrets.compare_digest(req["token"], expected):
                        return
                except (ValueError, TypeError, KeyError, OSError):
                    return
                self.connection.settimeout(None)
                try:
                    if session.error:
                        raise EvalError(session.error)
                    result = session.command(req)
                    code, out, err = result.returncode, result.stdout, result.stderr
                except ToolUsageError as exc:
                    code, out, err = 2, b"", str(exc).encode()
                except (EvalError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
                    session.error = str(exc)
                    code, out, err = 125, b"", str(exc).encode()
                payload = {"exit": code, "out": base64.b64encode(out).decode(), "err": base64.b64encode(err).decode()}
                self.wfile.write(json.dumps(payload).encode() + b"\n")

        with socketserver.TCPServer(("127.0.0.1", 0), Handler) as server:
            client = [sys.executable, "-I", str(Path(__file__).with_name("local_job_client.py"))]
            command = subprocess.list2cmdline(client) if os.name == "nt" else shlex.join(client)
            tools = Path(env["HOME"]) / "bin"
            tools.mkdir(exist_ok=True)
            launcher = tools / ("capeval-job.cmd" if os.name == "nt" else "capeval-job")
            launcher.write_text(("@echo off\n" + command + " %*\n") if os.name == "nt"
                                else '#!/bin/sh\nexec ' + command + ' "$@"\n', encoding="utf-8")
            launcher.chmod(0o700)
            instructions = (
                "The authoritative code is in /workspace on node 0. Use capeval-job exec -- COMMAND "
                "for ALL source reads, searches, edits, git and tests. For example: capeval-job exec -- git status. "
                "Pipe UTF-8 text to capeval-job exec --stdin -- python3 - for multiline edits. "
                "Do not use local file tools for source code. Write Workflow handoff reports locally for Runner "
                "validation. Gates execute remotely. Use capeval-job env for topology, capeval-job run -- COMMAND "
                "for distributed training, capeval-job logs for logs and capeval-job pull RELATIVE_PATH to copy "
                "from /output into /workspace. Code returns at trial end. Do not use SSH or Docker directly."
            )
            if os.name == "nt":
                (Path(env["CODEX_HOME"]) / "config.toml").write_text(
                    '[windows]\nsandbox = "unelevated"\n', encoding="utf-8")
            env.update(PATH=str(tools) + os.pathsep + env["PATH"], CAP_EVAL_JOB_TICKET=token,
                       CAP_EVAL_JOB_PORT=str(server.server_address[1]), MINDSPEED_AGENT_CONTEXT=instructions,
                       MINDSPEED_GATE_EXECUTOR=json.dumps([*client, "gate"]), MINDSPEED_EXECUTOR_TOKEN=gate_token)
            thread = Thread(target=server.serve_forever, args=(0.1,), daemon=True)
            thread.start()
            try:
                yield session
            finally:
                server.shutdown()
                thread.join()
                session.finish()
