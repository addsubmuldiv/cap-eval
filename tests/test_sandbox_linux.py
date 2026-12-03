"""Exercise the same Unix sockets and file-descriptor exchange used on the A2 host."""

from pathlib import Path
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from cap_eval.sandbox import sandbox_network


@unittest.skipUnless(sys.platform == "linux", "requires Linux Unix-domain sockets")
class SandboxTransportTests(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory())) / ("trial-" * 24)
        temp.mkdir()
        self.enterContext(patch.object(tempfile, "tempdir", str(temp)))

    def test_fixed_model_relay_round_trip(self):
        class Echo(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.sendall(self.request.recv(32).upper())

        with socketserver.TCPServer(("127.0.0.1", 0), Echo) as upstream:
            server = threading.Thread(target=upstream.handle_request, daemon=True)
            server.start()
            with sandbox_network.model_socket(relay_port=upstream.server_address[1]) as endpoint:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(5)
                    client.connect(str(endpoint))
                    client.sendall(b"round trip")
                    self.assertEqual(client.recv(32), b"ROUND TRIP")
            server.join(timeout=2)
            self.assertFalse(endpoint.exists())

    def test_codex_only_reaches_configured_hosts(self):
        with sandbox_network.model_socket() as endpoint, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(5)
            client.connect(str(endpoint))
            client.sendall(b"CONNECT unlisted.example:443 HTTP/1.1\r\n\r\n")
            self.assertIn(b"403", client.recv(256))

    def test_workflow_tool_preserves_streams_and_exit_status(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmarks/fsdp-onboarding"))
        try:
            import workflow_tools
        finally:
            sys.path.pop(0)
        with tempfile.TemporaryDirectory() as work:
            def command(spec, args, *, name):
                self.assertEqual(spec["cwd"], work)
                self.assertEqual(args, ["smoke"])
                return [sys.executable, "-c", "import sys; print(input()); print('audit', file=sys.stderr); sys.exit(3)"]

            with workflow_tools.tool_service({"work": work}, {"train": command}) as root:
                script = ("import sys; sys.path.insert(0, sys.argv[1]); import client; "
                          "client.SOCKET=sys.argv[2]; sys.exit(client.call('train', ['smoke']))")
                proc = subprocess.run([sys.executable, "-B", "-c", script, str(root), str(root / "tools.sock")],
                                      cwd=work, input="payload\n", text=True, capture_output=True, timeout=8)
                self.assertEqual((proc.returncode, proc.stdout.strip(), proc.stderr.strip()), (3, "payload", "audit"))
