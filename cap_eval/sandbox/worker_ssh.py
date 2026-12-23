"""Local password storage and scoped SSH sessions for training workers."""

from contextlib import ExitStack
from dataclasses import replace
import json
import subprocess
from threading import Lock, RLock
import time

from ..storage import EvalError, json_digest, secrets_directory, write_text
from .remote_docker import parse_remote_host
from .ssh_password import password_session, request


# Training hosts already require Python 3. Keep one process on the authenticated
# channel. Each command still gets its own argv, stdin, environment and cwd.
COMMAND_LOOP = r"""
import json, subprocess, sys
reader, writer = sys.stdin.buffer, sys.stdout.buffer
for line in reader:
    argv, size, timeout = json.loads(line)
    data = reader.read(size)
    if len(data) != size:
        break
    try:
        result = subprocess.run(argv, input=data, capture_output=True, timeout=timeout)
        code, out, err = result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        code, out, err = None, b"", b""
    except OSError as error:
        code, out, err = 127, b"", str(error).encode()
    writer.write(("%s\n" % json.dumps([code, len(out), len(err)])).encode())
    writer.write(out)
    writer.write(err)
    writer.flush()
"""


def exchange(process, argv, data, timeout):
    header = json.dumps([argv, len(data), timeout]).encode() + b"\n"
    process.stdin.write(header)
    if data:
        process.stdin.write(data)
    process.stdin.flush()
    line = process.stdout.readline(256)
    if not line.endswith(b"\n"):
        raise EvalError("SSH worker closed the command channel before replying.")
    try:
        code, out_size, err_size = json.loads(line)
        if code is not None and type(code) is not int:
            raise ValueError
        if any(type(size) is not int or size < 0 for size in (out_size, err_size)):
            raise ValueError
    except (ValueError, TypeError) as error:
        raise EvalError("Invalid SSH worker response.") from error
    if code is None:
        raise subprocess.TimeoutExpired(argv, timeout)
    out = process.stdout.read(out_size)
    err = process.stdout.read(err_size)
    if len(out) != out_size or len(err) != err_size:
        raise EvalError("Incomplete SSH worker response.")
    return subprocess.CompletedProcess(argv, code, out, err)


def password_path(ssh, reference):
    return secrets_directory() / "ssh-workers" / json_digest([ssh, reference])


def save_worker_password(ssh, reference, password):
    if not isinstance(password, str) or not 0 < len(password) <= 1024 or "\0" in password:
        raise EvalError("请输入有效的 SSH 密码。")
    path = password_path(ssh, reference)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    write_text(path, password)
    return path


class SavedWorkerSSH:
    def __init__(self, node):
        self.address = node["ssh"]
        reference = node.get("ssh_credential_ref")
        self.path = password_path(self.address, reference) if reference else None
        self.host = parse_remote_host(self.address, user_config=True)
        self.lock = RLock()
        self.commands = Lock()
        self.channel = ExitStack()
        self.process = None
        self.stack = ExitStack()
        self.session = None

    def __enter__(self):
        return replace(self.host, transport=self)

    def __exit__(self, *_args):
        with self.lock:
            self.channel.close()
            self.stack.close()
            self.session = self.process = None

    def current(self):
        if self.path is None:
            return self.host
        with self.lock:
            client = self.session.client.get_transport() if self.session is not None else None
            if client is None or not client.is_active():
                self.channel.close()
                self.stack.close()
                self.process = None
                try:
                    with self.path.open(encoding="utf-8", newline="") as stream:
                        password = stream.read(1025)
                except (OSError, UnicodeError):
                    raise EvalError(f"请在管理 Profile 中为 {self.address} 保存 SSH 密码。") from None
                if not 0 < len(password) <= 1024:
                    raise EvalError(f"请在管理 Profile 中为 {self.address} 保存 SSH 密码。")
                try:
                    self.session = self.stack.enter_context(password_session(self.host, saved_password=password))
                finally:
                    del password
            return self.session

    def run(self, argv, stdin, timeout):
        deadline = time.monotonic() + timeout
        if not self.commands.acquire(timeout=timeout):
            raise subprocess.TimeoutExpired(argv, timeout)
        try:
            with self.lock:
                session = self.current()
                if self.process is None or self.process.poll() is not None:
                    self.channel.close()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(argv, timeout)
                    command = ["python3", "-I", "-u", "-c", COMMAND_LOOP]
                    opened = (session.spawn(command, keep_stdin=True) if self.path is None
                              else session.spawn(command, timeout=remaining))
                    self.process = self.channel.enter_context(opened)
                process = self.process
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, timeout)
            try:
                return request(lambda: exchange(process, argv, stdin or b"", remaining),
                               remaining, process.terminate)
            except BaseException:
                # Never replay a command whose outcome is uncertain.
                with self.lock:
                    self.process = None
                    self.channel.close()
                raise
        finally:
            self.commands.release()

    def spawn(self, *args, **kwargs):
        if self.path is None:
            return self.host.spawn(*args, keep_stdin=True, **kwargs)
        return self.current().spawn(*args, **kwargs)

    def attach(self, argv, stdin, stdout, stderr, timeout):
        if self.path is None:
            return subprocess.run(self.host.ssh_argv(argv), stdin=stdin or subprocess.DEVNULL,
                                  stdout=stdout, stderr=stderr, timeout=timeout).returncode
        return self.current().attach(argv, stdin, stdout, stderr, timeout)

    def reverse(self, port):
        if self.path is None:
            from .remote_docker import reverse_relay
            return reverse_relay(self.host, port)
        return self.current().reverse(port)
