"""Independent observed metric ranks; never select a candidate or combine metrics."""
from math import isfinite


def finite(value):
    return type(value) in (int, float) and isfinite(value) and value >= 0


def single_run_decision(candidates, comparisons, *, model_expected=False):
    rows = []
    for c in candidates:
        resources = c["all_attempts"]
        usage = resources["usage"]
        rows.append({"id": c["id"], "passed": c["passed_runs"], "valid": c["valid_runs"],
                     "planned": c["planned_runs"], "tasks_passed": c.get("passed_tasks", c["passed_runs"]),
                     "tasks_planned": c.get("task_count", c["planned_runs"]), "tokens": usage["total_tokens"],
                     "observed_tokens": usage["observed_total_tokens"] if usage["by_model"] else None,
                     "models": sorted(usage["by_model"]), "unconfirmed_models": usage.get("unconfirmed_models", []),
                     "seconds": resources["seconds"], "observed_seconds": resources["observed_seconds"],
                     "attempts": resources["attempts"], "tokens_per_pass": resources["tokens_per_pass"]})
    grade = ("incompatible" if any(c["evidence_grade"] == "incompatible" for c in comparisons)
             else "exploratory" if any(c["evidence_grade"] == "exploratory" for c in comparisons)
             else "controlled" if comparisons else "not_compared")
    model_expected = bool(model_expected or any(r["models"] for r in rows))
    complete = len(rows) > 1 and all(r["valid"] == r["planned"] and r["planned"] > 0 for r in rows)
    comparable = complete and grade != "incompatible" and len({r["planned"] for r in rows}) == 1
    tokens_complete = comparable and model_expected and all(finite(r["tokens"]) for r in rows)
    same_models = len({tuple(r["models"]) for r in rows}) == 1
    token_comparable = tokens_complete and same_models
    time_comparable = comparable and all(finite(r["seconds"]) for r in rows)
    limits = []
    if len(rows) > 1 and not complete:
        limits.append("incomplete_trials")
    if grade == "incompatible":
        limits.append("incompatible_conditions")
    if grade == "exploratory":
        limits.append("exploratory_evidence")
    if model_expected and not tokens_complete:
        limits.append("incomplete_tokens")
    if tokens_complete and not same_models:
        limits.append("different_models")
    if model_expected and any(r["unconfirmed_models"] for r in rows):
        limits.append("unconfirmed_models")
    if comparable and not time_comparable:
        limits.append("incomplete_time")
    # Competition ranks (1, 1, 3) in each independent metric. No composite score.
    def rank(key, enabled, reverse=False):
        if not enabled:
            return {}
        values = sorted((r[key] for r in rows), reverse=reverse)
        return {r["id"]: values.index(r[key]) + 1 for r in rows}

    ranks = {"passed_tasks": rank("tasks_passed", comparable, True),
             "passed_runs": rank("passed", comparable, True),
             "tokens": rank("tokens", token_comparable),
             "seconds": rank("seconds", time_comparable)}
    return {"rows": rows, "grade": grade, "model_expected": model_expected,
            "ranks": ranks, "limitations": limits,
            "status": "single_candidate" if len(rows) < 2 else "observed" if comparable else "limited",
            # Historical field names retained for machine-readable consumers; these are extrema only.
            "completion_leaders": [r["id"] for r in rows if ranks["passed_runs"].get(r["id"]) == 1],
            "token_leaders": [r["id"] for r in rows if ranks["tokens"].get(r["id"]) == 1],
            "time_leaders": [r["id"] for r in rows if ranks["seconds"].get(r["id"]) == 1]}


def decision_text(result):
    if result["rows"] and not any(r["passed"] for r in result["rows"]):
        return "Observed metrics: no observed passing trials; resource totals are raw consumption, not successful-delivery efficiency"
    parts = []
    for label, key in (("Most passed trials", "completion_leaders"), ("Lowest raw total tokens", "token_leaders"),
                       ("Lowest raw total time", "time_leaders")):
        if names := result[key]:
            parts.append(f"{label}: {', '.join(names)}")
    return "Observed metrics: " + "; ".join(parts) if parts else "Observed metrics: insufficient comparable data for ranks"
