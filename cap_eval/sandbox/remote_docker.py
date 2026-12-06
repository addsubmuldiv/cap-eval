"""SSH transport for running isolated Docker sandbox phases on a remote Linux host."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
import hashlib
import io
import logging
import os
from pathlib import Path, PurePosixPath
from queue import Empty, Queue
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
from threading import Thread
from urllib.parse import urlsplit

from ..storage import EvalError


LOGGER = logging.getLogger(__name__)
USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,252}$")
POSIX_PATH_RE = re.compile(r"^/[A-Za-z0-9._/@:+-]+$")
LEGACY_WORK_ROOT = "/tmp/cap-eval-remote"


@dataclass(frozen=True)
class RemoteHost:
    target: str
    port: int = 22
    work_root: str | None = None
    relay_port: int = 17897
    user_config: bool = False
    port_from_config: bool = False
    control_path: str | None = None
    dynamic_relay: bool = False
    transport: object | None = field(default=None, repr=False, compare=False)

    @property
    def host_digest(self) -> str:
        return hashlib.sha256(f"{self.target}:{self.port}".encode("utf-8")).hexdigest()

    def ssh_options(self) -> list[str]:
        options = [] if self.user_config else ["-F", "none"]
        options += [
            "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "UpdateHostKeys=no", "-o", "ConnectTimeout=12",
            "-o", "ServerAliveInterval=20", "-o", "ServerAliveCountMax=2",
        ]
        if not self.port_from_config:
            options += ["-p", str(self.port)]
        if self.control_path:
            options += ["-S", self.control_path]
        return options

    @contextmanager
    def session(self, *, interactive=False):
        """Reuse an authenticated OpenSSH master when the installed client supports it."""
        if self.control_path:
            yield self
            return
        if os.name == "nt":
            login = self.run(["true"], timeout=12, check=False)
            if login.returncode == 0:
                yield self
                return
            if not interactive:
                raise EvalError("SSH noninteractive login failed. Check credentials, or run from a terminal for password login.")
            from .ssh_password import password_session
            with password_session(self) as authenticated:
                yield replace(self, transport=authenticated)
            return
        with tempfile.TemporaryDirectory(prefix="ce-ssh-") as temp:
            connected = replace(self, control_path=str(Path(temp) / "s"))
            options = connected.ssh_options()
            if interactive:
                options[options.index("BatchMode=yes")] = "BatchMode=no"
            proc = subprocess.run(["ssh", *options, "-o", "ClearAllForwardings=yes", "-M", "-N", "-f", self.target],
                                  stdin=None if interactive else subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=None if interactive else subprocess.PIPE,
                                  timeout=60 if interactive else 18, check=False)
            if proc.returncode:
                # Key-based clients can still open independent channels when multiplexing is unavailable.
                check = self.run(["true"], timeout=12, check=False)
                if check.returncode:
                    if not interactive:
                        raise EvalError("SSH login failed. Confirm the host key and credentials.")
                    from .ssh_password import password_session
                    with password_session(self) as authenticated:
                        yield replace(self, transport=authenticated)
                    return
                yield self
                return
            try:
                probe = connected.run(["true"], timeout=12, check=False)
                if probe.returncode:
                    raise EvalError("SSH established a control socket but could not open a command channel.")
                yield connected
            finally:
                subprocess.run(["ssh", *connected.ssh_options(), "-O", "exit", self.target],
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=False)

    def ssh_argv(self, remote_argv: list[str], *, extra_ssh: list[str] | None = None) -> list[str]:
        return ["ssh", *self.ssh_options(), *(extra_ssh or []), self.target, shlex.join(remote_argv)]

    def run(
        self, remote_argv: list[str], *, timeout: int | float = 30,
        input_bytes: bytes | None = None, check: bool = True,
    ) -> subprocess.CompletedProcess:
        if self.transport:
            proc = self.transport.run(remote_argv, input_bytes, timeout)
        else:
            proc = subprocess.run(
                self.ssh_argv(remote_argv), input=input_bytes, capture_output=True,
                timeout=timeout, check=False,
            )
        if check and proc.returncode != 0:
            detail = proc.stderr.decode("utf-8", errors="replace").strip()[:2000]
            raise EvalError(f"Remote command {remote_argv[0]} failed: {detail}")
        return proc

    def spawn(self, argv, *, keep_stdin=False):
        if self.transport:
            return self.transport.spawn(argv)
        stdin = subprocess.PIPE if keep_stdin else subprocess.DEVNULL
        return subprocess.Popen(self.ssh_argv(argv), stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def docker(self, args: list[str], *, timeout: int | float = 30) -> str:
        proc = self.run(["docker", *args], timeout=timeout, check=False)
        if proc.returncode != 0:
            detail = proc.stderr.decode("utf-8", errors="replace").strip()[:2000]
            raise EvalError(f"Remote Docker {args[0]} failed: {detail}")
        return proc.stdout.decode("utf-8", errors="replace").strip()

    def remote_ids(self) -> tuple[int, int]:
        out = self.run(["id", "-u", "-g"], timeout=15, check=False)
        if out.returncode == 0:
            parts = out.stdout.decode("utf-8", errors="replace").split()
            if len(parts) == 2 and all(p.isdecimal() for p in parts):
                return int(parts[0]), int(parts[1])
        uid_out = self.run(["id", "-u"], timeout=15).stdout.decode("utf-8", errors="replace").strip()
        gid_out = self.run(["id", "-g"], timeout=15).stdout.decode("utf-8", errors="replace").strip()
        if not uid_out.isdecimal() or not gid_out.isdecimal():
            raise EvalError("Could not determine remote user IDs")
        return int(uid_out), int(gid_out)

    def device_gids(self, devices: list[str]) -> list[int]:
        if not devices:
            return []
        out = self.run(["stat", "-c", "%g", *devices], timeout=15).stdout.decode("utf-8", errors="replace").split()
        if len(out) != len(devices) or not all(item.isdecimal() for item in out):
            raise EvalError("Could not resolve remote device group IDs")
        return list(dict.fromkeys(int(item) for item in out))

    def work_directory(self, *, create: bool = False) -> str:
        if self.work_root is not None:
            return self.work_root
        uid, _ = self.remote_ids()
        path = f"{LEGACY_WORK_ROOT}-{uid}"
        if create:
            script = (
                'p=$1; mkdir -m 700 -- "$p" 2>/dev/null || true; '
                'if [ -L "$p" ] || [ ! -d "$p" ] || [ "$(stat -c %u:%a -- "$p")" != "$2:700" ]; then '
                'echo "Expected a private work directory owned by the SSH user at $p" >&2; exit 1; fi'
            )
            self.run(["sh", "-c", script, "capeval", path, str(uid)], timeout=15)
        return path

    def upload_path(self, local_path: Path, remote_dir: str, *, arcname: str | None = None) -> None:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            if local_path.is_dir() and arcname is None:
                for entry in sorted(local_path.iterdir()):
                    archive.add(entry, arcname=entry.name)
            else:
                archive.add(local_path, arcname=arcname or local_path.name)
        self.run(["mkdir", "-p", remote_dir], timeout=20)
        self.run(["tar", "-xf", "-", "-C", remote_dir], input_bytes=buffer.getvalue(), timeout=120)

    def write_text(self, remote_path: str, content: str, *, mode: str = "600") -> None:
        parent = str(PurePosixPath(remote_path).parent)
        self.run(["mkdir", "-p", parent], timeout=20)
        cmd = f"umask 077 && cat > {shlex.quote(remote_path)} && chmod {shlex.quote(mode)} {shlex.quote(remote_path)}"
        self.run(["sh", "-c", cmd], input_bytes=content.encode("utf-8"), timeout=30)

    def download_dir(self, remote_dir: str, local_dir: Path) -> None:
        proc = self.run(["tar", "-cf", "-", "-C", remote_dir, "."], timeout=120)
        local_dir.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=f".{local_dir.name}.download-", dir=local_dir.parent) as temporary:
            staging = Path(temporary) / "download"
            staging.mkdir(mode=0o700)
            with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:*") as archive:
                for member in archive.getmembers():
                    clean = PurePosixPath(member.name)
                    if clean.is_absolute() or ".." in clean.parts:
                        raise EvalError(f"Unsafe path in remote archive: {member.name}")
                    if member.issym() or member.islnk() or not (member.isdir() or member.isfile()):
                        continue
                    destination = (staging / Path(*clean.parts)).resolve()
                    if not destination.is_relative_to(staging.resolve()):
                        raise EvalError(f"Escaping path in remote archive: {member.name}")
                    if member.isdir():
                        destination.mkdir(parents=True, exist_ok=True)
                    else:
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        stream = archive.extractfile(member)
                        if stream is not None:
                            with stream, destination.open("wb") as output:
                                shutil.copyfileobj(stream, output)
            backup = None
            if local_dir.exists():
                backup = Path(temporary + ".previous")
                local_dir.replace(backup)
            try:
                staging.replace(local_dir)
            except OSError:
                if backup is not None:
                    try:
                        backup.replace(local_dir)
                    except OSError as error:
                        raise EvalError(f"Could not restore the previous workspace. It is available at {backup}.") from error
                raise
            if backup is not None:
                shutil.rmtree(backup, ignore_errors=True)

    def download_file(self, remote_path: str, local_path: Path, *, max_bytes: int) -> bool:
        script = (
            f"p={shlex.quote(remote_path)}; "
            f"[ -f \"$p\" ] && [ ! -L \"$p\" ] || exit 3; "
            f"sz=$(wc -c < \"$p\"); [ \"$sz\" -le {int(max_bytes)} ] || exit 4; "
            f"cat \"$p\""
        )
        proc = self.run(["sh", "-c", script], timeout=30, check=False)
        if proc.returncode == 3:
            return False
        if proc.returncode == 4:
            raise EvalError(f"Remote phase output exceeds size limit: {PurePosixPath(remote_path).name}")
        if proc.returncode != 0:
            detail = proc.stderr.decode("utf-8", errors="replace").strip()[:2000]
            raise EvalError(f"Failed to download remote output {PurePosixPath(remote_path).name}: {detail}")
        if len(proc.stdout) > max_bytes:
            raise EvalError(f"Remote phase output exceeds size limit: {PurePosixPath(remote_path).name}")
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(proc.stdout)
        return True

    def check_mounts(self, mounts):
        script = (
            "from os.path import commonpath, isdir, isfile, realpath; import sys\n"
            "scratch = realpath(sys.argv[1])\n"
            "for path in sys.argv[2:]:\n"
            "    source = realpath(path)\n"
            "    if not (isdir(source) or isfile(source)): sys.exit('Mount source is unavailable: ' + path)\n"
            "    if commonpath((source, scratch)) in (source, scratch):\n"
            "        sys.exit('Mount source overlaps CapEval remote work directory: ' + path)\n"
        )
        self.run(["python3", "-I", "-c", script, self.work_directory(), *(m["source"] for m in mounts)], timeout=15)

    @contextmanager
    def phase_dir(self, name: str):
        path = f"{self.work_directory(create=True).rstrip('/')}/{name}"
        self.run(["mkdir", "-p", "-m", "700", str(PurePosixPath(path).parent)], timeout=20)
        self.run(["mkdir", "-m", "700", "--", path], timeout=20)
        failure = None
        try:
            yield path
        except BaseException as error:
            failure = error
            raise
        finally:
            try:
                self.run(["rm", "-rf", "--", path], timeout=30)
            except (EvalError, OSError, subprocess.SubprocessError) as cleanup_error:
                if failure is None:
                    raise
                failure.add_note(f"Remote phase directory cleanup failed: {cleanup_error}")

    @contextmanager
    def remote_socket(self, remote_script: str, remote_socket: str, *, local_relay_port: int | None):
        if self.dynamic_relay:
            with self.dynamic_socket(remote_script, remote_socket, local_relay_port=local_relay_port):
                yield remote_socket
            return
        tunnel = None
        bridge = None
        try:
            if local_relay_port is not None:
                tunnel = subprocess.Popen(
                    [
                        "ssh", *self.ssh_options(), "-N", "-o", "ExitOnForwardFailure=yes",
                        "-R", f"127.0.0.1:{self.relay_port}:127.0.0.1:{local_relay_port}",
                        self.target,
                    ],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                target_arg = str(self.relay_port)
            else:
                target_arg = "codex"
            bridge = self.spawn(["python3", "-I", remote_script, "bridge", remote_socket, target_arg], keep_stdin=True)
            wait_bridge(bridge)
            if tunnel is not None and tunnel.poll() is not None:
                raise EvalError("SSH reverse relay tunnel failed to start.")
            yield remote_socket
        finally:
            for process in (bridge, tunnel):
                if process is not None:
                    with process:
                        stop_process(process)

    @contextmanager
    def dynamic_socket(self, remote_script, remote_socket, *, local_relay_port):
        with reverse_relay(self, local_relay_port) as port:
            target = str(port) if port else "codex"
            with self.spawn(["python3", "-I", remote_script, "bridge", remote_socket, target], keep_stdin=True) as bridge:
                try:
                    wait_bridge(bridge)
                    yield remote_socket
                finally:
                    stop_process(bridge)


def wait_bridge(bridge, timeout=15):
    ready = Queue(maxsize=1)

    def read_ready():
        try:
            ready.put(bridge.stdout.readline())
        except (OSError, ValueError):
            ready.put(b"")

    Thread(target=read_ready, daemon=True).start()
    try:
        line = ready.get(timeout=timeout)
    except Empty as error:
        raise EvalError("Remote model bridge did not become ready.") from error
    if line.strip() != b"READY":
        raise EvalError("Remote model bridge failed to start.")


def stop_process(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


@contextmanager
def reverse_relay(host, local_port):
    if local_port is None:
        yield None
        return
    if host.transport:
        with host.transport.reverse(local_port) as port:
            yield port
        return
    requested = f"127.0.0.1:0:127.0.0.1:{local_port}"
    if host.control_path:
        prefix = ["ssh", *host.ssh_options(), "-O"]
        proof = subprocess.run([*prefix, "forward", "-R", requested, host.target], stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=15, check=False)
        if proof.returncode or not proof.stdout.strip().isdigit():
            raise EvalError("Could not allocate a remote model relay port.")
        port = int(proof.stdout.strip())
        try:
            yield port
        finally:
            # The mux matches the original request; it sends the allocated port to the server.
            try:
                cancelled = subprocess.run([*prefix, "cancel", "-R", requested, host.target],
                                           stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=False)
            except (OSError, subprocess.TimeoutExpired) as error:
                LOGGER.warning("Could not cancel SSH relay port %s on %s: %s", port, host.target, error)
            else:
                # OpenSSH can report a mux cancellation failure on stderr and still exit with 0.
                stderr = (cancelled.stderr or b"").decode("utf-8", errors="replace").strip()
                if cancelled.returncode or "cancel forward request failed" in stderr:
                    LOGGER.warning("Could not cancel SSH relay port %s on %s (exit %s): %s",
                                   port, host.target, cancelled.returncode, stderr[:1000])
        return
    process = subprocess.Popen(["ssh", *host.ssh_options(), "-v", "-N", "-o", "ExitOnForwardFailure=yes",
                                "-R", requested, host.target], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    found = Queue(maxsize=1)
    def consume():
        reported = False
        for line in process.stderr:
            match = re.search(rb"Allocated port (\d+) for remote forward", line)
            if match and not reported:
                found.put(int(match[1]))
                reported = True
        if not reported:
            found.put(None)
    Thread(target=consume, daemon=True).start()
    try:
        port = found.get(timeout=15)
        if not port or process.poll() is not None:
            raise EvalError("Could not allocate a remote model relay port.")
        yield port
    except Empty as error:
        raise EvalError("SSH did not report a remote relay port.") from error
    finally:
        stop_process(process)


def validate_posix_path(path: str, label: str, *, allow_root: bool = False) -> str:
    if not isinstance(path, str) or not POSIX_PATH_RE.fullmatch(path):
        raise EvalError(f"{label} must be a safe absolute POSIX path: {path!r}")
    parsed = PurePosixPath(path)
    if not parsed.is_absolute() or ".." in parsed.parts or (not allow_root and str(parsed) == "/"):
        raise EvalError(f"{label} must be an absolute normalized POSIX path: {path!r}")
    return parsed.as_posix()


def parse_remote_host(
    spec: str, *, remote_root: str | None = None, relay_port: int | None = None, user_config=False,
) -> RemoteHost:
    if not isinstance(spec, str) or not spec.startswith("ssh://"):
        raise EvalError(f"Unsupported sandbox host: {spec!r}")
    parsed = urlsplit(spec)
    if parsed.scheme != "ssh" or parsed.path or parsed.query or parsed.fragment or parsed.password is not None:
        raise EvalError(f"Invalid SSH sandbox host URL: {spec!r}")
    hostname = parsed.hostname
    if not hostname or not HOST_RE.fullmatch(hostname):
        raise EvalError(f"Invalid SSH sandbox hostname: {spec!r}")
    target = hostname
    if parsed.username is not None:
        if not USER_RE.fullmatch(parsed.username):
            raise EvalError(f"Invalid SSH sandbox username: {spec!r}")
        target = f"{parsed.username}@{hostname}"
    try:
        explicit_port = parsed.port
        port = explicit_port if explicit_port is not None else 22
    except ValueError as error:
        raise EvalError(f"Invalid SSH sandbox port: {spec!r}") from error
    if not 1 <= port <= 65535:
        raise EvalError(f"Invalid SSH sandbox port: {port}")
    root = None if remote_root is None else validate_posix_path(remote_root, "sandbox.remote_root")
    rport = 17897 if relay_port is None else relay_port
    if type(rport) is not int or not 1024 <= rport <= 65535:
        raise EvalError("sandbox.relay_port must be an integer between 1024 and 65535")
    return RemoteHost(target=target, port=port, work_root=root, relay_port=rport, user_config=user_config,
                      port_from_config=user_config and explicit_port is None, dynamic_relay=relay_port is None)
