from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


class EvalError(Exception):
    """An invalid evaluation input or inconsistent run."""


class LockBusy(EvalError):
    """A different operation holds the file lock."""


def secrets_directory() -> Path:
    override = os.environ.get("CAP_EVAL_SECRETS_DIR")
    if override:
        try:
            return Path(override).expanduser()
        except RuntimeError as error:
            raise EvalError("CAP_EVAL_SECRETS_DIR refers to an unknown home directory.") from error
    return Path.home() / ".cap-eval" / "secrets"


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def json_digest(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def read_json(path: Path):
    def unique_fields(pairs):
        fields = {}
        for key, value in pairs:
            if key in fields:
                raise ValueError(f"duplicate key {key!r}")
            fields[key] = value
        return fields

    def reject_constant(value):
        raise ValueError(f"unexpected numeric constant {value}")

    try:
        return json.loads(
            path.read_text(encoding="utf-8-sig"),
            object_pairs_hook=unique_fields,
            parse_constant=reject_constant,
        )
    except (OSError, ValueError, RecursionError) as exc:
        raise EvalError(f"Cannot read {path}: {exc}") from exc


def write_text(path: Path, content: str, *, preserve_mode: bool = False) -> None:
    temp_path = None
    try:
        mode = None
        if preserve_mode and os.name != "nt":
            try:
                info = path.lstat()
                if stat.S_ISREG(info.st_mode):
                    mode = info.st_mode & 0o777
            except FileNotFoundError:
                pass
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False,
        ) as temporary:
            temp_path = Path(temporary.name)
            temporary.write(content)
        if mode is not None:
            temp_path.chmod(mode)
        for delay in (0.02, 0.05, 0.15, None):
            try:
                temp_path.replace(path)
                break
            except PermissionError as error:
                if os.name != "nt" or getattr(error, "winerror", None) not in (5, 32, 33) or delay is None:
                    raise
                time.sleep(delay)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def write_json(path: Path, value: object) -> None:
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def file_digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def checked_mode(path: Path) -> int:
    info = path.lstat()
    reparse_point = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if reparse_point or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise EvalError(f"Expected a regular file or directory without links: {path}")
    return info.st_mode


def path_digest(path: Path) -> str:
    mode = checked_mode(path)
    if stat.S_ISREG(mode):
        return file_digest(path)
    members = []
    for entry in sorted(path.rglob("*")):
        mode = checked_mode(entry)
        relative = entry.relative_to(path).as_posix()
        if stat.S_ISDIR(mode):
            members.append((relative, "directory"))
        else:
            executable = mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            members.append((relative, "file", executable, file_digest(entry)))
    return json_digest(members)


def copy_pinned(source: Path, destination: Path, digest: str) -> None:
    if path_digest(source) != digest:
        raise EvalError(f"Pinned input changed: {source}")
    destination.parent.mkdir(exist_ok=True, parents=True)
    if source.is_dir():
        shutil.copytree(source, destination)
    else:
        shutil.copy2(source, destination)
    if path_digest(destination) != digest:
        raise EvalError(f"Copied input differs from the manifest: {destination}")


@contextmanager
def run_lock(run_dir: Path, *, lock_name: str = ".lock", create: bool = True) -> Iterator[None]:
    path = run_dir / lock_name
    locked_message = f"Run is locked: {run_dir}" if lock_name == ".lock" else f"Configuration is locked: {path}"
    try:
        with path.open("a+b" if create else "r+b") as handle:
            if os.name == "nt":
                import msvcrt

                # A persistent one-byte file lets Windows lock a fixed region.
                if create and path.stat().st_size == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise LockBusy(locked_message) from exc
            else:
                import fcntl

                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    raise LockBusy(locked_message) from exc
            yield
    except FileNotFoundError as exc:
        if not run_dir.is_dir():
            raise EvalError(f"Run directory does not exist: {run_dir}") from exc
        raise
