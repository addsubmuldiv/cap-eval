"""Describe independent repetitions without pairing samples by their ordinal number."""

from collections import Counter, defaultdict
from decimal import Decimal
from math import comb, isfinite, sqrt
from statistics import median


def delivery(result):
    if result["verdict"] != "pass":
        return None
    timing = result.get("timing", {})
    if timing.get("candidate_status") == "completed" or (
            timing.get("candidate_status") == "exited" and timing.get("candidate_returncode") == 0):
        return "clean"
    if timing.get("candidate_status") in ("timeout", "start_error", "agent_error", "interrupted") or timing.get("candidate_returncode") not in (0, None):
        return "degraded"
    return "unknown"


def task_sample(rows):
    counts = Counter(r["verdict"] for r in rows)
    passes = counts["pass"]
    valid = passes + counts["fail"]
    health = Counter(delivery(r) for r in rows if r["verdict"] == "pass")
    seconds = [r["timing"]["candidate_seconds"] for r in rows
               if delivery(r) == "clean" and r["timing"].get("candidate_seconds") is not None]
    metrics = defaultdict(list)
    for row in rows:
        metrics_row = row.get("metrics")
        if row["verdict"] in ("pass", "fail") and isinstance(metrics_row, dict):
            for key, value in metrics_row.items():
                if type(value) in (int, float) and isfinite(value):
                    metrics[key].append(value)
    interval = None
    if valid:
        rate, z = passes / valid, 1.959963984540054
        scale = 1 + z*z / valid
        center = (rate + z*z / (2*valid)) / scale
        radius = z * sqrt((rate*(1-rate) + z*z / (4*valid)) / valid) / scale
        interval = [max(0, center-radius), min(1, center+radius)]
    repeat_rates = {str(k): {"pass_at_k": 1 - comb(valid-passes, k)/comb(valid, k),
                             "pass_all_k": comb(passes, k)/comb(valid, k)}
                    for k in range(1, min(valid, 3)+1)} if valid == len(rows) else {}
    return {"planned": len(rows), "valid": valid, "passed": passes, "clean_passes": health["clean"],
            "degraded_passes": health["degraded"], "unknown_delivery_passes": health["unknown"],
            "pass_rate": passes / valid if valid else None, "flaky": 0 < passes < valid,
            "timed_clean_passes": len(seconds),
            "median_seconds": median(seconds) if seconds and len(seconds) == health["clean"] else None,
            "wilson_95": interval, "repeat_rates": repeat_rates,
            "metrics": {key: {"median": median(values), "measured": len(values)} for key, values in metrics.items()}}


def task_difference(left, right):
    if not left["valid"] or not right["valid"] or left["planned"] != left["valid"] or right["planned"] != right["valid"]:
        return "incomplete", None
    delta = right["pass_rate"] - left["pass_rate"]
    direction = "improved" if delta > 0 else "regressed" if delta < 0 else "unchanged"
    return direction, round(100 * delta, 4)


def metric_changes(directions, left, right, controlled):
    result = {}
    for name, direction in directions.items():
        samples = [arm["metrics"].get(name, {}) for arm in (left, right)]
        before, after = (s.get("median") for s in samples)
        complete = all(arm["valid"] > 0 and arm["valid"] == arm["planned"] == sample.get("measured")
                       for arm, sample in zip((left, right), samples))
        comparable = controlled and direction in ("higher", "lower")
        change = "incomplete" if comparable else "unassessed"
        if comparable and complete:
            if before == after:
                change = "unchanged"
            else:
                change = "improved" if (after > before) == (direction == "higher") else "regressed"
        result[name] = {"direction": direction, "baseline_median": before, "candidate_median": after,
                        "baseline_measured": samples[0].get("measured", 0), "candidate_measured": samples[1].get("measured", 0),
                        "baseline_planned": left["planned"], "candidate_planned": right["planned"], "change": change}
    return result


def task_sign_test(rows):
    """Two-sided exact sign test on task-level pass rates. Tied tasks do not vote."""
    if not rows or any(r["evidence_grade"] != "controlled" or r["change"] not in ("improved", "regressed", "unchanged")
                       or not r.get("baseline_planned") or r["baseline_planned"] != r.get("candidate_planned")
                       for r in rows):
        return None
    counts = Counter(r["change"] for r in rows)
    up, down = counts["improved"], counts["regressed"]
    n = up + down
    if not n:
        return None
    tail = sum(comb(n, i) for i in range(min(up, down) + 1))
    return {"improved_tasks": up, "regressed_tasks": down, "tied_tasks": counts["unchanged"],
            "p_two_sided": min(1.0, 2 * tail / (1 << n))}


def pareto_outcome(row, left, right):
    metrics = row.get("metric_changes", {}).values()
    if (row["evidence_grade"] != "controlled" or row["meter_limitations"] or row["cost_delta"] is None
            or row["change"] in ("incomplete", "unassessed")
            or any(m["change"] in ("incomplete", "unassessed") for m in metrics)):
        return "insufficient_evidence"
    currency = row["cost_delta"]["currency"]
    sides = []
    for arm in (left, right):
        total, stats = arm["all_attempts"], arm["outcomes"]
        costs = total["cost_per_pass"] or {}
        if currency not in costs or total["seconds_per_pass"] is None or stats["unknown_delivery_passes"]:
            return "insufficient_evidence"
        sides.append((stats["pass_rate"], stats["clean_passes"] / stats["valid"],
                      -Decimal(costs[currency]), -total["seconds_per_pass"]))
    changes = [(b > a) - (b < a) for a, b in zip(*sides)]
    changes.extend({"improved": 1, "unchanged": 0, "regressed": -1}[m["change"]] for m in metrics)
    if not any(changes):
        return "tied"
    if min(changes) >= 0:
        return "candidate_dominates"
    if max(changes) <= 0:
        return "baseline_dominates"
    return "tradeoff"


def merge_evidence(rows, left, right):
    controlled = [r for r in rows if r["evidence_grade"] == "controlled" and r["change"] not in ("incomplete", "unassessed")]
    validated = {r["task_id"] for r in controlled}
    unassessed = [r["task_id"] for r in rows if r["task_id"] not in validated]
    pass_regressions = [r["task_id"] for r in controlled if r["change"] == "regressed"]
    metric_regressions, missing, degraded, small = {}, [], [], []
    for row in controlled:
        name = row["task_id"]
        changes = row.get("metric_changes", {})
        worsened = [key for key, item in changes.items() if item["change"] == "regressed"]
        if worsened:
            metric_regressions[name] = worsened
        if any(item["change"] in ("incomplete", "unassessed") for item in changes.values()):
            missing.append(name)
        old, new = left[name]["outcomes"], right[name]["outcomes"]
        if min(old["valid"], new["valid"]) < 2:
            small.append(name)
        if (old["passed"] and new["passed"]
                and new["degraded_passes"] / new["passed"] > old["degraded_passes"] / old["passed"]):
            degraded.append(name)
    regressions = sorted(set(pass_regressions) | metric_regressions.keys())
    if regressions:
        status = "observed_regressions"
    elif degraded:
        status = "degraded_delivery"
    elif unassessed:
        status = "insufficient_evidence"
    elif missing:
        status = "incomplete_metrics"
    elif small:
        status = "single_trial"
    elif any(r["pareto"] == "insufficient_evidence" for r in rows):
        status = "incomplete_efficiency"
    else:
        status = "no_observed_regressions"
    return {"status": status, "regressions": regressions, "pass_rate_regressions": pass_regressions,
            "metric_regressions": metric_regressions, "incomplete_metric_tasks": missing, "unassessed_tasks": unassessed,
            "single_trial_tasks": small, "degraded_delivery_tasks": degraded,
            "pareto": {r["task_id"]: r["pareto"] for r in rows}, "task_sign_test": task_sign_test(rows)}
