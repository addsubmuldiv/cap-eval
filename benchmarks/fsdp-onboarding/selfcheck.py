"""Request the current CapEval trial's native NPU self-check from Codex."""

import argparse
from pathlib import Path
import sys
import time
from uuid import uuid4

from verify import json_read


REQUESTS = ".cap-eval-self-check"
RESULTS = "self-checks"


def wait_for_verdict(out, timeout):
    start = time.monotonic()
    deadline = start + timeout
    acknowledgement = min(deadline, start + 30)
    verdict = out / "verdict.json"
    while not verdict.is_file():
        now = time.monotonic()
        if now >= deadline:
            raise TimeoutError("Host NPU self-check did not finish within its budget")
        if not out.is_dir() and now >= acknowledgement:
            raise TimeoutError("Host did not accept the NPU self-check request")
        time.sleep(1)
    return json_read(verdict)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--timeout", required=True, type=int)
    args = parser.parse_args()
    repo = args.repo.resolve()
    queue = repo / REQUESTS
    results = repo.parent.parent / RESULTS
    if not queue.is_dir() or not results.is_dir():
        parser.error("This workspace has no active CapEval self-check")
    if args.timeout < 1:
        parser.error("The self-check timeout must be positive")
    identifier = uuid4().hex
    (queue / identifier).mkdir()
    out = results / identifier / "verification"
    print(f"Self-check requested. Logs: {out}", flush=True)
    try:
        result = wait_for_verdict(out, args.timeout)
    except TimeoutError as error:
        print(error, file=sys.stderr)
        return 70
    print(result["reason"], flush=True)
    return {"pass": 0, "fail": 1, "infra_error": 70}[result["verdict"]]


if __name__ == "__main__":
    sys.exit(main())
