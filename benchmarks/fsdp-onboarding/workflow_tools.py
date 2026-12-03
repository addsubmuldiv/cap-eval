"""Run the workflow's Codex and training tools in separate containers."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import threading
from uuid import uuid4


TOOL_DIR = "/opt/capeval-tools"
SOCKET = TOOL_DIR + "/tools.sock"
MAX_CALL = 128 * 1024


def call(mode, argv):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as sock:
        sock.connect(SOCKET)
        request = json.dumps([mode, os.getcwd(), argv]).encode()
        if len(request) > MAX_CALL:
            raise ValueError("Workflow tool arguments exceed the packet limit")
        socket.send_fds(sock, [request], [0, 1, 2])
        return int(sock.recv(16) or b"70")


def serve_call(peer, spec, builders):
    with peer:
        fds = []
        try:
            request, fds, flags, _ = socket.recv_fds(peer, MAX_CALL, 3)
            if len(fds) != 3 or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
                raise ValueError("Incomplete workflow tool call")
            mode, cwd, args = json.loads(request)
            work = Path(spec["work"]).resolve(strict=True)
            path = Path(cwd).resolve(strict=True)
            if not path.is_relative_to(work) or not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                raise ValueError("Invalid workflow working directory or arguments")
            name = "capeval-fsdp-" + uuid4().hex
            command = builders[mode]({**spec, "cwd": str(path)}, args, name=name)
            with subprocess.Popen(command, stdin=fds[0], stdout=fds[1], stderr=fds[2]) as process:
                while process.poll() is None:
                    # Closing the calling tool (including cancellation) stops its container.
                    if select.select([peer], [], [], 0.2)[0]:
                        try:
                            subprocess.run([spec["docker"], "rm", "-f", name], capture_output=True, timeout=10)
                        finally:
                            process.kill()
                        return
                status = 70 if process.returncode == 125 else process.returncode
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
            print(f"Workflow sandbox tool: {exc}", file=sys.stderr)
            status = 70
        finally:
            for fd in fds:
                os.close(fd)
        try:
            peer.sendall(str(status).encode())
        except OSError:
            pass


@contextmanager
def tool_service(spec, builders):
    # The host socket must fit even when the trial has a deeply nested TMPDIR.
    with tempfile.TemporaryDirectory(prefix="capeval-tools-", dir="/tmp") as directory:
        root = Path(directory)
        for mode in builders:
            script = root / mode
            script.write_text(f'#!/bin/sh\nexec /usr/bin/python3 {TOOL_DIR}/client.py {mode} "$@"\n')
            script.chmod(0o700)
        (root / "client.py").write_bytes(Path(__file__).read_bytes())
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
            listener.bind(str(root / "tools.sock"))
            listener.listen(16)
            listener.settimeout(0.2)
            stop = threading.Event()
            workers = []

            def accept():
                while not stop.is_set():
                    try:
                        peer, _ = listener.accept()
                    except TimeoutError:
                        continue
                    worker = threading.Thread(target=serve_call, args=(peer, spec, builders), daemon=True)
                    workers.append(worker)
                    worker.start()

            thread = threading.Thread(target=accept, daemon=True)
            thread.start()
            try:
                yield root
            finally:
                stop.set()
                thread.join()
                for worker in workers:
                    worker.join(timeout=2)


if __name__ == "__main__":
    sys.exit(call(sys.argv[1], sys.argv[2:]))
