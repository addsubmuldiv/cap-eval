#!/usr/bin/env python3
"""The container-side Codex command for a host subscription trial."""

import json
import socket
import sys


SOCKET = "/opt/capeval/codex-host.sock"
CLIENT = "/opt/capeval/codex-host-bin/codex"
MAX_PROMPT = 2 * 1024 * 1024


def request(args):
    args = iter(args)
    flags = {"--json", "--skip-git-repo-check", "--ignore-rules", "--ephemeral"}
    options = {"-c", "--config", "--sandbox", "-s", "--model", "-m"}
    model = session = text = None
    ephemeral = executing = resuming = False
    for arg in args:
        if arg == "exec" and not executing:
            executing = True
        elif arg == "resume" and executing and not resuming and text is None:
            resuming = True
        elif arg in flags:
            ephemeral |= arg == "--ephemeral"
        elif arg in options:
            value = next(args, None)
            if value is None:
                raise ValueError("Missing Codex option value")
            if arg in {"--model", "-m"}:
                model = value
        elif executing and resuming and session is None and not arg.startswith("-"):
            session = arg
        elif executing and text is None and (arg == "-" or not arg.startswith("-")):
            text = arg
        else:
            raise ValueError("Host subscription supports only Codex exec and resume")
    if not executing or (resuming and session is None) or (resuming and ephemeral):
        raise ValueError("Invalid Codex exec request")
    prompt = sys.stdin.buffer.read(MAX_PROMPT + 1).decode("utf-8") if text in (None, "-") else text
    if len(prompt.encode()) > MAX_PROMPT:
        raise ValueError("Codex prompt exceeds the host broker limit")
    return {"prompt": prompt, "session": session, "ephemeral": ephemeral, "model": model}


def main():
    try:
        payload = request(sys.argv[1:])
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.connect(SOCKET)
            connection.sendall(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
            with connection.makefile("rb") as stream:
                for line in stream:
                    event = json.loads(line)
                    if "capeval_host_exit" in event:
                        if event.get("error"):
                            print(event["error"], file=sys.stderr)
                        return event["capeval_host_exit"]
                    sys.stdout.buffer.write(line)
                    sys.stdout.buffer.flush()
        raise OSError("The Codex host connection closed without a result")
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
