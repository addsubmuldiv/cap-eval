"""Forward a private, one-request-per-connection Unix socket over SSH stdio."""

from contextlib import contextmanager
from threading import Thread

from .remote_docker import stop_process, wait_bridge


# No TCP listener or forwarded port on the shared Docker host. Both clients
# speak newline-delimited JSON. A blank line ends one response on the SSH pipe.
_LISTENER = r"""
import os, select, socket, sys
path, limit = sys.argv[1], int(sys.argv[2])
os.umask(0o077)
with socket.socket(socket.AF_UNIX) as server:
    server.bind(path)
    server.listen()
    print("READY", flush=True)
    while sys.stdin not in select.select([server, sys.stdin], [], [])[0]:
        with server.accept()[0] as client:
            client.settimeout(15)
            try:
                with client.makefile("rb") as stream:
                    line = stream.readline(limit + 1)
            except OSError:
                continue
            if not line.endswith(b"\n") or len(line) > limit:
                continue
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
            connected = True
            for reply in sys.stdin.buffer:
                if reply == b"\n":
                    break
                if connected:
                    try:
                        client.sendall(reply)
                    except OSError:
                        connected = False
            else:
                break
"""


@contextmanager
def remote_broker(remote, path, limit, handle):
    with remote.spawn(["python3", "-I", "-u", "-c", _LISTENER, path, str(limit)], keep_stdin=True) as bridge:
        def serve():
            try:
                while line := bridge.stdout.readline(limit + 1):
                    handle(line, bridge.stdin.write)
                    bridge.stdin.write(b"\n")
                    bridge.stdin.flush()
            finally:
                bridge.stdin.close()

        thread = Thread(target=serve, daemon=True)
        try:
            wait_bridge(bridge)
            thread.start()
            yield path
        finally:
            stop_process(bridge)
            if thread.ident is not None:
                thread.join()
