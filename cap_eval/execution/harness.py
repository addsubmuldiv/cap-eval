"""Install a frozen Skill and read invocation evidence from its native harness."""

from __future__ import annotations

import json
import os
from pathlib import Path, PurePath, PureWindowsPath
import re
import stat

import yaml

from ..planning.config import ConfigLoader
from ..storage import EvalError, checked_mode, path_digest


SKILL_ROOT = {"codex": ".agents", "claude-code": ".claude", "claude": ".claude"}
MAX_EVENT_BYTES = 8 * 1024 * 1024
AUTH_FILES = {
    "codex": ("CAP_EVAL_CODEX_AUTH_FILE", "CODEX_HOME", ".codex", "auth.json"),
    "claude-code": ("CAP_EVAL_CLAUDE_AUTH_FILE", "CLAUDE_CONFIG_DIR", ".claude", ".credentials.json"),
}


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


def _claude_print_stream(argv):
    if not argv or PureWindowsPath(argv[0]).name.lower() not in ("claude", "claude.exe", "claude.cmd"):
        return False
    options = argv[1:argv.index("--")] if "--" in argv else argv[1:]
    if not any(arg in ("-p", "--print") for arg in options):
        return False
    output = None
    for index, arg in enumerate(options):
        if arg == "--output-format":
            output = options[index + 1] if index + 1 < len(options) else None
        elif arg.startswith("--output-format="):
            output = arg.partition("=")[2]
    return output == "stream-json"


def _claude_messages(stream):
    while line := stream.readline(MAX_EVENT_BYTES + 1):
        if len(line) > MAX_EVENT_BYTES:
            while line and not line.endswith(b"\n"):
                line = stream.readline(MAX_EVENT_BYTES)
            continue
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError, RecursionError):
            continue
        if not isinstance(event, dict) or event.get("isReplay") or event.get("is_replay"):
            continue
        role, message = event.get("type"), event.get("message")
        if role not in ("assistant", "user") or not isinstance(message, dict) or message.get("role", role) != role:
            continue
        scope = (event.get("session_id"), event.get("parent_tool_use_id"))
        if not all(value is None or isinstance(value, str) for value in scope):
            continue
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    yield role, scope, block, event.get("tool_use_result")


def skill_activation(installation: dict, argv: list[str], log: Path) -> dict:
    """Count successful native Skill calls confirmed by paired IDs in the captured stdout."""
    result = {"installation": installation, "trigger_status": "unknown", "invocations": None, "source": None}
    if installation.get("harness") not in ("claude", "claude-code") or not _claude_print_stream(argv):
        return result
    name = installation.get("name")
    if not isinstance(name, str) or not name:
        return result
    selected, completed = {}, {}
    try:
        if not stat.S_ISREG(checked_mode(log)):
            return result
        with log.open("rb") as stream:
            for role, scope, block, details in _claude_messages(stream):
                if role == "assistant" and block.get("type") == "tool_use":
                    identifier, inputs = block.get("id"), block.get("input")
                    if (not isinstance(identifier, str) or not 0 < len(identifier) <= 256
                            or not identifier.isprintable() or identifier.isspace()):
                        continue
                    key = (*scope, identifier)
                    matches = block.get("name") == "Skill" and isinstance(inputs, dict) and inputs.get("skill") == name
                    selected[key] = selected.get(key, True) and matches
                elif role == "user" and block.get("type") == "tool_result":
                    identifier = block.get("tool_use_id")
                    if not isinstance(identifier, str):
                        continue
                    key = (*scope, identifier)
                    if selected.get(key):
                        succeeded = block.get("is_error", False) is False
                        if isinstance(details, dict):
                            succeeded = succeeded and details.get("success", True) is True
                        completed[key] = completed.get(key, True) and succeeded
    except (EvalError, OSError):
        pass
    confirmed = sorted({key[-1] for key, success in completed.items() if success and selected[key]})
    if confirmed:
        result.update(trigger_status="confirmed", invocations=len(confirmed), source="claude-code:stream-json",
                      tool_use_ids=confirmed)
    return result
