"""SSH transport for running isolated Docker sandbox phases on a remote Linux host."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import io
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import subprocess
import tarfile
from urllib.parse import urlsplit

from .storage import EvalError


USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,252}$")
POSIX_PATH_RE = re.compile(r"^/[A-Za-z0-9._/@:+-]+$")


@dataclass(frozen=True)
class RemoteHost:
    target: str
    port: int = 22
    work_root: str = "/tmp/cap-eval-remote"
    relay_port: int = 17897

    @property
    def host_digest(self) -> str:
        return hashlib.sha256(f"{self.target}:{self.port}".encode("utf-8")).hexdigest()

    def ssh_options(self) -> list[str]:
        return [
            "-F", "none", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "UpdateHostKeys=no", "-o", "ConnectTimeout=12",
            "-o", "ServerAliveInterval=20", "-o", "ServerAliveCountMax=2",
            "-p", str(self.port),
        ]

    def ssh_argv(self, remote_argv: list[str], *, extra_ssh: list[str] | None = None) -> list[str]:
        return ["ssh", *self.ssh_options(), *(extra_ssh or []), self.target, shlex.join(remote_argv)]

    def run(
        self, remote_argv: list[str], *, timeout: int | float = 30,
        input_bytes: bytes | None = None, check: bool = True,
    ) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            self.ssh_argv(remote_argv), input=input_bytes, capture_output=True,
            timeout=timeout, check=False,
        )
        if check and proc.returncode != 0:
            detail = proc.stderr.decode("utf-8", errors="replace").strip()[:2000]
            raise EvalError(f"Remote command {remote_argv[0]} failed: {detail}")
        return proc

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
        staging = local_dir.parent / f".{local_dir.name}.download-{os.getpid()}"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True, mode=0o700)
        try:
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
                            destination.write_bytes(stream.read())
            if local_dir.exists():
                shutil.rmtree(local_dir)
            staging.replace(local_dir)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)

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

    @contextmanager
    def phase_dir(self, name: str):
        path = f"{self.work_root.rstrip('/')}/{name}"
        self.run(["mkdir", "-p", "-m", "700", path], timeout=20)
        try:
            yield path
        finally:
            self.run(["rm", "-rf", path], timeout=30, check=False)

    @contextmanager
    def remote_socket(self, remote_script: str, remote_socket: str, *, local_relay_port: int | None):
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
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                )
                target_arg = str(self.relay_port)
            else:
                target_arg = "codex"
            bridge = subprocess.Popen(
                self.ssh_argv(["python3", "-I", remote_script, "bridge", remote_socket, target_arg]),
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            ready = bridge.stdout.readline().decode("utf-8", errors="replace").strip() if bridge.stdout else ""
            if ready != "READY":
                detail = bridge.stderr.read().decode("utf-8", errors="replace").strip()[:2000] if bridge.stderr else ""
                raise EvalError(f"Remote model socket bridge failed to start: {detail or ready}")
            if tunnel is not None and tunnel.poll() is not None:
                detail = tunnel.stderr.read().decode("utf-8", errors="replace").strip()[:2000] if tunnel.stderr else ""
                raise EvalError(f"SSH reverse relay tunnel failed: {detail}")
            yield remote_socket
        finally:
            for proc in (bridge, tunnel):
                if proc is not None:
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()


def validate_posix_path(path: str, label: str, *, allow_root: bool = False) -> str:
    if not isinstance(path, str) or not POSIX_PATH_RE.fullmatch(path):
        raise EvalError(f"{label} must be a safe absolute POSIX path: {path!r}")
    parsed = PurePosixPath(path)
    if not parsed.is_absolute() or ".." in parsed.parts or (not allow_root and str(parsed) == "/"):
        raise EvalError(f"{label} must be an absolute normalized POSIX path: {path!r}")
    return parsed.as_posix()


def parse_remote_host(
    spec: str, *, remote_root: str | None = None, relay_port: int | None = None,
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
        port = parsed.port or 22
    except ValueError as error:
        raise EvalError(f"Invalid SSH sandbox port: {spec!r}") from error
    if not 1 <= port <= 65535:
        raise EvalError(f"Invalid SSH sandbox port: {port}")
    root = "/tmp/cap-eval-remote" if remote_root is None else validate_posix_path(remote_root, "sandbox.remote_root")
    rport = 17897 if relay_port is None else relay_port
    if type(rport) is not int or not 1024 <= rport <= 65535:
        raise EvalError("sandbox.relay_port must be an integer between 1024 and 65535")
    return RemoteHost(target=target, port=port, work_root=root, relay_port=rport)
