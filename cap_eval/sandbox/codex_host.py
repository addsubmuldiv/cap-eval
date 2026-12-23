"""Use a host-owned Codex login and a container-owned Codex execution server."""

from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import signal
import socketserver
import subprocess
import tempfile
from threading import Lock, Thread
from uuid import UUID

from ..accounting.native_usage import codex
from ..accounting.usage import usage_result
from ..native_harness import subscription_file
from ..storage import EvalError
from .codex_host_client import CLIENT, MAX_PROMPT


def environment_config(container, init_shell=None, *, stack=None, remote=None, workspace=None):
    from .command_sandbox import apply_init_shell

    # Preserve the image's toolchain while keeping the shim out of the executor.
    script = f'export PATH="${{PATH#{PurePosixPath(CLIENT).parent}:}}"; exec codex exec-server --listen stdio'
    command = apply_init_shell(["/bin/sh", "-c", script], init_shell)
    args = ["exec", "-i", container, *command]
    program = "docker"
    if remote:
        from .codex_executor import executor
        program, args = stack.enter_context(executor(remote, [program, *args], workspace))
    return ('default = "container"\ninclude_local = false\n[[environments]]\n'
            'id = "container"\n' + f"program = {json.dumps(program)}\nargs = {json.dumps(args)}\n")


class HostCodex:
    def __init__(self, binary, home, workspace, model, log_path):
        self.binary = binary
        self.home = home
        self.workspace = workspace
        self.model = model
        self.log_path = log_path
        self.sessions = set()
        self.observations = []
        self.complete = True
        self.lock = Lock()
        self.state = Lock()
        self.process = None
        self.closed = False

    def command(self, value):
        if not isinstance(value, dict) or set(value) != {"prompt", "session", "ephemeral", "model"}:
            raise ValueError("Invalid Codex host request")
        if (not isinstance(value["prompt"], str) or len(value["prompt"].encode()) > MAX_PROMPT
                or value["model"] not in (None, self.model) or type(value["ephemeral"]) is not bool):
            raise ValueError("Invalid Codex host prompt or model")
        command = [self.binary, "exec", "--json", "--skip-git-repo-check", "--ignore-rules",
                   "--sandbox", "danger-full-access", "--model", self.model,
                   "-c", 'approval_policy="never"', "-c", 'model_provider="openai"',
                   "-c", 'web_search="disabled"', "-c", "mcp_servers={}"]
        if session := value["session"]:
            if (not isinstance(session, str) or str(UUID(session)) != session
                    or session not in self.sessions or value["ephemeral"]):
                raise ValueError("Unknown Codex session for this trial")
            command.extend(("resume", session))
        elif value["session"] is not None:
            raise ValueError("Invalid Codex session ID")
        elif value["ephemeral"]:
            command.append("--ephemeral")
        return [*command, "-"]

    def turn(self, value, send):
        with self.lock:
            argv = self.command(value)
            env = {key: val for key, val in os.environ.items() if key.upper() in {
                "PATH", "HOME", "LANG", "LC_ALL", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                "SSL_CERT_FILE", "SSL_CERT_DIR", "SYSTEMROOT", "TZ", "TEMP", "TMP", "USERPROFILE", "PATHEXT",
            }}
            env["CODEX_HOME"] = str(self.home)
            events = []
            with self.log_path.open("ab") as diagnostics:
                with self.state:
                    if self.closed:
                        raise OSError("Codex host broker has closed")
                    process = subprocess.Popen(argv, cwd=self.workspace, env=env, stdin=subprocess.PIPE,
                                               stdout=subprocess.PIPE, stderr=diagnostics, start_new_session=os.name != "nt")
                    self.process = process
                try:
                    with process:
                        try:
                            process.stdin.write(value["prompt"].encode())
                            process.stdin.close()
                            for line in process.stdout:
                                try:
                                    event = json.loads(line)
                                except ValueError:
                                    continue
                                if isinstance(event, dict):
                                    if event.get("type") in {"turn.started", "turn.completed", "turn.failed"}:
                                        events.append(event)
                                    if event.get("type") == "thread.started" and not value["ephemeral"]:
                                        self.sessions.add(event.get("thread_id"))
                                    send(line)
                        except OSError:
                            self.stop(process)
                            raise
                        return process.wait()
                finally:
                    result = codex(events, {"model": self.model, "billing": "subscription"})
                    self.observations.extend(result.observations)
                    self.complete &= result.complete and process.returncode == 0
                    with self.state:
                        self.process = None

    @staticmethod
    def stop(process):
        if process is not None and process.poll() is None:
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill.exe", "/T", "/F", "/PID", str(process.pid)],
                                   capture_output=True, timeout=10)
                else:
                    os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def close(self):
        with self.state:
            self.closed = True
            self.stop(self.process)
        with self.lock:
            return usage_result("native_cli", self.observations, complete=self.complete)


@contextmanager
def host_codex_broker(container, context, capture, *, init_shell=None, remote=None, remote_dir=None):
    binary = shutil.which("codex")
    auth = subscription_file("codex")
    if not binary or not auth or not context.model or context.model == "auto":
        raise EvalError("Install and sign in to host Codex and select a fixed model.")
    try:
        login = json.loads(auth.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EvalError("Host Codex login file is unavailable.") from exc
    if not isinstance(login, dict) or login.get("auth_mode") != "chatgpt" or not login.get("tokens"):
        raise EvalError("Host Codex is not signed in with ChatGPT.")

    limit = 6 * MAX_PROMPT + 1024

    def handle(line, write):
        try:
            if not line.endswith(b"\n"):
                raise ValueError("Incomplete Codex host request")
            code = engine.turn(json.loads(line), write)
            error = None
        except ValueError:
            code, error = 1, "Invalid or unsupported Codex host request"
        except OSError:
            code, error = 1, "Host Codex session ended before returning a result"
        try:
            reply = {"capeval_host_exit": code if code >= 0 else 1, "error": error}
            write(json.dumps(reply).encode() + b"\n")
        except OSError:
            pass

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(15)
            line = self.rfile.readline(limit)
            self.connection.settimeout(None)
            handle(line, self.wfile.write)

    with ExitStack() as stack:
        directory = stack.enter_context(tempfile.TemporaryDirectory(prefix="capeval-codex-", dir=None if remote else "/tmp"))
        root = Path(directory)
        home = root / "home"
        home.mkdir(mode=0o700)
        login_path = home / "auth.json"
        login_path.write_text(json.dumps(login), encoding="utf-8")
        login_path.chmod(0o600)
        # Dotted CLI keys cannot represent every Windows workspace path.
        project = json.dumps(str(context.workspace.resolve()), ensure_ascii=False)
        (home / "config.toml").write_text(f'[projects.{project}]\ntrust_level = "untrusted"\n', encoding="utf-8")
        config = environment_config(container, init_shell, stack=stack, remote=remote,
                                    workspace=context.workspace.resolve())
        (home / "environments.toml").write_text(config, encoding="utf-8")
        engine = HostCodex(binary, home, context.workspace.resolve(), context.model,
                           context.attempt_dir / "host-codex.stderr.log")

        def finish():
            usage = engine.close()
            if capture is not None:
                capture.update(usage)

        if remote:
            from .ssh_broker import remote_broker
            socket_path = stack.enter_context(remote_broker(remote, f"{remote_dir}/codex.sock", limit, handle))
            stack.callback(finish)
            yield socket_path
            return

        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True

        socket_path = root / "run.sock"
        with Server(str(socket_path), Handler) as server:
            socket_path.chmod(0o600)
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield socket_path
            finally:
                server.shutdown()
                finish()
                thread.join()
