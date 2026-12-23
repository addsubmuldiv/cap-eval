"""Connect a local Codex environments.toml stdio process to a fixed SSH exec-server."""

from contextlib import contextmanager
import json
import os
import secrets
import socket
import socketserver
import sys
from threading import Thread


def copy_to_socket(reader, sock):
    try:
        while data := reader(65536):
            sock.sendall(data)
    except OSError:
        pass
    finally:
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def workspace_request(line, root):
    """Translate exec-server URI fields only, never shell code or file contents."""
    request = json.loads(line)
    params = request.get("params")
    if not isinstance(params, dict):
        return line

    def translate(value):
        if isinstance(value, str) and (value == root or value.startswith(root + "/")):
            return "file:///workspace" + value[len(root):]
        return value

    for key in ("cwd", "path", "source", "destination"):
        if key in params:
            params[key] = translate(params[key])
    if isinstance(params.get("paths"), list):
        params["paths"] = [translate(p) for p in params["paths"]]
    return json.dumps(request, separators=(",", ":")).encode() + b"\n"


@contextmanager
def executor(remote, argv, workspace):
    token = secrets.token_hex(32).encode()

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(5)
            if not secrets.compare_digest(self.rfile.readline(66), token + b"\n"):
                return
            self.connection.settimeout(None)
            with remote.spawn(argv, keep_stdin=True) as process:
                # Paramiko's file.read(n) waits for n bytes, blocking interactive RPC.
                read = process.channel.recv if hasattr(process, "channel") else process.stdout.read1
                output = Thread(target=copy_to_socket, args=(read, self.connection), daemon=True)
                output.start()
                try:
                    while chunk := self.rfile.read1(65536):
                        process.stdin.write(chunk)
                        process.stdin.flush()
                finally:
                    process.stdin.close()
                    output.join(timeout=5)
                    if process.poll() is None:
                        process.terminate()

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = True
        thread = Thread(target=server.serve_forever, args=(0.1,), daemon=True)
        thread.start()
        try:
            yield sys.executable, ["-I", "-u", os.path.abspath(__file__), str(server.server_address[1]),
                                   token.decode(), workspace.as_uri()]
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    root = sys.argv[3]
    with socket.create_connection(("127.0.0.1", int(sys.argv[1]))) as connection:
        connection.sendall(sys.argv[2].encode() + b"\n")

        def requests(_size):
            line = sys.stdin.buffer.readline()
            return workspace_request(line, root) if line else b""

        Thread(target=copy_to_socket, args=(requests, connection), daemon=True).start()
        while data := connection.recv(65536):
            sys.stdout.buffer.write(data)
