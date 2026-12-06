"""Locate native harness credentials and validate frozen Skill installations."""

from __future__ import annotations

import json
import os
from pathlib import Path, PurePath, PureWindowsPath
import re
import stat

import yaml

from .yaml_config import ConfigLoader
from .storage import EvalError, checked_mode, path_digest


SKILL_ROOT = {"codex": ".agents", "claude-code": ".claude", "claude": ".claude"}
AUTH_FILES = {
    "codex": ("CAP_EVAL_CODEX_AUTH_FILE", "CODEX_HOME", ".codex", "auth.json"),
    "claude-code": ("CAP_EVAL_CLAUDE_AUTH_FILE", "CLAUDE_CONFIG_DIR", ".claude", ".credentials.json"),
}

CODEX_NAMESPACE_ERROR = "Codex shell could not start: bwrap was denied permission to create a user namespace."


def codex_namespace_denied(output: str) -> bool:
    return any(
        line.startswith(("bwrap: No permissions to create a new namespace",
                         "bwrap: Creating new namespace failed: Operation not permitted"))
        for line in output.splitlines()
    )


def codex_sandbox_mode(argv) -> str | None:
    """Read the sandbox mode from a frozen or explicitly authored Codex command."""
    mode = None
    configured = None
    for index, arg in enumerate((argv or [])[1:], 1):
        if arg == "--":
            break
        if arg == "--dangerously-bypass-approvals-and-sandbox":
            return "danger-full-access"
        if arg == "--full-auto":
            mode = "workspace-write"
        elif arg in ("--sandbox", "-s") and index + 1 < len(argv):
            mode = argv[index + 1]
        elif arg.startswith("--sandbox="):
            mode = arg.split("=", 1)[1]
        elif arg.startswith("sandbox_mode=") and argv[index - 1] in ("--config", "-c"):
            configured = arg.split("=", 1)[1].strip("'\"")
    return mode or configured


def subscription_file(harness):
    explicit, home_env, default_home, filename = AUTH_FILES[harness]
    override = os.environ.get(explicit)
    root = os.environ.get(home_env)
    path = Path(override) if override else (Path(root) if root else Path.home() / default_home) / filename
    try:
        if not stat.S_ISREG(checked_mode(path)) or path.stat().st_size > 1_048_576:
            return None
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (EvalError, OSError, ValueError, RecursionError):
        return None
    key, token = ("tokens", "access_token") if harness == "codex" else ("claudeAiOauth", "accessToken")
    credentials = data.get(key) if isinstance(data, dict) else None
    return path.resolve() if isinstance(credentials, dict) and credentials.get(token) else None


def skill_installation(candidate: dict | None, artifact: Path | None, home: PurePath, *, local=False) -> PurePath | None:
    """Return the install destination for one frozen, root-level SKILL.md.

    The caller copies or read-only mounts the entire validated artifact at this path,
    then records the installation. A Windows local runner sets CODEX_HOME to
    home/.codex and passes local=True so Codex can discover the isolated user Skill.
    Docker callers pass a PurePosixPath. The destination says nothing about invocation.
    Custom harnesses, external adapters without a local artifact, and non-Skill arms
    manage their own installation and return None.
    """
    if not candidate or candidate.get("kind") != "skill" or artifact is None:
        return None
    root = SKILL_ROOT.get(candidate.get("harness"))
    if root is None:
        return None
    if local and candidate["harness"] == "codex" and isinstance(home, PureWindowsPath):
        root = ".codex"
    pin = candidate.get("artifact")
    if (not isinstance(pin, dict) or not stat.S_ISDIR(checked_mode(artifact))
            or path_digest(artifact) != pin.get("sha256")):
        raise EvalError("Native Skill installation requires the directory frozen in the candidate manifest")
    return home / root / "skills" / skill_name(artifact)


def skill_name(artifact: Path) -> str:
    pages = [entry for entry in artifact.rglob("SKILL.md") if entry.name == "SKILL.md"]
    if pages != [artifact / "SKILL.md"]:
        raise EvalError("A Skill artifact must contain one SKILL.md at its root")
    with pages[0].open(encoding="utf-8-sig") as stream:
        if stream.readline().rstrip() != "---":
            raise EvalError("SKILL.md needs YAML frontmatter with a name")
        lines = []
        for line in stream:
            if line.rstrip() in ("---", "..."):
                break
            lines.append(line)
        else:
            raise EvalError("Unterminated YAML frontmatter in SKILL.md")
    try:
        frontmatter = yaml.load("".join(lines), Loader=ConfigLoader)
    except (yaml.YAMLError, TypeError) as exc:
        raise EvalError(f"Invalid SKILL.md frontmatter: {exc}") from exc
    name = frontmatter.get("name") if isinstance(frontmatter, dict) else None
    if (not isinstance(name, str) or len(name) > 64 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name)
            or PureWindowsPath(name).is_reserved()):
        raise EvalError("SKILL.md name must be a safe lowercase Skill identifier with up to 64 characters")
    return name
