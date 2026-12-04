"""Descriptive single-run comparison; never weaken formal evidence gates."""
from math import isfinite


def finite(value):
    return type(value) in (int, float) and isfinite(value) and value >= 0


def single_run_decision(candidates, comparisons, *, model_expected=False):
    rows = []
    for c in candidates:
        resources = c["all_attempts"]
        usage = resources["usage"]
        rows.append({"id": c["id"], "passed": c["passed_runs"], "valid": c["valid_runs"],
                     "planned": c["planned_runs"], "tokens": usage["total_tokens"],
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
    def leaders(key, enabled, best):
        if not enabled:
            return []
        value = best(r[key] for r in rows)
        return [r["id"] for r in rows if r[key] == value]
    result = {"rows": rows, "grade": grade, "model_expected": model_expected,
              "completion_leaders": leaders("passed", comparable, max),
              "token_leaders": leaders("tokens", token_comparable, min),
              "time_leaders": leaders("seconds", time_comparable, min),
              "overall_winners": [], "status": "insufficient", "limitations": limits}
    if len(rows) < 2:
        result["status"] = "single_candidate"
    elif comparable and not any(r["passed"] for r in rows):
        result.update(status="no_success", completion_leaders=[])
    elif comparable and sum(r["passed"] > 0 for r in rows) == 1:
        # A failed delivery is not a more efficient successful solution.
        result.update(status="only_success", overall_winners=[r["id"] for r in rows if r["passed"] > 0])
    elif comparable and time_comparable and (not model_expected or token_comparable):
        # All attempts (including fails and infrastructure retries), candidate only.
        def vector(r):
            return (-r["passed"], r["seconds"], *([r["tokens"]] if model_expected else []))
        vectors = {r["id"]: vector(r) for r in rows if r["passed"] > 0}
        def no_worse(a, b):
            return all(x <= y for x, y in zip(a, b))
        if len(set(vectors.values())) == 1:
            result.update(status="tie" if len(vectors) == len(rows) else "winner", overall_winners=list(vectors))
        else:
            winners = [name for name, value in vectors.items()
                       if all(no_worse(value, other_value) for other_value in vectors.values())]
            result.update(status="winner" if winners else "tradeoff", overall_winners=winners)
    return result


def decision_text(result):
    status = result["status"]
    leaders = ", ".join(result["completion_leaders"])
    prefix = f"Completion leader: {leaders}; " if leaders else ""
    if status == "only_success":
        return "Only successful candidate: " + ", ".join(result["overall_winners"])
    if status == "no_success":
        return "No candidate completed any trial"
    if status == "winner":
        return prefix + "Observed overall winner: " + ", ".join(result["overall_winners"])
    if status == "tie":
        return prefix + "Observed tie"
    if status == "tradeoff":
        return prefix + "Trade-off: no successful candidate dominates every measured dimension"
    if status == "single_candidate":
        return "Only one candidate; no comparison"
    return prefix + "No overall winner: incomplete or incompatible evidence"
