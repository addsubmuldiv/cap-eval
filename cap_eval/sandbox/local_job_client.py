"""Per-trial CLI for the local Runner and its agents. Uses only stdlib."""

import base64
import json
import os
import socket
import sys


def main(args):
    if not args:
        raise ValueError("Expected env, exec, run, logs or pull")
    op, *argv = args
    request = {"op": op, "argv": argv, "token": os.environ["CAP_EVAL_JOB_TICKET"]}
    if op == "exec" and argv[:1] == ["--stdin"]:
        request["argv"] = argv[1:]
        data = sys.stdin.buffer.read(700001)
        if len(data) > 700000:
            raise ValueError("Remote stdin exceeds 700000 bytes")
        request["stdin"] = base64.b64encode(data).decode()
    if op == "gate":
        request["env"] = {k: v for k, v in os.environ.items()
                          if k.startswith(("MINDSPEED_WORKFLOW_", "MINDSPEED_GATE_"))}
        request["token"] = os.environ["MINDSPEED_EXECUTOR_TOKEN"]
    with socket.create_connection(("127.0.0.1", int(os.environ["CAP_EVAL_JOB_PORT"])), timeout=5) as sock:
        sock.settimeout(None)
        sock.sendall(json.dumps(request).encode() + b"\n")
        with sock.makefile("rb") as stream:
            for line in stream:
                event = json.loads(line)
                for key, dest in (("out", sys.stdout), ("err", sys.stderr)):
                    if data := event.get(key):
                        dest.buffer.write(base64.b64decode(data))
                        dest.flush()
                if "exit" in event:
                    return event["exit"]
    raise OSError("Trial ended without a command result")


def cli():
    try:
        return main(sys.argv[1:])
    except (KeyError, ValueError, OSError) as exc:
        print(f"capeval-job: {exc}", file=sys.stderr)
        return 125


if __name__ == "__main__":
    sys.exit(cli())
