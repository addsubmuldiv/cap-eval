"""Authenticated SSH channels for clients without OpenSSH control sockets."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import getpass
import io
import os
from pathlib import Path
from queue import Empty, Queue
import shlex
import socket
import subprocess
from threading import Lock, Thread
import time

from ..storage import EvalError


class ChannelProcess:
    def __init__(self, channel):
        self.channel = channel
        self.stdin = channel.makefile_stdin("wb")
        self.stdout = channel.makefile("rb")

    def poll(self):
        return self.channel.recv_exit_status() if self.channel.exit_status_ready() else None

    def terminate(self):
        self.channel.close()

    kill = terminate

    def wait(self, timeout=None):
        deadline = time.monotonic() + timeout if timeout is not None else None
        while not self.channel.exit_status_ready():
            if deadline is not None and time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired("SSH channel", timeout)
            time.sleep(0.02)
        return self.channel.recv_exit_status()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.channel.close()
        self.stdin.close()
        self.stdout.close()


class PasswordTransport:
    def __init__(self, client, *, channel_errors=()):
        self.client = client
        self.channel_errors = (EOFError, *channel_errors)
        self._forward_requests = Lock()
        self._forward_ports = {}

    @contextmanager
    def _protocol(self, action):
        try:
            yield
        except self.channel_errors as error:
            raise EvalError(f"SSH {action} failed: {error}") from error

    def spawn(self, argv, *, timeout=12):
        transport = self.client.get_transport()
        if not transport or not transport.is_active():
            raise EvalError("The authenticated SSH session was disconnected.")
        deadline = time.monotonic() + timeout
        with self._protocol("command channel"):
            channel = transport.open_session(timeout=min(12, timeout))
            try:
                request(lambda: channel.exec_command(shlex.join(argv)), max(0, deadline - time.monotonic()), channel.close)
            except BaseException:
                channel.close()
                raise
        return ChannelProcess(channel)

    def attach(self, argv, stdin, stdout, stderr, timeout):
        deadline = time.monotonic() + timeout
        with self._protocol("command I/O"), self.spawn(argv, timeout=timeout) as process:
            channel = process.channel
            channel.settimeout(timeout)
            errors = []

            def send():
                try:
                    if stdin is not None:
                        for chunk in iter(lambda: stdin.read(65_536), b""):
                            channel.sendall(chunk)
                    channel.shutdown_write()
                except (OSError, *self.channel_errors) as error:
                    errors.append(error)

            writer = Thread(target=send, daemon=True)
            writer.start()
            while True:
                if channel.recv_ready():
                    stdout.write(channel.recv(65_536))
                if channel.recv_stderr_ready():
                    stderr.write(channel.recv_stderr(65_536))
                if channel.exit_status_ready() and not channel.recv_ready() and not channel.recv_stderr_ready():
                    return channel.recv_exit_status()
                if errors:
                    raise EvalError("Failed to transmit data over the authenticated SSH session.") from errors[0]
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired("SSH channel", timeout)
                time.sleep(0.01)

    def run(self, argv, stdin, timeout):
        stdout, stderr = io.BytesIO(), io.BytesIO()
        code = self.attach(argv, io.BytesIO(stdin) if stdin is not None else None, stdout, stderr, timeout)
        return subprocess.CompletedProcess(argv, code, stdout.getvalue(), stderr.getvalue())

    def _forward_channel(self, channel, _origin, destination):
        from .sandbox_network import transfer

        local_port = self._forward_ports.get(destination[1])
        if local_port is None:
            channel.close()
            return

        def bridge():
            with channel:
                try:
                    with socket.create_connection(("127.0.0.1", local_port), timeout=10) as stream:
                        stream.settimeout(None)
                        transfer(channel, stream)
                except (EOFError, OSError):
                    pass

        Thread(target=bridge, daemon=True).start()

    @contextmanager
    def reverse(self, local_port):
        transport = self.client.get_transport()
        if not transport or not transport.is_active():
            raise EvalError("The authenticated SSH session was disconnected.")
        with self._forward_requests, self._protocol("relay forwarding"):
            bound = request(lambda: transport.request_port_forward("127.0.0.1", 0, handler=self._forward_channel),
                            12, transport.close)
            self._forward_ports[bound] = local_port

        try:
            yield bound
        finally:
            with self._forward_requests, self._protocol("relay cancellation"):
                self._forward_ports.pop(bound, None)
                if transport.is_active():
                    # Paramiko's cancel_port_forward clears the shared callback for every port.
                    cancelled = request(lambda: transport.global_request("cancel-tcpip-forward", ("127.0.0.1", bound)),
                                        12, transport.close)
                    if cancelled is None:
                        transport.close()
                        raise EvalError("The remote SSH server did not cancel the trial's relay.")


def request(operation, timeout, abort):
    results = Queue(maxsize=1)

    def invoke():
        try:
            results.put((operation(), None))
        except Exception as error:
            results.put((None, error))

    Thread(target=invoke, daemon=True).start()
    try:
        result, error = results.get(timeout=timeout)
    except Empty:
        abort()
        raise subprocess.TimeoutExpired("SSH request", timeout) from None
    if error is not None:
        raise error
    return result


@contextmanager
def proxy_socket(command):
    client, relay = socket.socketpair()
    with client, relay, subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as process:
        def from_child():
            try:
                for data in iter(lambda: process.stdout.read(65_536), b""):
                    relay.sendall(data)
            except (OSError, ValueError):
                pass
            finally:
                try:
                    relay.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        def to_child():
            try:
                for data in iter(lambda: relay.recv(65_536), b""):
                    while data:
                        data = data[process.stdin.write(data):]
            except (OSError, ValueError):
                pass
            finally:
                process.stdin.close()

        Thread(target=from_child, daemon=True).start()
        Thread(target=to_child, daemon=True).start()
        try:
            yield client
        finally:
            client.close()
            relay.close()
            if process.poll() is None:
                process.kill()


def resolved_ssh_options(host):
    result = subprocess.run(["ssh", *host.ssh_options(), "-G", host.target],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, check=False)
    if result.returncode:
        raise EvalError("OpenSSH could not resolve the configured host.")
    options = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition(" ")
        if key and value:
            options[key] = value.strip()
    return options


@contextmanager
def password_session(host, *, saved_password=None):
    try:
        import paramiko
    except ImportError as error:
        raise EvalError("Install cap-eval[ssh] to use password authentication without OpenSSH multiplexing.") from error

    options = resolved_ssh_options(host)
    hostname = options.get("hostname")
    username = options.get("user")
    if not hostname or not username:
        raise EvalError("The SSH profile must resolve a host name and user.")
    port = int(options.get("port", "22"))
    key_name = options.get("hostkeyalias") or hostname
    endpoint = f"[{key_name}]:{port}" if port != 22 else key_name
    client = paramiko.SSHClient()
    client.load_system_host_keys()
    extra_keys = os.environ.get("CAP_EVAL_SSH_KNOWN_HOSTS")
    if extra_keys:
        path = Path(extra_keys).expanduser()
        if not path.is_file():
            raise EvalError("CAP_EVAL_SSH_KNOWN_HOSTS must name an existing trusted known_hosts file.")
        client.load_host_keys(str(path))
    for field in ("userknownhostsfile", "globalknownhostsfile"):
        for name in shlex.split(options.get(field, ""), posix=False):
            file = Path(name.strip('"')).expanduser()
            if file.is_file():
                client.load_system_host_keys(str(file))
    if not client.get_host_keys().lookup(endpoint):
        # Load the same public host records into the queryable collection for a pre-prompt check.
        for field in ("userknownhostsfile", "globalknownhostsfile"):
            for name in shlex.split(options.get(field, ""), posix=False):
                file = Path(name.strip('"')).expanduser()
                if file.is_file():
                    client.load_host_keys(str(file))
    if not client.get_host_keys().lookup(endpoint):
        raise EvalError("The SSH host key is not in known_hosts. Verify it with OpenSSH before entering a password.")

    proxy = options.get("proxycommand")
    jump = options.get("proxyjump")
    command = None
    if proxy and proxy.lower() != "none":
        expanded = proxy.replace("%h", hostname).replace("%p", str(port)).replace("%r", username)
        # CreateProcess consumes the Windows command line directly, preserving quoted paths and backslashes.
        command = expanded if os.name == "nt" else shlex.split(expanded)
    elif jump and jump.lower() != "none":
        hops = jump.split(",")
        command = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes"]
        if len(hops) > 1:
            command.extend(("-J", ",".join(hops[:-1])))
        command.extend(("-W", f"[{hostname}]:{port}", "--", hops[-1]))
    with ExitStack() as stack:
        stack.callback(client.close)
        try:
            sock = None
            if command:
                sock = stack.enter_context(proxy_socket(command))
            elif key_name != hostname:
                sock = stack.enter_context(socket.create_connection((hostname, port), timeout=12))
            password = (getpass.getpass(f"SSH password for {username}@{hostname}: ")
                        if saved_password is None else saved_password)
            try:
                client.connect(hostname=key_name, port=port, username=username, password=password, sock=sock,
                               timeout=12, auth_timeout=12, banner_timeout=12, allow_agent=False, look_for_keys=False)
                client.get_transport().set_keepalive(20)
            finally:
                del password
        except (paramiko.SSHException, OSError) as error:
            raise EvalError("SSH password login or host-key verification failed.") from error
        yield PasswordTransport(client, channel_errors=(paramiko.SSHException,))
