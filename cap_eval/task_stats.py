"""Describe independent repetitions without pairing samples by their ordinal number."""

from collections import Counter, defaultdict
from statistics import median


def delivery(result):
    if result["verdict"] != "pass":
        return None
    timing = result.get("timing", {})
    if timing.get("candidate_status") == "exited" and timing.get("candidate_returncode") == 0:
        return "clean"
    if timing.get("candidate_status") in ("timeout", "start_error") or timing.get("candidate_returncode") not in (0, None):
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
        if row["verdict"] == "pass" and isinstance(metrics_row, dict):
            for key, value in metrics_row.items():
                if type(value) in (int, float):
                    metrics[key].append(value)
    return {"planned": len(rows), "valid": valid, "passed": passes, "clean_passes": health["clean"],
            "degraded_passes": health["degraded"], "unknown_delivery_passes": health["unknown"],
            "pass_rate": passes / valid if valid else None, "flaky": 0 < passes < valid,
            "median_seconds": median(seconds) if seconds else None,
            "metrics": {key: {"median": median(values), "measured": len(values)} for key, values in metrics.items()}}


def task_difference(left, right):
    if not left["valid"] or not right["valid"] or left["planned"] != left["valid"] or right["planned"] != right["valid"]:
        return "incomplete", None
    delta = right["pass_rate"] - left["pass_rate"]
    direction = "improved" if delta > 0 else "regressed" if delta < 0 else "unchanged"
    return direction, round(100 * delta, 4)
