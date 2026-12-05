"""Read invocation evidence for an installed Skill from its native harness."""

from __future__ import annotations

import json
from pathlib import Path, PureWindowsPath
import stat

from ..native_harness import skill_installation as skill_installation
from ..storage import EvalError, checked_mode


MAX_EVENT_BYTES = 8 * 1024 * 1024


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
