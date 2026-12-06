"""Give a network-disabled Linux container a single model service over a Unix socket."""

from contextlib import contextmanager
import http.client
import os
from pathlib import Path
import re
import select
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
from urllib.parse import urlsplit


CODEX_HOSTS = ("api.openai.com", "auth.openai.com", "chatgpt.com")
SOCKET = "/run/capeval-model.sock"
SCRIPT = "/opt/capeval/model_network.py"


def fixed_codex_relay(argv, endpoint):
    # The host meter observes HTTP Responses. Isolated Codex must not upgrade to a WebSocket.
    provider = (f"{{name='CapEval',base_url='{endpoint}',env_key='OPENAI_API_KEY',"
                "wire_api='responses',supports_websockets=false,request_max_retries=0,stream_max_retries=0}")
    return [argv[0], "-c", "model_provider='capeval'", "-c", f"model_providers.capeval={provider}", *argv[1:]]


def native_stdin_cli(argv):
    executable = Path(argv[0]).name if argv else ""
    if executable == "claude" or (executable == "codex" and any(word in ("exec", "e") for word in argv[1:])):
        return executable
    return None


def fixed_cli_argv(argv):
    """Apply the offline-search rules for the separate review phase."""
    args = list(argv)
    executable = native_stdin_cli(args)
    if executable == "codex":
        for index, arg in enumerate(args[1:], 1):
            if arg == "--":
                break
            if arg == "--search" or arg.startswith("--search="):
                raise ValueError("The fixed Codex launch requires web_search disabled")
            option, sep, value = arg.partition("=")
            if option in ("--config", "-c", "--enable"):
                value = value if sep else (args[index + 1] if index + 1 < len(args) else "")
            elif arg.startswith("-c") and not arg.startswith("--"):
                value = arg[2:]
            else:
                continue
            if re.search(r"web[_-]search", value, re.IGNORECASE):
                setting = re.sub(r"""[\s"']""", "", value)
                if setting != "web_search=disabled":
                    raise ValueError("The fixed Codex launch requires web_search disabled")
        return [args[0], "-c", 'web_search="disabled"', *args[1:]], "disabled-by-codex-cli"
    if executable == "claude":
        denied = "WebSearch,WebFetch"
        fixed = [args[0], "--disallowedTools=" + denied]
        # Commander accepts both spellings and uses the last occurrence of the option.
        # Keep any additional user restrictions while ensuring every occurrence includes both tools.
        options = iter(enumerate(args[1:], 1))
        for index, arg in options:
            if arg == "--":
                fixed.extend(args[index:])
                break
            option, sep, value = arg.partition("=")
            if option in ("--disallowedTools", "--disallowed-tools"):
                if sep:
                    fixed.append(option + "=" + denied + ("," + value if value else ""))
                else:
                    _, value = next(options, (None, ""))
                    if value.startswith("-"):
                        raise ValueError("Claude tool denial must be followed by a list of rules.")
                    fixed.extend((option, denied + ("," + value if value else "")))
            else:
                fixed.append(arg)
        return fixed, "disabled-by-claude-cli"
    return args, "unverified-custom-command"


def transfer(left, right):
    peers = {left: right, right: left}
    while peers:
        # The caller owns the phase deadline. Long model responses may deliver no bytes for minutes.
        readable, _, _ = select.select(list(peers), [], [])
        for source in readable:
            chunk = source.recv(65536)
            if chunk:
                peers[source].sendall(chunk)
            else:
                peers.pop(source).shutdown(socket.SHUT_WR)


def codex_connection(client, upstream):
    # A CONNECT tunnel has no request body. Do not forward the client's headers or credentials.
    with client.makefile("rb", buffering=0) as stream:
        line = stream.readline(4097)
        size = len(line)
        while size <= 16384:
            header = stream.readline(4097)
            if header == b"\r\n":
                break
            if not header:
                raise OSError("Incomplete CONNECT headers")
            size += len(header)
        else:
            raise OSError("CONNECT headers too long")
    fields = line.split()
    targets = {(host + ":443").encode(): host for host in CODEX_HOSTS}
    if len(fields) != 3 or fields[0] != b"CONNECT" or fields[1].lower() not in targets:
        client.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
        return None
    host = targets[fields[1].lower()]
    if upstream:
        proxy = urlsplit(upstream)
        if proxy.scheme != "http" or not proxy.hostname or proxy.username or proxy.password:
            raise OSError("CAP_EVAL_HTTPS_PROXY must be an HTTP proxy URL without credentials")
        connection = http.client.HTTPConnection(proxy.hostname, proxy.port or 80, timeout=15)
        connection.set_tunnel(host, 443)
        connection.connect()
        remote = connection.sock
    else:
        remote = socket.create_connection((host, 443), timeout=15)
    client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
    return remote


@contextmanager
def model_socket(*, relay_port=None):
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            try:
                self.request.settimeout(20)
                remote = (socket.create_connection(("127.0.0.1", relay_port), timeout=15) if relay_port else
                          codex_connection(self.request, os.environ.get("CAP_EVAL_HTTPS_PROXY")))
                if remote is not None:
                    with remote:
                        remote.settimeout(None)
                        self.request.settimeout(None)
                        transfer(self.request, remote)
            except OSError:
                return

    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

    # Per-trial TMPDIR can exceed the Linux Unix-domain socket path limit.
    with tempfile.TemporaryDirectory(prefix="capeval-net-", dir="/tmp") as directory:
        path = Path(directory) / "model.sock"
        with Server(str(path), Handler) as server:
            os.chmod(path, 0o600)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield path
            finally:
                server.shutdown()
                thread.join()


def launch(mode, argv):
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as remote:
                    remote.connect(SOCKET)
                    transfer(self.request, remote)
            except OSError:
                return

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = True
        endpoint = f"http://127.0.0.1:{server.server_address[1]}"
        env = dict(os.environ)
        for variable in ("CODEX_HOME", "CLAUDE_CONFIG_DIR"):
            if directory := env.get(variable):
                Path(directory).mkdir(mode=0o700, parents=True, exist_ok=True)
        if mode in ("relay", "anthropic-relay"):
            env["ANTHROPIC_BASE_URL"] = endpoint
        elif mode == "openai-relay":
            env["OPENAI_BASE_URL"] = endpoint + "/v1"
            if env.pop("CAP_EVAL_CODEX_HTTP_RELAY", "") == "1":
                argv = fixed_codex_relay(argv, env["OPENAI_BASE_URL"])
        elif mode == "gemini-relay":
            env["GOOGLE_GEMINI_BASE_URL"] = env["GEMINI_BASE_URL"] = endpoint
        elif mode == "codex":
            for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
                env[name] = env[name.lower()] = endpoint
            env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1,::1"
        else:
            raise ValueError("Unknown model network mode")
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            return subprocess.run(argv, env=env, check=False).returncode
        finally:
            server.shutdown()
            thread.join()


def serve_bridge(socket_path, relay_port=None):
    """Serve a Unix socket on a host bridging to a local loopback relay port or codex allowlist."""
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            try:
                self.request.settimeout(20)
                remote = (socket.create_connection(("127.0.0.1", relay_port), timeout=15) if relay_port else
                          codex_connection(self.request, os.environ.get("CAP_EVAL_HTTPS_PROXY")))
                if remote is not None:
                    with remote:
                        remote.settimeout(None)
                        self.request.settimeout(None)
                        transfer(self.request, remote)
            except OSError:
                return

    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

    path = Path(socket_path)
    path.unlink(missing_ok=True)
    with Server(str(path), Handler) as server:
        def close_on_disconnect():
            try:
                stream = sys.stdin.buffer
                while stream.read(1):
                    pass
            finally:
                server.shutdown()

        os.chmod(path, 0o600)
        threading.Thread(target=close_on_disconnect, daemon=True).start()
        print("READY", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    if sys.argv[1] == "fixed-cli":
        command, _ = fixed_cli_argv(sys.argv[2:])
        os.execvp(command[0], command)
    if sys.argv[1] == "bridge":
        target = None if sys.argv[3] == "codex" else int(sys.argv[3])
        serve_bridge(sys.argv[2], relay_port=target)
        sys.exit(0)
    sys.exit(launch(sys.argv[1], sys.argv[2:]))
