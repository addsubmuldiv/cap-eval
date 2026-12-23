import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from cap_eval.sandbox.worker_ssh import SavedWorkerSSH


@pytest.fixture
def worker(monkeypatch, tmp_path):
    opened = []

    @contextmanager
    def spawn(argv, *, timeout):
        child = subprocess.Popen([sys.executable, *argv[1:]], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        opened.append(child)
        try:
            yield child
        finally:
            child.stdin.close()
            child.wait(timeout=5)
            child.stdout.close()

    transport = SavedWorkerSSH({"ssh": "ssh://user@worker:22", "ssh_credential_ref": "a" * 32})
    transport.path = tmp_path / "worker"
    transport.path.write_text("test", encoding="utf-8")

    @contextmanager
    def connect(host, *, saved_password):
        client = SimpleNamespace(active=True)
        client.get_transport = lambda: client
        client.is_active = lambda: client.active
        try:
            yield SimpleNamespace(client=client, spawn=spawn)
        finally:
            client.active = False

    monkeypatch.setattr("cap_eval.sandbox.worker_ssh.password_session", connect)
    with transport:
        yield transport, opened


def test_reuse_binary_stream_and_isolate_commands(worker):
    transport, opened = worker
    argv = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()); "
            "sys.stderr.write(sys.argv[1]); sys.exit(7)", "two words; $HOME"]
    data = bytes(range(256)) * 512
    with ThreadPoolExecutor(3) as pool:
        rows = list(pool.map(lambda i: transport.run(argv, data + bytes([i]), 10), range(3)))
    assert len(opened) == 1
    for i, row in enumerate(rows):
        assert row.returncode == 7
        assert row.stdout == data + bytes([i])
        assert row.stderr == b"two words; $HOME"
    assert transport.run([sys.executable, "-c", "pass"], None, 5).stdout == b""


def test_broken_channel_does_not_replay_command(worker):
    transport, opened = worker
    with pytest.raises(subprocess.TimeoutExpired):
        transport.run([sys.executable, "-c", "import time; time.sleep(0.5)"], None, 0.1)
    assert len(opened) == 1
    session = transport.session
    assert transport.run([sys.executable, "-c", "pass"], None, 5).returncode == 0
    assert len(opened) == 2
    assert transport.session is session


def test_disconnected_worker_replaces_session_and_channel(worker):
    transport, opened = worker
    argv = [sys.executable, "-c", "pass"]
    transport.run(argv, None, 5)
    previous = transport.session
    previous.client.active = False
    assert transport.run(argv, None, 5).returncode == 0
    assert transport.session is not previous
    assert len(opened) == 2
    assert opened[0].poll() is not None
