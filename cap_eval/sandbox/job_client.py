#!/usr/bin/env python3
"""Command installed as capeval-job in a trial's control container."""

import json
import socket
import sys


def main(args):
    if args == ["env"]:
        request = {"op": "env"}
    elif len(args) >= 3 and args[:2] == ["run", "--"]:
        request = {"op": "run", "argv": args[2:]}
    else:
        print("Usage: capeval-job env | capeval-job run -- COMMAND [ARGS...]", file=sys.stderr)
        return 2
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.connect("/opt/capeval/job.sock")
            connection.sendall(json.dumps(request).encode() + b"\n")
            for line in connection.makefile("rb"):
                event = json.loads(line)
                if "topology" in event:
                    print(json.dumps(event["topology"], indent=2), flush=True)
                if "line" in event:
                    print(event["line"], flush=True)
                if "exit" in event:
                    return event["exit"]
    except OSError as error:
        print(f"CapEval training broker: {error}", file=sys.stderr)
    return 125


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
