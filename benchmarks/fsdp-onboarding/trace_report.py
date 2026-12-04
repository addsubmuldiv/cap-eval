"""Summarize delivery traces without copying candidate code or training payloads."""

import argparse
from collections import Counter
from datetime import datetime
from hashlib import sha256
import heapq
import json
from pathlib import Path
import re
from statistics import median

from report import read


def json_lines(path):
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line, text in enumerate(stream, start=1):
            try:
                event = json.loads(text)
            except ValueError:
                # stdout can contain ordinary launcher messages and a live partial line.
                continue
            if isinstance(event, dict):
                yield line, event


def command_outputs(paths, attempt):
    counts = Counter()
    largest = []
    output_characters = 0
    for path in sorted(paths):
        if not path.is_file():
            continue
        relative = path.relative_to(attempt).as_posix()
        for line, event in json_lines(path):
            item = event.get("item", {})
            if event.get("type") != "item.completed" or item.get("type") != "command_execution":
                continue
            size = len(item.get("aggregated_output") or "")
            output_characters += size
            counts["commands"] += 1
            if type(item.get("exit_code")) is int:
                counts["failed_commands"] += item["exit_code"] != 0
            largest.append((size, relative, line))
    return {
        "commands": counts["commands"], "failed_commands": counts["failed_commands"],
        "output_characters": output_characters,
        "largest": [{"characters": size, "file": path, "line": line}
                    for size, path, line in heapq.nlargest(5, largest)],
    }


def usage_totals(usage):
    totals = {
        "coverage": usage.get("coverage", "missing"),
        **{key: sum(entry[key] for entry in usage.get("by_model", {}).values())
           for key in ("input_tokens", "output_tokens")},
    }
    requests = [sample["input_tokens"] for sample in usage.get("observations", [])
                if sample.get("scope") == "request" and type(sample.get("input_tokens")) is int]
    if requests:
        totals["recorded_requests"] = {"count": len(requests), "median_input_tokens": median(requests),
                                       "max_input_tokens": max(requests)}
    return totals


def check_receipts(attempt, checks, pattern):
    return [
        {"verdict": receipt["verdict"], "code": (receipt.get("diagnostic") or {}).get("code"),
         "file": path.relative_to(attempt).as_posix()}
        for path in sorted(checks.glob(pattern))
        if (receipt := read(path)).get("verdict")
    ]


def probe_verdict(item):
    output = item.get("aggregated_output") or item.get("output")
    if not isinstance(output, str):
        return "unreported"
    decoder = json.JSONDecoder()
    verdicts = set()
    for match in re.finditer(r"(?m)^[ \t]*\{", output):
        try:
            receipt, _ = decoder.raw_decode(output, match.end() - 1)
        except json.JSONDecodeError:
            continue
        if isinstance(receipt.get("reason"), str) and receipt.get("verdict") in ("pass", "fail", "infra_error"):
            verdicts.add(receipt["verdict"])
    return next(iter(verdicts)) if len(verdicts) == 1 else "unreported"


def timed_development_commands(attempt):
    """Use Codex tool timestamps even when a probe wrote its logs outside the archive."""
    commands = {}
    probe_verdicts = Counter()
    failed_probes_with_zero_exit = 0
    for path in sorted((attempt / "home/.codex/sessions").rglob("rollout-*.jsonl")):
        for _, event in json_lines(path):
            payload = event.get("payload") or {}
            item = payload.get("item") or {}
            if (event.get("type") != "event_msg" or payload.get("type") != "item_completed"
                    or item.get("type") != "CommandExecution"):
                continue
            command = item.get("command") or ""
            if isinstance(command, list):
                command = " ".join(command)
            if not all(flag in command for flag in ("--task", "--repo", "--out")):
                continue
            if "native_launch.py" in command:
                kind = "fixed_recipe_launch"
            elif ("fsdp_training_development.py" in command
                  and re.search(r"\bprobe\s+[^\r\n;&|]*--allow-npu\b", command)):
                kind = "single_step_probe"
            else:
                continue
            start, end = payload.get("started_at_ms"), payload.get("completed_at_ms")
            if type(start) is not int or type(end) is not int or not 0 <= start <= end:
                continue
            totals = commands.setdefault(kind, Counter())
            totals["timed_calls"] += 1
            totals["tool_call_ms"] += end - start
            code = item.get("exit_code")
            totals["nonzero_exits"] += type(code) is int and code != 0
            if kind == "single_step_probe":
                verdict = probe_verdict(item)
                probe_verdicts[verdict] += 1
                failed_probes_with_zero_exit += type(code) is int and code == 0 and verdict in ("fail", "infra_error")
    result = {
        kind: {"timed_calls": totals["timed_calls"], "nonzero_exits": totals["nonzero_exits"],
               "tool_call_seconds": totals["tool_call_ms"] / 1000}
        for kind, totals in commands.items()
    }
    if probe_verdicts:
        result["single_step_probe"].update(
            probe_verdicts=dict(probe_verdicts), failed_probes_with_zero_exit=failed_probes_with_zero_exit,
        )
    return result


def event_time(event):
    stamp = event.get("timestamp")
    if not isinstance(stamp, str):
        return None
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def developer_startup(attempt):
    first_usage = []
    for path in sorted((attempt / "home/.codex/sessions").rglob("rollout-*.jsonl")):
        started = None
        for line, event in json_lines(path):
            kind = event.get("type")
            if started is None and kind == "event_msg":
                if (event.get("payload") or {}).get("type") in ("task_started", "turn_started"):
                    started = event_time(event)
            elif started is not None and kind == "token_usage_record":
                if (observed := event_time(event)) is not None and observed >= started:
                    first_usage.append({"file": path.relative_to(attempt).as_posix(), "line": line,
                                        "seconds": round((observed - started).total_seconds(), 3)})
                    break
    startup = {"first_usage_events": first_usage}
    cli_traces = sorted(path for path in (attempt / "codex-trace").glob("*.jsonl") if path.is_file())
    if cli_traces:
        startup["workspace_routing_reconnects"] = sum(
            event.get("type") == "error"
            and re.match(r"^Reconnecting\.\.\. \d+/\d+ \(workspace routing discovery timed out\)",
                         str(event.get("message", ""))) is not None
            for path in cli_traces for _, event in json_lines(path)
        )
    return startup


def timed_review_round(reviews, gates, start, stop):
    reviews = [path for path in reviews if start <= path.stat().st_mtime < stop]
    gates = [path for path in gates if start <= path.stat().st_mtime < stop]
    if len(reviews) != 1 or len(gates) != 1:
        return None
    review, gate = reviews[0], gates[0]
    inputs = [review.with_name(name) for name in ("patch.diff", "changed-loops.json", "schema.json")]
    if not all(path.is_file() for path in inputs) or read(review).get("verdict") != "approve":
        return None
    opened, finished = inputs[0].stat().st_mtime, review.stat().st_mtime
    if not start <= opened <= finished <= gate.stat().st_mtime < stop:
        return None
    receipt = read(gate)
    diagnostic = receipt.get("diagnostic") or {}
    device_busy = (
        receipt.get("verdict") == "fail"
        and diagnostic.get("code") == "EL0005"
        and "aclInit" in diagnostic.get("message", "")
        and "Resource_Busy(EL0005)" in (diagnostic.get("observed") or {}).get("npu_error", "")
    )
    return {
        "signature": tuple(sha256(path.read_bytes()).digest() for path in inputs),
        "device_busy": device_busy, "review": review, "gate": gate, "review_seconds": finished - opened,
    }


def rework_usage(rows, cache_key):
    totals = {}
    for field in ("seconds", "input_tokens", "cached_input_tokens", "output_tokens"):
        source = cache_key if field == "cached_input_tokens" else field
        values = [row.get(source) for row in rows]
        totals[field] = round(sum(values), 3) if all(type(value) in (int, float) and value >= 0
                                                       for value in values) else None
    return totals


def unchanged_device_rework(attempt, checks, events):
    history = attempt / "state_transitions.jsonl"
    if not history.is_file():
        history = attempt / "candidate/state_transitions.jsonl"
    if not history.is_file():
        return None
    handoffs = [event for event in events if event.get("event") == "result"
                and event.get("status") == "completed" and event.get("handoff") == "PATCH"]
    transitions = [event_time(event) for _, event in json_lines(history)
                   if event.get("from") == "develop" and event.get("handoff") == "PATCH"]
    if not handoffs or len(handoffs) != len(transitions) or any(stamp is None for stamp in transitions):
        return None
    starts = [stamp.timestamp() for stamp in transitions]
    if starts != sorted(set(starts)):
        return None

    reviews = list(checks.glob("reviews/*/review.json"))
    gates = [path for path in checks.glob("*/verdict.json")
             if path.with_name("verifier.log").is_file() and path.with_name("training.log").is_file()]
    rounds = [timed_review_round(reviews, gates, start, stop)
              for start, stop in zip(starts, starts[1:] + [float("inf")])]
    developers, reviewers, evidence = [], [], []
    for index, (previous, current) in enumerate(zip(rounds, rounds[1:]), 1):
        if (not previous or not current or not previous["device_busy"]
                or previous["signature"] != current["signature"]):
            continue
        handoff = handoffs[index]
        wall = handoff.get("wall_ms")
        developers.append({**(handoff.get("usage") or {}), "seconds": wall / 1000 if type(wall) is int else None})
        trace = current["review"].with_name("codex.jsonl")
        usage = next((event.get("usage") for _, event in reversed(list(json_lines(trace)))
                      if event.get("type") == "turn.completed"), None) if trace.is_file() else None
        reviewers.append({**(usage or {}), "seconds": current["review_seconds"]})
        evidence.append({
            "after_gate": previous["gate"].relative_to(attempt).as_posix(),
            "repeated_review": current["review"].relative_to(attempt).as_posix(),
        })
    paired = sum(round_ is not None for round_ in rounds)
    return {
        "patch_handoffs": len(handoffs), "paired_rounds": paired, "repeated_rounds": len(evidence),
        "developer": rework_usage(developers, "cache_read_tokens") if paired else None,
        "review": rework_usage(reviewers, "cached_input_tokens") if paired else None,
        "evidence": evidence,
    }


def workflow_trace(attempt, delivery):
    ledger = attempt / ".runner.jsonl"
    if not ledger.is_file():
        ledger = attempt / "candidate/.runner.jsonl"
    checks = attempt / "checks"
    if not checks.is_dir():
        checks = attempt / "candidate/checks"
    events = [event for _, event in json_lines(ledger)] if ledger.is_file() else []
    developer = [event["wall_ms"] / 1000 for event in events
                 if event.get("event") == "result" and type(event.get("wall_ms")) is int]
    incomplete = sum(event.get("event") == "spawn" for event in events) - len(developer)
    if incomplete > 0:
        delivery["incomplete_developer_invocations"] = incomplete
    if developer:
        delivery["developer_invocations_seconds"] = developer
        elapsed = delivery.get("delivery_seconds")
        if incomplete <= 0 and elapsed is not None and elapsed >= sum(developer):
            delivery["outside_developer_seconds"] = round(elapsed - sum(developer), 3)
    reviews = [read(path) for path in (checks / "reviews").glob("*/usage.json")]
    if reviews:
        delivery["recorded_review_usage"] = {key: sum(row[key] for row in reviews)
                                             for key in ("input_tokens", "output_tokens")}
    delivery["review_tools"] = command_outputs((checks / "reviews").glob("*/codex.jsonl"), attempt)
    delivery["code_reviews"] = check_receipts(attempt, checks, "reviews/*/review.json")
    delivery["preflight_checks"] = check_receipts(attempt, checks, "preflight/*/verdict.json")
    delivery["development_checks"] = check_receipts(attempt, checks, "*/verdict.json")
    delivery["developer_training_commands"] = timed_development_commands(attempt)
    delivery["developer_startup"] = developer_startup(attempt)
    if delivery.get("verdict") != "running":
        if (rework := unchanged_device_rework(attempt, checks, events)) is not None:
            delivery["unchanged_after_device_busy"] = rework


def native_training_windows(logs):
    """Estimate launcher activity from the effective config write to the last log write."""
    intervals = []
    for log in logs:
        config = log.with_name("effective.yaml")
        if not config.is_file():
            continue
        start, end = config.stat().st_mtime_ns, log.stat().st_mtime_ns
        if end > start:
            intervals.append((start, end))
    observed_ns = 0
    previous_end = 0
    for start, end in sorted(intervals):
        observed_ns += max(0, end - max(start, previous_end))
        previous_end = max(previous_end, end)
    return len(intervals), round(observed_ns / 1_000_000_000, 3) if intervals else None


def summarize(attempt):
    record_path = attempt / "record.json"
    record = read(record_path) if record_path.is_file() else {}
    diagnostic = (record.get("verification") or {}).get("diagnostic") or {}
    arm = attempt.parents[1].name
    traces = ((attempt / "codex-trace").glob("*.jsonl") if arm == "mindspeed-workflow"
              else [attempt / "candidate.stdout.log"])
    training_logs = list((attempt / "candidate/training-runs").glob("*/training.log"))
    timed_logs, training_seconds = native_training_windows(training_logs)
    result = {
        "attempt": attempt.as_posix(), "task": attempt.parents[2].name, "arm": arm,
        "verdict": record.get("verdict", "running"),
        "verification_code": diagnostic.get("code"),
        "delivery_seconds": (record.get("execution") or {}).get("duration_seconds"),
        "replay_seconds": (record.get("verifier_execution") or {}).get("duration_seconds"),
        "usage": usage_totals(record.get("usage") or {}),
        "candidate_tools": command_outputs(traces, attempt),
        "archived_native_training_logs": len(training_logs),
        "timed_native_training_logs": timed_logs,
        "observed_native_training_window_seconds": training_seconds,
    }
    if arm == "mindspeed-workflow":
        workflow_trace(attempt, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", nargs="+", type=Path, help="CapEval run directories containing trials/")
    args = parser.parse_args()
    attempts = (path for root in args.runs for path in sorted((root / "trials").glob("*/*/*/attempt-*"))
                if path.is_dir())
    print(json.dumps([summarize(attempt) for attempt in attempts], indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
