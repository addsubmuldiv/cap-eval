"""File deltas shared by the controller and a Python-only worker container."""

import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import stat
import sys
import tempfile


def checked(root, name):
    relative = PurePosixPath(name)
    if (not relative.parts or relative.is_absolute() or ".." in relative.parts
            or "\\" in name or ":" in name or relative.as_posix() != name
            or any(PureWindowsPath(part).is_reserved() or part.endswith((" ", ".")) for part in relative.parts)):
        raise ValueError(f"Unsafe workspace path: {name}")
    path = root / name
    if path.resolve() != path.absolute():
        raise ValueError(f"Workspace link is not allowed: {name}")
    return path


def entries(root, prefix=""):
    with os.scandir(root / prefix) as items:
        for item in items:
            name = prefix + item.name
            if name in (".runner.lock", ".workflow.lock"):
                continue
            if item.is_symlink() or getattr(item, "is_junction", lambda: False)():
                raise ValueError(f"Workspace link is not allowed: {name}")
            if item.is_dir(follow_symlinks=False):
                yield from entries(root, name + "/")
            elif item.is_file(follow_symlinks=False):
                yield name, item.stat(follow_symlinks=False)
            else:
                raise ValueError(f"Unsupported workspace file: {name}")


def manifest(root, prior=None, index=None):
    result = {}
    changed = index.modified() if index else set()
    stamps = {}
    for name, info in entries(root):
        mode = stat.S_IMODE(info.st_mode) & 0o777
        if os.name == "nt":
            mode = (prior or {}).get(name, [None, 0o755 if name.endswith(".sh") else 0o644])[1]
        # Git cannot index .git metadata. Always verify it independently.
        if index and ".git" not in name.lower().split("/"):
            stamps[name] = (info.st_mtime_ns, info.st_size, info.st_ctime_ns)
            if name not in changed and index.stamps.get(name) == stamps[name]:
                result[name] = [index.digests[name], mode]
                continue
            changed.add(name)
        digest = hashlib.sha256()
        with (root / name).open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        result[name] = [digest.hexdigest(), mode]
    if index:
        index.update(changed, stamps)
        index.digests = {name: result[name][0] for name in stamps}
    return result


def diff(root, before, after):
    files = {}
    for name, metadata in after.items():
        if before.get(name) != metadata:
            content = checked(root, name).read_bytes()
            if hashlib.sha256(content).hexdigest() != metadata[0]:
                raise ValueError(f"File changed during synchronization: {name}")
            files[name] = base64.b64encode(content).decode()
    return {"remove": sorted(before.keys() - after.keys()), "files": files, "manifest": after}


def apply(root, delta, index=None):
    expected = delta["manifest"]
    if len({name.casefold() for name in expected}) != len(expected) and os.name == "nt":
        raise ValueError("Case-colliding remote paths")
    for name in delta["remove"]:
        path = checked(root, name)
        if os.name == "nt":
            path.chmod(0o600)
        path.unlink()
        while path.parent != root:
            try:
                path.parent.rmdir()
            except OSError:
                break
            path = path.parent
    for name, encoded in delta["files"].items():
        path = checked(root, name)
        data = base64.b64decode(encoded, validate=True)
        digest, mode = expected[name]
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"Transfer checksum failed: {name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            stream.write(data)
        pending = Path(stream.name)
        try:
            if os.name != "nt":
                pending.chmod(mode & 0o777)
            elif path.exists():
                path.chmod(0o600)
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)
    if manifest(root, expected, index) != expected:
        raise ValueError("Workspace changed during synchronization")


def merge(base, current, incoming):
    """Apply one side's changes without overwriting independent edits."""
    result = current.copy()
    for name in base.keys() | incoming.keys():
        if base.get(name) == incoming.get(name):
            continue
        if current.get(name) not in (base.get(name), incoming.get(name)):
            raise ValueError(f"Conflicting local and remote edits: {name}")
        if name in incoming:
            result[name] = incoming[name]
        else:
            result.pop(name, None)
    return result


RUNNER_STATE = (".runner.jsonl", "run_meta.json", "state_transitions.jsonl",
                "experiment_ledger.jsonl", ".workflow-gate-pending.json", ".workflow-checkpoint.json")


def check_state(base, current):
    for name in RUNNER_STATE:
        if current.get(name) != base.get(name):
            raise ValueError(f"Remote changes to Runner state: {name}")


def reports(root, files):
    # Keep repository contents on the primary even when they include JSON.
    for name, meta in files.items():
        if name.endswith((".json", ".jsonl", ".md", ".yaml", ".yml")):
            if not any((directory / ".git").exists() for directory in (root / name).parents
                       if directory != root and root in directory.parents):
                yield name, meta


if __name__ == "__main__":
    request = json.load(sys.stdin)
    root = Path.cwd()
    if request.get("inventory"):
        print(json.dumps(manifest(root)))
    elif "files" in request:
        if "base" in request:
            current = manifest(root)
            check_state(request["base"], current)
            request["manifest"] = merge(request["base"], current, request["manifest"])
            request["remove"] = [name for name in request["remove"] if name in current]
        apply(root, request)
        print("{}")
    else:
        after = manifest(root)
        before = request["before"]
        if request.get("check_state"):
            check_state(before, after)
        if request.get("reports"):
            before = dict(reports(root, before))
            after = dict(reports(root, after))
        print(json.dumps(diff(root, before, after)))
