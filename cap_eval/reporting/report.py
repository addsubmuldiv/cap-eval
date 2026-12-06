from __future__ import annotations

from collections import Counter, defaultdict
from decimal import Decimal
from itertools import combinations

from ..diagnostics import normalize_candidate_diagnostics
from ..metrics import verifier_metrics
from .failures import failure, plain_cell
from ..execution.failure_analysis import saved_analysis
from math import inf
from pathlib import Path, PurePosixPath
import re
import sys

from .conditions import assess, task_conditions, usage_models
from ..accounting.pricing import configured_model_estimate, cost_change, summarize_pricing
from ..storage import EvalError, json_digest, read_json, write_json, write_text
from .task_stats import (delivery, exploratory_merge_evidence, merge_evidence, metric_changes, pareto_outcome,
                         task_difference, task_sample)
from ..accounting.usage import CACHE_FIELDS, INPUT_COMPONENTS, TOKEN_FIELDS, decimal_text
from ..execution.trials import VALID_VERDICTS, Attempt, Slot, read_attempts, slots
from ..planning.project_config import DEFAULT_AGENT_ID

OUTSIDE_EXECUTION_SCOPE = "未被 --only 选中"


def summarize_usage(usage: list[dict], expected: int | None = None) -> dict:
    by_model = {}
    models, unconfirmed = set(), set()
    coverage = dict.fromkeys(("complete", "partial", "unknown"), 0)
    for measurement in usage:
        coverage[measurement["coverage"]] += 1
        observed_ids, fallback_ids = usage_models(measurement)
        models.update(observed_ids)
        unconfirmed.update(fallback_ids)
        for model, tokens in measurement["by_model"].items():
            counts = by_model.setdefault(model, dict.fromkeys(TOKEN_FIELDS, 0))
            for field in TOKEN_FIELDS:
                counts[field] += tokens[field]
            if details := tokens.get("cache"):
                cache = counts.setdefault("cache", dict.fromkeys(CACHE_FIELDS, 0))
                for field in CACHE_FIELDS:
                    cache[field] += details[field]
        for sample in measurement.get("observations", []):
            counts = by_model.get(sample["model"])
            if counts is None:
                continue
            parts = counts.setdefault("input_breakdown", {})
            if sample.get("cache_write_input_tokens") is not None and sample.get("input_tokens") is not None:
                parts["write_measured_input_tokens"] = parts.get("write_measured_input_tokens", 0) + sample["input_tokens"]
            for field in INPUT_COMPONENTS:
                if sample.get(field) is not None:
                    parts[field] = parts.get(field, 0) + sample[field]
    for tokens in by_model.values():
        if cache := tokens.get("cache"):
            measured = cache["measured_input_tokens"]
            cache["hit_rate_percent"] = round(100 * cache["read_input_tokens"] / measured, 4) if measured else None
    observed = sum(tokens[field] for tokens in by_model.values() for field in TOKEN_FIELDS)
    required = len(usage) if expected is None else expected
    return {
        "coverage": coverage,
        "observed_total_tokens": observed,
        "total_tokens": observed if required > 0 and coverage["complete"] == required else None,
        "by_model": by_model,
        "observed_models": sorted(models), "unconfirmed_models": sorted(unconfirmed),
    }


def add_pricing(summary: dict, usage: list[dict], prices: dict | None, *, expected: int | None = None) -> dict:
    if prices is not None or any(measurement.get("reported_amounts") for measurement in usage):
        summary["pricing"] = summarize_pricing(usage, prices, expected=expected)
    return summary


def attempts_costs(attempt_lists: list[list[Attempt]], prices: dict | None = None) -> dict:
    effective = [attempts[-1] for attempts in attempt_lists if attempts]
    all_attempts = [attempt for attempts in attempt_lists for attempt in attempts]
    def usage(attempts):
        return [attempt.record["usage"] for attempt in attempts]

    verifier = [attempt.record["verifier_usage"] for attempt in all_attempts if attempt.record.get("verifier_usage") is not None]
    groups = {
        "effective_judged": usage([attempt for attempt in effective if attempt.verdict in VALID_VERDICTS]),
        "pending": usage([attempt for attempt in effective if attempt.verdict == "pending"]),
        "infrastructure_attempts": usage([attempt for attempt in all_attempts if attempt.verdict == "infra_error"]),
        "verifier": verifier,
        "observed_total": [*usage(all_attempts), *verifier],
    }
    return {name: add_pricing(summarize_usage(group), group, prices) for name, group in groups.items()}


def duration_seconds(execution, field="duration_seconds") -> int | float | None:
    seconds = execution.get(field) if isinstance(execution, dict) else None
    return seconds if type(seconds) in (int, float) and 0 <= seconds < inf else None


def summarize_duration(records: list[dict], phase: str) -> dict:
    values = [trial_timing(record)["candidate_seconds"] if phase == "execution" else duration_seconds(record.get(phase))
              for record in records]
    measured = [value for value in values if value is not None]
    return {"measured_runs": len(measured), "observed_seconds": round(sum(measured), 3) if measured else None}


def adapter_wall_clock(execution):
    if execution.get("duration_scope") == "adapter_wall":
        return True
    # Older archives predate duration_scope. Identify host-adapter invocations strictly
    # through the isolated CapEval adapter launcher rather than specific benchmark scripts.
    argv = execution.get("argv")
    if not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv) or len(argv) < 3:
        return False
    interpreter = PurePosixPath(argv[0].replace("\\", "/")).name
    if not re.fullmatch(r"python(?:3(?:\.\d+)?)?(?:\.exe)?", interpreter, re.IGNORECASE):
        return False
    args = argv[2:] if argv[1] == "-I" else argv[1:]
    script = args[0].replace("\\", "/")
    if script.endswith(("/cap_eval/adapters/adapter_contract.py", "/cap_eval/adapter_contract.py")):
        return len(args) >= 3 and args[2] == "candidate"
    return False


def trial_timing(record: dict) -> dict:
    execution = record.get("execution")
    execution = execution if isinstance(execution, dict) else {}
    measured = duration_seconds(execution, "agent_wall_seconds")
    adapter_clock = adapter_wall_clock(execution)
    wall = duration_seconds(execution)
    timing = {
        "candidate_seconds": measured if measured is not None or adapter_clock else wall,
        "candidate_status": execution.get("status"),
        "candidate_returncode": execution.get("returncode"),
        "verifier_seconds": duration_seconds(record.get("verifier_execution")),
    }
    if measured is not None or adapter_clock:
        timing.update(agent_wall_seconds=measured, setup_seconds=duration_seconds(execution, "setup_seconds"),
                      teardown_seconds=duration_seconds(execution, "teardown_seconds"), adapter_wall_seconds=wall)
    if adapter_clock:
        timing["duration_scope"] = "adapter_wall"
    request_timing = (record.get("usage") or {}).get("request_timing", {})
    if request_timing.get("model_wait_seconds") is not None:
        timing["llm_wait_seconds"] = request_timing["model_wait_seconds"]
    return timing


def resource_summary(attempt_lists, prices, passed, fully_judged):
    attempts = [attempt for values in attempt_lists for attempt in values]
    usages = [attempt.record["usage"] for attempt in attempts]
    expected = len(usages) + sum(not values for values in attempt_lists)
    usage = summarize_usage(usages, expected)
    pricing = summarize_pricing(usages, prices, expected=expected)
    costs = (pricing["estimated"] or {}).get("total")
    prelaunch = [a for a in attempts if confirmed_prelaunch(a.record)]
    times = [0 if confirmed_prelaunch(a.record) else trial_timing(a.record)["candidate_seconds"] for a in attempts]
    prelaunch_times = [duration_seconds(a.record.get("execution")) for a in prelaunch]
    prelaunch_seconds = round(sum(prelaunch_times), 3) if all(t is not None for t in prelaunch_times) else None
    measured = [value for value in times if value is not None]
    observed = round(sum(measured), 3) if measured else None
    elapsed = observed if len(measured) == expected else None
    denominator = passed if fully_judged and passed else None
    return {"attempts": len(attempts), "infra_attempts": sum(a.verdict == "infra_error" for a in attempts),
            "usage": usage, "pricing": pricing, "seconds": elapsed,
            "timed_attempts": len(measured), "observed_seconds": observed,
            "prelaunch_attempts": len(prelaunch), "prelaunch_seconds": prelaunch_seconds,
            "tokens_per_pass": round(usage["total_tokens"] / denominator, 2) if denominator and usage["total_tokens"] is not None else None,
            "cost_per_pass": {c: decimal_text(Decimal(v) / denominator) for c, v in costs.items()} if denominator and costs else None,
            "seconds_per_pass": round(elapsed / denominator, 3) if denominator and elapsed is not None else None}


def skill_activity(records):
    receipts = [r["activation"] for r in records if isinstance(r.get("activation"), dict)]
    selected = [r for r in receipts if r.get("trigger_status") == "confirmed" and type(r.get("invocations")) is int]
    benchflow = [r["invocations"] for r in receipts if r.get("source") == "benchflow" and type(r.get("invocations")) is int]
    return {"trials": len(records), "installed_trials": sum(bool(r.get("installation")) for r in receipts),
            "confirmed_trials": len(selected), "confirmed_invocations": sum(r["invocations"] for r in selected),
            "unconfirmed_trials": len(records) - len(selected),
            "benchflow_measured_trials": len(benchflow), "benchflow_invocations": sum(benchflow)}


def skill_note(stats):
    if not stats["trials"]:
        return "尚无 Skill 执行记录。"
    note = f"已记录的 {stats['trials']} 轮中，{stats['installed_trials']} 轮有安装回执。"
    if stats["confirmed_trials"]:
        note += f"{stats['confirmed_trials']} 轮确认调用了所选 Skill，共确认 {stats['confirmed_invocations']} 次。"
        if stats.get("unconfirmed_trials", stats["trials"] - stats["confirmed_trials"]):
            note += "其余轮次未获调用确认，已确认次数不是总调用次数。"
    else:
        note += "所选 Skill 的调用次数未跟踪或未获确认，不能据此认定未调用。"
    if stats["benchflow_measured_trials"]:
        note += f"BenchFlow 另在 {stats['benchflow_measured_trials']} 轮中记录了共 {stats['benchflow_invocations']} 次技能调用。"
    return note


def candidate_summary(candidate: dict, trials: dict[Slot, list[Attempt]], prices: dict | None = None) -> dict:
    by_slot = {slot: attempts for slot, attempts in trials.items() if slot.candidate_id == candidate["id"]}
    effective = [(slot, attempts[-1]) for slot, attempts in by_slot.items() if attempts]
    counts = Counter(attempt.verdict for _, attempt in effective)
    judged_usage = [attempt.record["usage"] for _, attempt in effective if attempt.verdict in VALID_VERDICTS]
    usage = summarize_usage(judged_usage, expected=len(by_slot))
    total = usage["total_tokens"]
    passed = counts["pass"]
    all_costs = resource_summary(list(by_slot.values()), prices, passed, len(judged_usage) == len(by_slot))
    usage["effective_tokens_per_pass"] = round(total / passed, 2) if total is not None and passed else None
    usage["tokens_per_pass"] = all_costs["tokens_per_pass"]
    records = [attempt.record for _, attempt in effective]
    by_task = defaultdict(list)
    for slot, attempts in by_slot.items():
        last = attempts[-1] if attempts else None
        by_task[slot.task_id].append({"verdict": last.verdict if last else "missing",
                                     "timing": trial_timing(last.record) if last else {}})
    per_task = [task_sample(rows) for rows in by_task.values()]
    measured = [s["pass_rate"] for s in per_task if s["valid"] == s["planned"]]
    return add_pricing({
        "id": candidate["id"],
        "requested_model": candidate.get("model"),
        "all_attempts": all_costs,
        "passed_usage": summarize_usage([a.record["usage"] for _, a in effective if a.verdict == "pass"]),
        "artifact_ref": candidate["artifact_ref"],
        "skill_activity": skill_activity(records),
        **{key: candidate[key] for key in ("kind", "harness", "trigger_mode") if key in candidate},
        "stability": {"fully_judged_tasks": len(measured), "mean_pass_at_1": sum(measured) / len(measured) if measured else None,
                      "all_repeats_passed": sum(s["passed"] == s["planned"] for s in per_task),
                      "flaky_tasks": sum(s["flaky"] for s in per_task),
                      "clean_passes": sum(s["clean_passes"] for s in per_task)},
        "task_count": len({slot.task_id for slot in by_slot}),
        "passed_tasks": len({slot.task_id for slot, attempt in effective if attempt.verdict == "pass"}),
        "planned_runs": len(by_slot),
        "valid_runs": passed + counts["fail"],
        "passed_runs": passed,
        "failed_runs": counts["fail"],
        "pending_runs": counts["pending"],
        "infra_error_runs": counts["infra_error"],
        "verification_error_runs": counts["verification_error"],
        "missing_runs": len(by_slot) - len(effective),
        "usage": usage,
        "timing": {"candidate": summarize_duration(records, "execution"),
                   "verifier": summarize_duration(records, "verifier_execution")},
        "costs": attempts_costs(list(by_slot.values()), prices),
    }, judged_usage, prices, expected=len(by_slot))


def confirmed_prelaunch(record):
    return (record.get("source") == "run" and record.get("verdict") == "infra_error"
            and (record.get("execution") or {}).get("candidate_started") is False)


def attempt_conditions(record, task=None):
    verification = record["verification"] if isinstance(record.get("verification"), dict) else {}
    result = {
        "repeat": record["repeat"],
        "verdict": (record.get("judgment") or record)["verdict"],
        "source": (record.get("judgment") or record)["source"],
        "isolation": record.get("isolation") or verification.get("isolation"),
        "evidence_trust": verification.get("evidence_trust"),
        "metrics": verifier_metrics(task or {}, verification),
        "jobs": record.get("jobs"), "usage": record["usage"], "timing": trial_timing(record),
    }
    if verification.get("agent_started"):
        result["reviewer_usage"] = record.get("verifier_usage")
    if record.get("resource_allocation"):
        result["resource_allocation"] = record["resource_allocation"]
    return result


def matrix_rows(run_dir: Path, trials: dict[Slot, list[Attempt]], prices: dict | None = None,
                tasks: dict | None = None) -> list[dict]:
    rows = {}
    for slot, attempts in trials.items():
        results = rows.setdefault((slot.task_id, slot.repeat), {})
        if not attempts:
            results[slot.candidate_id] = {"verdict": "missing", "attempts": 0}
            continue
        attempt = attempts[-1]
        record = attempt.record
        path = attempt.path.relative_to(run_dir)
        judgment = record.get("judgment")
        evidence = [*record["evidence"], *(judgment["evidence"] if judgment else [])]
        execution = record.get("execution")
        diagnostics = execution.get("diagnostics") if isinstance(execution, dict) else None
        verification = record.get("verification")
        metric_warnings = verification.get("metric_warnings") if isinstance(verification, dict) else None
        warnings = [item for item in metric_warnings if isinstance(item, str)] if isinstance(metric_warnings, list) else []
        for stage in (record, execution, record.get("verifier_execution")):
            if isinstance(stage, dict):
                warnings.extend(stage[key] for key in ("cleanup_error", "post_execution_error")
                                if isinstance(stage.get(key), str))
        why = failure(record)
        if why and (analysis := saved_analysis(attempt.path, record)) and analysis["status"] == "explained":
            why["analysis"] = {**analysis, "evidence": [
                {**item, "record_path": (path / item["file"]).as_posix()} for item in analysis["evidence"]
            ]}
        results[slot.candidate_id] = add_pricing({
            **attempt_conditions(record, (tasks or {}).get(slot.task_id)),
            "failure": why,
            "diagnostics": normalize_candidate_diagnostics(diagnostics),
            **({"warnings": list(dict.fromkeys(warnings))} if warnings else {}),
            "attempts": len(attempts),
            "attempt": record["attempt"],
            "reason": judgment.get("reason") if judgment else record.get("reason"),
            "activation": record.get("activation"),
            "prompt_sha256": record.get("prompt_sha256"),
            "effective_prompt_sha256": record.get("effective_prompt_sha256"),
            "record": (path / ("judgment.json" if judgment else "record.json")).as_posix()
            if (attempt.path / "record.json").exists() else None,
            "workspace": (path / "workspace").as_posix()
            if (attempt.path / "workspace").is_dir() and not (attempt.path / "workspace").is_symlink() else None,
            "evidence": [(path / name).as_posix() for name in evidence],
        }, [record["usage"]], prices)
    return [{"task_id": task_id, "repeat": repeat, "results": results} for (task_id, repeat), results in rows.items()]


def task_evidence(manifest, task, rows, attempt_lists, prices):
    displayed_only = task.get("metric_display", {}).keys() - task.get("metrics", {}).keys()
    if displayed_only:
        statistical_rows = [{**row, "metrics": {key: value for key, value in row.get("metrics", {}).items()
                                               if key not in displayed_only}} for row in rows]
    else:
        statistical_rows = rows
    outcomes = task_sample(statistical_rows)
    outcomes["skill_activity"] = skill_activity([row for row in rows if row["verdict"] != "missing"])
    usages = [row["usage"] for row in rows if row["verdict"] in VALID_VERDICTS]
    attempts = [attempt_conditions(a.record) for values in attempt_lists for a in values
                if not confirmed_prelaunch(a.record)]
    conditions = task_conditions(manifest, task, rows, prices, attempts)
    return {"conditions": conditions, "fingerprint": json_digest(conditions), "outcomes": outcomes,
            "usage": summarize_usage(usages, expected=len(rows)),
            "pricing": summarize_pricing(usages, prices, expected=len(rows)),
            "passed_usage": summarize_usage([r["usage"] for r in rows if r["verdict"] == "pass"]),
            "all_attempts": resource_summary(attempt_lists, prices, outcomes["passed"], outcomes["valid"] == len(rows)),
            "records": [row.get("record") for row in rows]}


def compare_task_evidence(name, left, right, same_prices, exploratory):
    compatible = left is not None and right is not None
    hard, gaps = assess(left["conditions"], right["conditions"]) if compatible else (["missing_task"], [])
    meter = sorted({g for arm in (left, right) if arm for g in arm["conditions"]["meter_limitations"]})
    grade = "incompatible" if hard else "exploratory" if gaps else "controlled"
    row = {"task_id": name, "incompatible": hard, "limitations": gaps, "meter_limitations": meter,
           "evidence_grade": grade, "change": "unassessed", "pass_delta_pp": None, "metric_changes": {},
           "token_delta": None, "cost_delta": None, "effective_token_delta": None, "effective_cost_delta": None}
    if compatible:
        old, new = left["outcomes"], right["outcomes"]
        row.update(baseline_planned=old["planned"], candidate_planned=new["planned"])
        if left["conditions"]["metrics"] == right["conditions"]["metrics"]:
            row["metric_changes"] = metric_changes(left["conditions"]["metrics"], old, new, grade == "controlled",
                                                   exploratory=exploratory and grade == "exploratory")
        if not hard and (not gaps or exploratory):
            row["change"], row["pass_delta_pp"] = task_difference(old, new)
        if row["change"] not in ("unassessed", "incomplete") and old["planned"] == new["planned"]:
            for first, second, prefix in ((left, right, "effective_"), (left["all_attempts"], right["all_attempts"], "")):
                a, b = first["usage"], second["usage"]
                if ("actual_model_unconfirmed" not in meter
                        and a["observed_models"] == b["observed_models"]
                        and ("client_metering" not in meter or exploratory)
                        and None not in (a["total_tokens"], b["total_tokens"])):
                    row[prefix + "token_delta"] = b["total_tokens"] - a["total_tokens"]
                if (same_prices and "actual_model_unconfirmed" not in meter
                        and (not (set(meter) - {"timing_unrecorded"}) or exploratory)):
                    totals = [(e["pricing"]["estimated"] or {}).get("total") for e in (first, second)]
                    row[prefix + "cost_delta"] = cost_change(*totals)
    row["pareto"] = pareto_outcome(row, left, right)
    if exploratory and grade == "exploratory":
        row["exploratory_pareto"] = pareto_outcome(row, left, right, exploratory=True)
    return row


def summarize_paired_timing(durations: list[tuple[int | float, int | float]], *, complete: bool = True) -> dict:
    baseline = candidate = delta = savings = None
    if durations and complete:
        baseline_values, candidate_values = zip(*durations)
        baseline = round(sum(baseline_values), 3)
        candidate = round(sum(candidate_values), 3)
        delta = round(candidate - baseline, 3)
        savings = round(-delta / baseline * 100, 4) if baseline else None
    return {
        "measured_pairs": len(durations), "baseline_seconds": baseline, "candidate_seconds": candidate,
        "delta_seconds": delta, "savings_percent": savings,
    }


def observed_pair_outcomes(matrix, a, b):
    """Describe same-task/same-repeat verdicts without asserting controlled comparability."""
    labels = {("pass", "pass"): "both_pass", ("pass", "fail"): "only_a_pass",
              ("fail", "pass"): "only_b_pass", ("fail", "fail"): "both_fail"}
    groups = {label: [] for label in (*labels.values(), "unpaired")}
    for row in matrix:
        left, right = (row["results"][arm]["verdict"] for arm in (a, b))
        groups[labels.get((left, right), "unpaired")].append(
            {"task_id": row["task_id"], "repeat": row["repeat"], "a_verdict": left, "b_verdict": right})
    return groups


def comparison_reference(manifest):
    """Honor the explicit reference or the stable (including historical) baseline ID.

    Do not infer a baseline from declaration order or from an arbitrary candidate name.
    """
    candidates = manifest["candidates"]
    explicit = manifest.get("quickstart", {}).get("reference")
    if explicit is not None and any(c["id"] == explicit for c in candidates):
        return explicit
    if any(c["id"] == DEFAULT_AGENT_ID and c.get("kind") == "native" for c in candidates):
        return DEFAULT_AGENT_ID
    harness = manifest.get("quickstart", {}).get("harness")
    if harness and any(c["id"] == f"raw-{harness}" and c.get("kind") == "native" for c in candidates):
        return f"raw-{harness}"
    return "baseline" if any(c["id"] == "baseline" for c in candidates) else None


def compare(baseline: str, candidate: str, matrix: list[dict]) -> dict:
    labels = {("pass", "pass"): "both_pass", ("fail", "fail"): "both_fail",
              ("fail", "pass"): "improved", ("pass", "fail"): "regressed"}
    grouped = defaultdict(list)
    for row in matrix:
        grouped[row["task_id"]].append(row)
    single = all(len(rows) == 1 for rows in grouped.values())
    pairs = {label: [] for label in (*labels.values(), "unpaired")}
    tasks, durations = [], []
    usages = {baseline: [], candidate: []}
    valid = complete = eligible_times = 0
    same_models = True
    for task_id, rows in grouped.items():
        by_arm = [[r["results"][arm] for r in rows] for arm in (baseline, candidate)]
        left, right = (task_sample(results) for results in by_arm)
        change, delta = task_difference(left, right)
        tasks.append({"task_id": task_id, "baseline": left, "candidate": right, "change": change, "delta_pp": delta})
        task_usages = [[r["usage"] for r in results if r["verdict"] in VALID_VERDICTS] for results in by_arm]
        for arm, values in zip((baseline, candidate), task_usages):
            usages[arm].extend(values)
        valid += min(map(len, task_usages))
        complete += min(sum(u["coverage"] == "complete" for u in values) for values in task_usages)
        models = [{model for u in values for model in u["by_model"]} for values in task_usages]
        same_models &= models[0] == models[1]
        if change != "incomplete" and left["passed"] and right["passed"]:
            eligible_times += 1
            if left["median_seconds"] is not None and right["median_seconds"] is not None:
                durations.append((left["median_seconds"], right["median_seconds"]))
        if single:
            label = labels.get(tuple(r[0]["verdict"] for r in by_arm), "unpaired")
            pairs[label].append({"task_id": task_id, "repeat": rows[0]["repeat"]})

    baseline_summary, candidate_summary = (summarize_usage(usages[arm], expected=len(matrix))
                                          for arm in (baseline, candidate))
    token_delta = savings = None
    if valid != len(matrix):
        token_status = "missing_pairs"
    elif complete != valid:
        token_status = "incomplete_usage"
    elif baseline_summary["unconfirmed_models"] or candidate_summary["unconfirmed_models"]:
        token_status = "actual_model_unconfirmed"
    elif not same_models:
        token_status = "different_models"
    else:
        token_status = "complete"
        old = baseline_summary["total_tokens"]
        token_delta = candidate_summary["total_tokens"] - old
        if old:
            savings = round(-token_delta / old * 100, 4)
    changes = [t["delta_pp"] for t in tasks if t["delta_pp"] is not None]
    return {
        "baseline": baseline, "candidate": candidate,
        "planned_pairs": len(matrix), "valid_pairs": valid, "status": "complete" if valid == len(matrix) else "partial",
        "both_pass": len(pairs["both_pass"]) if single else None, "both_fail": len(pairs["both_fail"]) if single else None,
        "unpaired": len(pairs["unpaired"]) if single else None,
        "improved": sum(t["change"] == "improved" for t in tasks),
        "regressed": sum(t["change"] == "regressed" for t in tasks),
        "tasks": tasks, "pairs": pairs if single else None,
        "completion_delta_percentage_points": round(sum(changes) / len(changes), 4) if changes else None,
        "complete_usage_pairs": complete, "baseline_usage": baseline_summary, "candidate_usage": candidate_summary,
        "token_status": token_status, "token_delta": token_delta, "token_savings_percent": savings,
        "timing_eligible_tasks": eligible_times,
        "timing": summarize_paired_timing(durations, complete=valid == len(matrix) and len(durations) == eligible_times),
    }


def build_report(run_dir: Path, manifest: dict, *, prices: dict | None = None, exploratory=False) -> dict:
    prices = prices if prices is not None else manifest.get("pricing")
    trials = {slot: read_attempts(run_dir, manifest, slot) for slot in slots(manifest)}
    tasks = {task["id"]: task for task in manifest["tasks"]}
    matrix = matrix_rows(run_dir, trials, prices, tasks)
    requested_models = {candidate["id"]: candidate.get("model") or manifest["model"] for candidate in manifest["candidates"]}
    for row in matrix:
        for candidate_id, trial in row["results"].items():
            if quote := configured_model_estimate(trial.get("usage", {}), prices, requested_models[candidate_id]):
                trial["reference_pricing"] = quote
    candidates = [candidate_summary(candidate, trials, prices) for candidate in manifest["candidates"]]
    scope_path = run_dir / "execution-scope.json"
    if scope_path.is_file():
        scope = read_json(scope_path)
        if (isinstance(scope, dict) and scope.get("manifest_fingerprint") == manifest["fingerprint"]
                and isinstance(scope.get("selected"), list)):
            for summary in candidates:
                if summary["id"] not in scope["selected"] and summary["missing_runs"] == summary["planned_runs"]:
                    summary["outside_execution_scope"] = True
                    for row in matrix:
                        row["results"][summary["id"]]["reason"] = OUTSIDE_EXECUTION_SCOPE
    for summary in candidates:
        summary["requested_model"] = summary["requested_model"] or manifest["model"]
    comparisons = []
    evidence = {arm["id"]: {} for arm in candidates}
    for task in manifest["tasks"]:
        for arm in candidates:
            arm_id = arm["id"]
            rows = [r["results"][arm_id] for r in matrix if r["task_id"] == task["id"]]
            attempts = [values for slot, values in trials.items() if slot.task_id == task["id"] and slot.candidate_id == arm_id]
            evidence[arm_id][task["id"]] = task_evidence(manifest, task, rows, attempts, prices)
    reference = comparison_reference(manifest)
    for left, right in combinations(candidates, 2):
        if reference is not None and right["id"] == reference:
            left, right = right, left
        result = compare(left["id"], right["id"], matrix)
        conflicts, gaps, meter_gaps = set(), set(), set()
        baseline_tasks, candidate_tasks = evidence[left["id"]], evidence[right["id"]]
        for detail in result["tasks"]:
            name = detail["task_id"]
            compared = compare_task_evidence(name, baseline_tasks[name], candidate_tasks[name], True, exploratory)
            detail.update(compared, delta_pp=compared["pass_delta_pp"])
            meter_gaps.update(compared["meter_limitations"])
            conflicts.update(compared["incompatible"])
            gaps.update(compared["limitations"])
        result["assessment"] = merge_evidence(result["tasks"], baseline_tasks, candidate_tasks)
        if exploratory and any(t["evidence_grade"] == "exploratory" for t in result["tasks"]):
            result["exploratory_assessment"] = exploratory_merge_evidence(result["tasks"], baseline_tasks, candidate_tasks)
        result["evidence_grade"] = "incompatible" if conflicts else "exploratory" if gaps else "controlled"
        result["limitations"] = sorted(conflicts | gaps)
        result["meter_limitations"] = sorted(meter_gaps)
        allowed = not conflicts and (not gaps or exploratory)
        totals = [side["all_attempts"] for side in (left, right)]
        costs = [(side["pricing"]["estimated"] or {}).get("total") for side in totals]
        cost_allowed = "actual_model_unconfirmed" not in meter_gaps and (not (meter_gaps - {"timing_unrecorded"}) or exploratory)
        result["cost_delta"] = cost_change(*costs) if allowed and cost_allowed and result["status"] == "complete" else None
        result["effective_token_delta"] = result["token_delta"] if allowed else None
        if allowed and result["token_status"] == "complete":
            old, new = [side["usage"]["total_tokens"] for side in totals]
            if old is None or new is None:
                result["token_status"] = "incomplete_usage"
                result["token_delta"] = result["token_savings_percent"] = None
            elif all(baseline_tasks[name]["all_attempts"]["usage"]["observed_models"]
                     == candidate_tasks[name]["all_attempts"]["usage"]["observed_models"] for name in baseline_tasks):
                result["token_delta"] = new - old
                result["token_savings_percent"] = round(100*(old-new)/old, 4) if old else None
            else:
                result.update(token_status="different_models", token_delta=None, token_savings_percent=None)
        if not allowed:
            result.update(token_delta=None, token_savings_percent=None, completion_delta_percentage_points=None,
                          improved=None, regressed=None, timing=summarize_paired_timing([]))
        if "actual_model_unconfirmed" in meter_gaps or (not exploratory and "client_metering" in meter_gaps):
            result.update(token_delta=None, token_savings_percent=None, effective_token_delta=None)
            if "actual_model_unconfirmed" in meter_gaps:
                result["token_status"] = "actual_model_unconfirmed"
            elif result["token_status"] == "complete":
                result["token_status"] = "client_metering"
        # Ordinal labels are useful for reading the run, but they must not become
        # part of the permutation-invariant formal statistics in compare().
        result["observed_pairs"] = observed_pair_outcomes(matrix, left["id"], right["id"])
        comparisons.append(result)
    report = {
        "schema_version": 1,
        "manifest_fingerprint": manifest["fingerprint"],
        "model": manifest["model"],
        "repeats": manifest["repeats"],
        "task_count": len(manifest["tasks"]),
        "candidates": candidates,
        "comparisons": comparisons,
        "comparison_reference": reference,
        "matrix": matrix,
        "metric_layouts": {key: {name: task[name] for name in ("metrics", "metric_display", "metric_order", "report_columns")
                                 if name in task} for key, task in tasks.items()},
        "costs": attempts_costs(list(trials.values()), prices),
    }
    report["model_usage_expected"] = any(
        c.get("harness") or c.get("usage")
        for c in manifest["candidates"]
    ) or any(t.get("reviewer") for t in manifest["tasks"])
    report["local_reviewer"] = any(t.get("reviewer", {}).get("runtime") == "local" for t in manifest["tasks"])
    from .decision import single_run_decision
    report["single_run_decision"] = single_run_decision(
        candidates, comparisons, model_expected=any(c.get("harness") or c.get("usage") for c in manifest["candidates"]))
    if prices is not None:
        report["pricing_snapshot"] = {"sha256": json_digest(prices), "catalog": prices}
    return report


def number(value) -> str:
    return "—" if value is None else f"{value:,}"


def observed_tokens(usage):
    return number(usage["observed_total_tokens"]) if usage["by_model"] or usage["coverage"]["complete"] else "—"


def percent(value, suffix="%") -> str:
    return "—" if value is None else f"{value:.2f}{suffix}"


def table_value(value) -> str:
    return " ".join(str(value).splitlines()).replace("|", r"\|")


def requested_model_display(value, *, native=False):
    if value in (None, "auto", "unknown-model"):
        return "沿用 CLI 默认模型（未显式指定）" if native else "未显式指定（由执行端决定）"
    return str(value)


def observed_model_display(value):
    return "模型未上报" if value in (None, "auto", "unknown-model") else str(value)


def amount_list(values: dict | None) -> str:
    return " / ".join(f"{unit} {amount}" for unit, amount in (values or {}).items()) or "—"


def cost_delta_text(cost) -> str:
    if cost and cost["currency"] is None:
        return "0（双方为零）"
    return amount_list({cost["currency"]: cost["delta"]} if cost else None)


def seconds_text(value) -> str:
    return "—" if value is None else f"{value:,.3f}"


def cache_fraction(usage):
    models = list(usage["by_model"].values())
    inputs = sum(row["input_tokens"] for row in models)
    measured = sum(row.get("cache", {}).get("measured_input_tokens", 0) for row in models)
    reads = sum(row.get("cache", {}).get("read_input_tokens", 0) for row in models)
    return (percent(100 * reads / measured) + (f"（覆盖 {measured:,}/{inputs:,}）" if measured != inputs else "")
            if measured else "—")


def efficiency_markdown(rows):
    lines = ["", "## 每次通过的资源消耗", "",
             "输入与输出列出所有候选尝试的已观测值，包含失败和重试。每次通过的费用按同一价格表折算，"
             "分母为通过次数。缺少计划轮次、完整用量或可用价格时，对应项留空。", "",
             "| 候选 / 任务 | 尝试（环境故障） | 输入 / 输出 token | 缓存命中率（全部 / 通过） | token / 通过 | API 等价费用 / 通过 | 秒 / 通过 |",
             "| --- | ---: | ---: | --- | ---: | --- | ---: |"]
    for label, total, passed_usage in rows:
        usage = total["usage"]
        models = list(usage["by_model"].values())
        volumes = (" / ".join(number(sum(row[key] for row in models)) for key in ("input_tokens", "output_tokens"))
                   if models or usage["total_tokens"] == 0 else "—")
        writes = sum(row.get("input_breakdown", {}).get("cache_write_input_tokens", 0) for row in models)
        measured = sum(row.get("input_breakdown", {}).get("write_measured_input_tokens", 0) for row in models)
        cache = f"{cache_fraction(usage)} / {cache_fraction(passed_usage)}"
        if measured:
            cache += f"（写入 {writes:,}/{measured:,}）"
        lines.append(f"| {table_value(label)} | {total['attempts']}（{total['infra_attempts']}） | {volumes} | "
                     f"{cache} | {number(total['tokens_per_pass'])} | {amount_list(total['cost_per_pass'])} | "
                     f"{seconds_text(total['seconds_per_pass'])} |")
    return lines


def trial_timing_text(timing: dict, *, include_status=True) -> str:
    parts = []
    if (seconds := timing.get("candidate_seconds")) is not None:
        parts.append(f"执行 {seconds_text(seconds)} 秒")
    elif timing.get("duration_scope") == "adapter_wall":
        parts.append("Agent 用时未知")
    if timing.get("duration_scope") == "adapter_wall" and timing.get("adapter_wall_seconds") is not None:
        parts.append(f"适配器总耗时 {seconds_text(timing['adapter_wall_seconds'])} 秒")
    if (seconds := timing.get("verifier_seconds")) is not None:
        parts.append(f"验收 {seconds_text(seconds)} 秒")
    for key, title in (("setup_seconds", "准备"), ("llm_wait_seconds", "模型等待"), ("teardown_seconds", "收尾")):
        if timing.get(key) is not None:
            parts.append(f"{title} {seconds_text(timing[key])} 秒")
    status = timing.get("candidate_status")
    code = timing.get("candidate_returncode")
    if include_status and status == "timeout":
        parts.append("超时")
    elif include_status and status == "start_error":
        parts.append("启动失败")
    elif include_status and type(code) is int and code:
        parts.append(f"退出码 {code}")
    return " · ".join(parts)


def timing_markdown(candidates: list[dict]) -> list[str]:
    lines = ["", "## 耗时", "",
             "每个任务和轮次取最后一次尝试。统计包含失败和超时，缺失耗时留空。", "",
             "| 候选 | 已测执行时间合计（秒） | 执行已测轮次 | 已测验收时间合计（秒） | 验收已测轮次 |",
             "| --- | ---: | ---: | ---: | ---: |"]
    for row in candidates:
        execution = row["timing"]["candidate"]
        verifier = row["timing"]["verifier"]
        planned = row["planned_runs"]
        lines.append(f"| {row['id']} | {seconds_text(execution['observed_seconds'])} "
                     f"| {execution['measured_runs']}/{planned} | {seconds_text(verifier['observed_seconds'])} "
                     f"| {verifier['measured_runs']}/{planned} |")
    return lines


def pricing_markdown(report: dict) -> list[str]:
    candidates = [(row["id"], row.get("pricing")) for row in report["candidates"]]
    groups = [
        ("所有候选尝试及验收", report["costs"]["observed_total"].get("pricing")),
        ("其中基础设施故障", report["costs"]["infrastructure_attempts"].get("pricing")),
        ("其中独立验收", report["costs"]["verifier"].get("pricing")),
    ]
    if not any(details for _, details in candidates + groups):
        return []
    lines = ["", "## 模型费用", ""]
    if snapshot := report.get("pricing_snapshot"):
        lines += [f"价格快照日期为 {snapshot['catalog']['as_of']}，摘要为 `{snapshot['sha256']}`。", ""]
    lines += [
        "候选行对应有效验收的试验。API 等价费用按快照中的模型 token 单价计算。", "",
        "| 范围 | 已计价部分 | 完整 API 等价费用 | 计价覆盖 | 来源回报金额或额度 |",
        "| --- | --- | --- | --- | --- |",
    ]
    labels = {"complete": "完整", "partial": "部分", "unknown": "未知"}
    gaps = {
        "incomplete_usage": "部分用量", "missing_breakdown": "缺用量明细", "missing_trial": "缺试验",
        "missing_tokens_or_rate": "缺用量或单价", "unknown_provider": "未知渠道", "unconfirmed_model": "实际模型未确认",
        "unknown_model": "缺模型价格", "missing_schedule": "缺时段",
        "missing_request_size": "缺单次请求尺寸", "unknown_price_tier": "缺档位价格",
    }
    kinds = {"client_estimate": "客户端估算", "billed": "扣费", "credits": "额度", "provider_reported": "平台回报",
             "reported_unspecified": "来源待核实的回报金额"}
    for name, details in candidates + groups:
        details = details or {}
        estimate = details.get("estimated") or {}
        reported = " / ".join(
            table_value(f"{entry['unit']} {entry['amount']}（{kinds[entry['kind']]}，{entry['source']}）")
            for entry in details.get("reported", [])
        ) or "—"
        coverage = labels.get(estimate.get("coverage"), "—")
        if estimate.get("observations"):
            coverage += f" {estimate['priced_observations']}/{estimate['observations']} 条"
        if assumed := (estimate.get("assumptions") or {}).get("standard_tier"):
            coverage += f"，{assumed} 条按标准档估算"
        if "subscription" in details.get("billing_modes", []):
            coverage += "，订阅按 API 等价估算"
        if reasons := estimate.get("gaps"):
            coverage += "（" + "、".join(gaps.get(reason, reason) for reason in sorted(reasons)) + "）"
        lines.append(f"| {name} | {amount_list(estimate.get('observed'))} | {amount_list(estimate.get('total'))} "
                     f"| {coverage} | {reported} |")
    return lines


def condition_text(keys):
    names = {"external_judgment": "含外部导入或人工判定的尝试", "mixed_verifier": "部分观测依赖被测进程上报",
             "cooperative_verifier": "验收指标依赖被测进程上报", "host_dependencies_unrecorded": "宿主依赖记录不全",
             "docker_host_unrecorded": "缺少 Docker 宿主记录", "forwarded_env_unverified": "宿主传入的变量只记录了名称",
             "jobs_unrecorded": "缺少并发上限记录", "jobs": "并发上限不同", "timing_unrecorded": "缺少尝试耗时",
             "interrupted_attempt": "含中断后恢复的尝试",
             "timing_basis": "尝试的计时口径不同", "retry_budget_exceeded": "实际尝试次数超过重试预算",
             "isolation_unverified": "缺少独立隔离证据", "observed_isolation": "实测隔离环境不同",
             "actual_model_unconfirmed": "实际模型未确认", "client_metering": "用量来自客户端或候选自报",
             "service_tier_unrecorded": "服务档位未确认", "search_policy_unverified": "联网搜索权限未确认",
             "backend_image_unrecorded": "缺少后端运行镜像", "missing_valid_trials": "缺少有效验收",
             "metrics": "预先指定的验收指标不同", "metric_sources": "评判指标来源不同",
             "reviewer_protocol": "独立验收协议不同",
             "reviewer_models": "验收 Agent 实际模型不同", "reviewer_model_unconfirmed": "验收 Agent 实际模型未确认",
             "reviewer_routes": "验收 Agent 请求渠道不同", "reviewer_route_unconfirmed": "验收 Agent 请求渠道未确认",
             "observed_placement": "同轮实测机器或设备分配不同", "observed_hardware": "实测加速卡规格或驱动不同",
             "resource_allocation_unrecorded": "缺少实际资源分配回执", "resource_pairing_unrecorded": "缺少同轮资源配对证据"}
    return "、".join(names.get(key, key) for key in keys)


def assessment_markdown(pair, *, arm_labels=("基线", "对照")):
    assessment = pair["assessment"]
    status = assessment["status"]
    text = {
        "single_trial": "部分任务只有一次有效试验，稳定性尚待复测。",
        "degraded_delivery": "部分任务出现了更多异常退出后通过验收的交付。",
        "incomplete_efficiency": "单位成功成本或耗时缺少可比数据。",
        "incomplete_metrics": "部分预先指定的验收指标缺少完整测量。",
        "insufficient_evidence": "正式配对证据有缺口；已观测结果与严格配对结论须分开理解。",
        "observed_regressions": "本批复测观察到通过率下降或预先指定的验收指标退化。",
        "no_observed_regressions": "本批复测未观察到通过率或预先指定的验收指标退化。",
    }[status]
    lines = [text]
    if names := assessment["pass_rate_regressions"]:
        lines.append("通过率下降的任务为 " + "、".join(names) + "。")
    if names := assessment["degraded_delivery_tasks"]:
        lines.append("异常交付占比上升的任务为 " + "、".join(names) + "。")
    if names := assessment["unassessed_tasks"]:
        preview = "、".join(names[:12])
        lines.append(f"未计算正式配对差值的任务共 {len(names)} 题：{preview}"
                     + (f"（另 {len(names) - 12} 题见逐题数据）" if len(names) > 12 else "") + "。")
    if exp := pair.get("exploratory_assessment"):
        if status == "insufficient_evidence" and exp["assessed_tasks"]:
            parts = [f"探索性视图（非正式配对结论；已计算 {exp['assessed_tasks']} 题的观测差值）"]
            if exp["pass_rate_improvements"]:
                parts.append("通过率上升：" + "、".join(exp["pass_rate_improvements"]))
            if exp["pass_rate_regressions"]:
                parts.append("通过率下降：" + "、".join(exp["pass_rate_regressions"]))
            if exp["metric_regressions"]:
                parts.append("指标退化：" + "、".join(
                    f"{t}（{'/'.join(ms)}）" for t, ms in exp["metric_regressions"].items()))
            if exp["degraded_delivery_tasks"]:
                parts.append("异常交付上升：" + "、".join(exp["degraded_delivery_tasks"]))
            if not exp["regressions"] and not exp["degraded_delivery_tasks"]:
                parts.append("未观察到通过率或指标退化")
            lines.append("；".join(parts) + "。")
    if test := assessment["task_sign_test"]:
        lines.append(f"以各题的变化方向相互独立为前提，对共同任务的通过率做双侧精确符号检验。{test['improved_tasks']} 题上升，"
                     f"{test['regressed_tasks']} 题下降，{test['tied_tasks']} 题持平，p = {test['p_two_sided']:.4g}。"
                     "每道题计一次，持平的题目不参与检验。")
    metric_rows = [(r["task_id"], name, item) for r in pair["tasks"] for name, item in r["metric_changes"].items()]
    if metric_rows:
        lines += ["", "预先指定的指标按每组各轮验收的中位数比较。两组都完成计划验收且每轮都有实测值时才判断变化。", "",
                  "| 任务 | 指标 | 偏好 | 基线中位数（已测/计划） | 对照中位数（已测/计划） | 变化 |",
                  "| --- | --- | --- | ---: | ---: | --- |"]
        labels = {"improved": "改善", "regressed": "退化", "unchanged": "持平", "incomplete": "缺少测量", "unassessed": "证据不足"}
        for task, name, item in metric_rows:
            medians = []
            for arm in ("baseline", "candidate"):
                val = item[arm + "_median"]
                medians.append(f"{val:g}" if val is not None else "—")
                medians[-1] += f"（{item[arm + '_measured']}/{item[arm + '_planned']}）"
            preference = {"higher": "越高越好", "lower": "越低越好"}.get(item["direction"], "方向未知")
            change_text = labels[item["change"]]
            if item["change"] == "unassessed" and (exp_change := item.get("exploratory_change")):
                change_text = f"{labels[exp_change]}（探索性）"
            lines.append(f"| {table_value(task)} | {table_value(name)} | {preference} | {' | '.join(medians)}"
                         f" | {change_text} |")
    return lines


def decision_markdown(decision):
    rows = decision["rows"]
    if not rows:
        return []
    grade = {"controlled": "受控证据", "exploratory": "探索性观测（非正式受控结论）",
             "incompatible": "条件不兼容", "not_compared": "未比较"}[decision["grade"]]
    evidence = f"证据等级：**{grade}**。" if len(rows) > 1 else "单候选实测结果。"
    lines = ["", "## 本次评测总结", "", evidence + "候选资源消耗包含失败及重试，不计入独立验收成本。", ""]
    show_tokens = decision["model_expected"]
    multi = any(r["planned"] > r["tasks_planned"] for r in rows)
    lines += ["| 候选 | 通过试次 / 计划（有效验收） |"
              + (" 每轮均通过题数 |" if multi else "")
              + " 候选总耗时（秒） |" + (" 总 token | token / 通过 |" if show_tokens else ""),
              "| --- | ---: |" + (" ---: |" if multi else "") + " ---: |" + (" ---: | ---: |" if show_tokens else "")]
    for r in rows:
        if not r["attempts"]:
            status = OUTSIDE_EXECUTION_SCOPE if r.get("outside_execution_scope") else f"未执行（计划 {r['planned']}）"
            lines.append(f"| {r['id']} | {status} |" + (" — |" if multi else "")
                         + " — |" + (" — | — |" if show_tokens else ""))
            continue
        seconds = seconds_text(r["seconds"]) if r["seconds"] is not None else (
            seconds_text(r["observed_seconds"]) + "（部分）" if r["observed_seconds"] is not None else "—")
        line = f"| {r['id']} | {r['passed']}/{r['planned']}（{r['valid']}） |"
        if multi:
            line += f" {number(r.get('tasks_all_passed'))}/{r['tasks_planned']} |"
        line += f" {seconds} |"
        if show_tokens:
            tokens = number(r["tokens"]) if r["tokens"] is not None else (
                number(r["observed_tokens"]) + "（部分）" if r["observed_tokens"] is not None else "—")
            line += f" {tokens} | {number(r['tokens_per_pass'])} |"
        lines.append(line)
    lines += ["", "**观测总结（各指标独立，不设权重）：**", ""]
    for r in rows:
        if not r["attempts"]:
            status = OUTSIDE_EXECUTION_SCOPE if r.get("outside_execution_scope") else f"尚未执行（计划 {r['planned']} 个试次）"
            lines.append(f"- **{r['id']}**：{status}。")
            continue
        facts = [f"通过试次 {r['passed']}/{r['planned']}，有效验收 {r['valid']} 次"]
        if multi:
            facts.extend([f"每轮均通过的题目 {number(r.get('tasks_all_passed'))}/{r['tasks_planned']}",
                          f"至少通过一次的题目 {r['tasks_passed']}/{r['tasks_planned']}"])
        if r["seconds"] is not None:
            facts.append(f"候选总耗时 {seconds_text(r['seconds'])} 秒")
        elif r["observed_seconds"] is not None:
            facts.append(f"已观测耗时 {seconds_text(r['observed_seconds'])} 秒（部分）")
        if show_tokens:
            if r["tokens"] is not None:
                facts.append(f"总 Token {number(r['tokens'])}")
            elif r["observed_tokens"] is not None:
                facts.append(f"已观测 Token {number(r['observed_tokens'])}（部分）")
        lines.append(f"- **{r['id']}**：" + "；".join(facts) + "。")
    lines.append("")
    if len(rows) > 1:
        if not any(r["passed"] for r in rows):
            lines.append("尚无已通过的试次，无法比较成功交付效率。")
        else:
            lines.append("须结合通过结果判断资源消耗。")
    if decision["status"] == "limited":
        lines.append("试验覆盖不完整或条件不一致：仅展示各自实测值，不据此推断可比的效率差异。")
    if len(rows) > 1:
        lines.append("不提供候选排名或推荐；指标的重要性由使用者决定。")
    if "unconfirmed_models" in decision["limitations"]:
        lines.append("模型名部分未获服务端确认；Token 仅为客户端实测计数，不代表严格效率结论。")
    if "different_models" in decision["limitations"]:
        lines.append("实际模型组合不同，Token 数值不能直接视为可比的效率差异。")
    if not show_tokens:
        lines.append("未配置且未观测到候选模型用量，总结仅展示完成数和耗时；缺失用量不视为零。")
    return lines


def local_only_pairs(pairs):
    return bool(pairs) and all(
        pair["evidence_grade"] == "exploratory" and not pair.get("exploratory_assessment")
        and all("isolation_unverified" in task["limitations"] for task in pair["tasks"])
        for pair in pairs)


def observed_comparisons_markdown(report):
    pairs = report["comparisons"]
    if not pairs:
        return []
    lines = ["", "## 逐题对照（实测）", "",
             "按同一题目、同一轮次的有效判决直接列出双方结果；仅描述已观测到的通过/失败，不推断因果或优劣。",
             "待验收、验收错误、基础设施故障及缺失试次不计作失败。"]
    if reference := report.get("comparison_reference"):
        lines.append(f"本次参照候选为 {plain_cell(reference)}；包含它的比较固定以它为 A。")
    if local_only_pairs(pairs):
        lines.append("本机运行缺少独立隔离证据，此处仅展示实测结果；严格配对数据见 report.json。")
    lines += ["", "| A | B | 均通过 | 仅 A 通过 | 仅 B 通过 | 均失败 | 无双有效判决 |",
              "| --- | --- | --- | --- | --- | --- | --- |"]
    def cell(items):
        if not items:
            return "0"
        names = [plain_cell(row["task_id"]) + (f" #{row['repeat']}" if report["repeats"] > 1 else "")
                 for row in items]
        excerpt = "、".join(names[:12])
        if len(names) > 12:
            excerpt += f"（另 {len(names) - 12} 项，见逐题表）"
        return f"{len(names)}：{excerpt}"
    for pair in pairs:
        a, b = pair["baseline"], pair["candidate"]
        groups = pair.get("observed_pairs") or observed_pair_outcomes(report["matrix"], a, b)
        cells = [cell(groups[key]) for key in ("both_pass", "only_a_pass", "only_b_pass", "both_fail", "unpaired")]
        lines.append(f"| {plain_cell(a)} | {plain_cell(b)} | " + " | ".join(cells) + " |")
    if report["repeats"] > 1:
        lines.append("（表内 #N 表示第 N 轮；数量按试次计。）")
    return lines


def failure_text(result):
    failure = result.get("failure") or {}
    for value in (failure.get("summary"), result.get("reason")):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "未记录具体失败原因"


def failure_log_links(result):
    labels = {"candidate.stderr.log": "候选 stderr", "verifier.stderr.log": "脚本验收 stderr",
              "reviewer.stderr.log": "验收 Agent stderr", "runner-error.log": "运行错误日志"}
    return [f"[{labels[log.rsplit('/', 1)[-1]]}]({log})"
            for log in result.get("evidence", []) if log.rsplit("/", 1)[-1] in labels]


def failure_groups(report, verdicts):
    """Group identical reasons without merging distinct candidates or verdicts."""
    groups = defaultdict(list)
    for row in report["matrix"]:
        for arm, result in row["results"].items():
            if result["verdict"] in verdicts:
                groups[arm, result["verdict"], failure_text(result)].append(
                    (row["task_id"], row["repeat"], result))
    return groups


def failure_groups_markdown(groups, *, prefix):
    lines = []
    for index, ((arm, verdict, reason), entries) in enumerate(groups.items(), 1):
        group = f"{prefix}{index}"
        lines.append(f"- **{group} · {plain_cell(arm)}（{verdict}，{len(entries)} 个试次）**：{plain_cell(reason)}")
        examples = []
        for task, repeat, result in entries[:12]:
            label = f"{plain_cell(task)} #{repeat}"
            examples.append(f"[{label}]({result['record']})" if result.get("record") else label)
        lines.append("  - 题目/轮次：" + "、".join(examples)
                     + (f"（另 {len(entries) - 12} 个试次，见逐题表及 report.json）" if len(entries) > 12 else ""))
        # Logs are representative examples; all records and evidence are kept
        # in the task matrix and report.json.
        for task, repeat, result in entries:
            if links := failure_log_links(result):
                label = f"示例日志（{plain_cell(task)} #{repeat}）：" if len(entries) > 1 else "日志："
                lines.append("  - " + label + " | ".join(links))
                break
    return lines


def timing_status_is_in_detail(timing, detail):
    status, code = timing.get("candidate_status"), timing.get("candidate_returncode")
    if status == "timeout":
        return "候选超时" in detail
    if status == "start_error":
        return "启动失败" in detail
    return type(code) is int and code != 0 and f"候选退出码 {code}" in detail


def numeric_metrics(result):
    return [(key, val) for key, val in result.get("metrics", {}).items() if type(val) in (int, float)]


def metrics_markdown(report):
    metrics = [(row["task_id"], row["repeat"], arm, key, val) for row in report["matrix"]
               for arm, r in row["results"].items() for key, val in numeric_metrics(r)]
    if not metrics:
        return []
    lines = ["", "## 验收指标", "", "| 任务 | 轮次 | 候选 | 指标 | 实测值 |", "| --- | ---: | --- | --- | ---: |"]
    lines.extend(f"| {table_value(task)} | {repeat} | {table_value(arm)} | {plain_cell(key)} | {number(value)} |"
                 for task, repeat, arm, key, value in metrics)
    return lines


def trial_overview_markdown(report):
    from .author import OVERVIEW, author_material
    from .overview import overview_values

    _, headers, facts = author_material(report)
    lines = ["", OVERVIEW, "", "| " + " | ".join(headers) + " |",
             "| " + " | ".join("---" for _ in headers) + " |"]
    for row in facts["rows"]:
        values = overview_values(row, facts)
        if failure := row["failure"]:
            summary = failure.get("summary")
            analysis = (failure.get("analysis") or {}).get("summary")
            values["失败原因"] = " · ".join(filter(None, (summary, analysis)))
        cells = [row["task"], row["repeat"], row["candidate"], row["verdict"]]
        cells.extend(values.get(header, "—") for header in headers[4:])
        lines.append("| " + " | ".join(map(plain_cell, cells)) + " |")
    return lines


def markdown(report: dict, run_dir: Path | None = None) -> str:
    candidates = report["candidates"]
    observed = report["costs"]["observed_total"]
    show_model = (report.get("model_usage_expected", True) or bool(observed.get("by_model"))
                  or bool((observed.get("pricing") or {}).get("reported")))
    intro = f"共 {report['task_count']} 道题，每题重复 {report['repeats']} 次。"
    if show_model:
        model = requested_model_display(report["model"], native=any(c.get("harness") for c in candidates))
        intro = f"默认请求模型：{table_value(model)}。" + intro
    lines = ["# CapEval 评测报告", "", intro]
    if not any(r["verdict"] != "missing" for row in report["matrix"] for r in row["results"].values()):
        lines += ["", "## 尚无已记录试次", "",
                  f"评测计划已准备：{len(candidates)} 个候选 × {report['task_count']} 道题 × {report['repeats']} 轮。",
                  "候选：" + "、".join(plain_cell(c["id"]) for c in candidates) + "。",
                  "尚未得到判决或模型用量；保留同一配置和输出目录继续执行（若使用了 --prepare-only，去掉该选项）。",
                  "完整计划与状态见 report.json。", "", "## 运行记录", "",
                  f"运行清单指纹 `{report['manifest_fingerprint']}`。"]
        return "\n".join(lines) + "\n"
    if report.get("single_run_decision"):
        lines += decision_markdown(report["single_run_decision"])
    lines += ["", "## 候选结果", ""]
    multi = report["repeats"] > 1
    header = "| 候选 | 状态 |" + (" 每轮均通过题数 |" if multi else "") + " 至少通过一次的题数 | 有效验收 | 通过 | 失败 | 待验收 | 验收错误 | 基础设施故障 | 缺失 |"
    divider = "| --- | --- |" + (" ---: |" if multi else "") + " ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
    if show_model:
        header += " 已观测 token | 完整覆盖次数 | 每次通过的 token |"
        divider += " ---: | ---: | ---: |"
    lines += [header, divider]
    for row in candidates:
        unrun = row["missing_runs"] == row["planned_runs"]
        if unrun:
            outside = row.get("outside_execution_scope")
            status = OUTSIDE_EXECUTION_SCOPE if outside else f"未执行（计划 {row['planned_runs']}）"
            missing = "—" if outside else row["missing_runs"]
            lines.append(f"| {row['id']} | {status} |" + (" — |" if multi else "")
                         + f" — | — | — | — | — | — | — | {missing} |"
                         + (" — | — | — |" if show_model else ""))
            continue
        line = f"| {row['id']} | {'部分执行' if row['missing_runs'] else '已记录'} |"
        if multi:
            line += f" {row['stability']['all_repeats_passed']}/{row['task_count']} |"
        line += (f" {row['passed_tasks']}/{row['task_count']} | {row['valid_runs']}/{row['planned_runs']} "
                 f"| {row['passed_runs']} | {row['failed_runs']} | {row['pending_runs']} | {row.get('verification_error_runs', 0)} "
                 f"| {row['infra_error_runs']} | {row['missing_runs']} |")
        if show_model:
            usage = row["usage"]
            line += f" {observed_tokens(usage)} | {usage['coverage']['complete']} | {number(usage['tokens_per_pass'])} |"
        lines.append(line)
    lines.append("")
    if show_model:
        for row in candidates:
            if row["missing_runs"] == row["planned_runs"]:
                continue
            usage = row["all_attempts"]["usage"]
            observed = "、".join(observed_model_display(value) for value in usage["observed_models"]) or "未上报"
            requested = requested_model_display(row["requested_model"], native=bool(row.get("harness")))
            line = f"- {row['id']} 请求模型：{table_value(requested)}；实测模型：{table_value(observed)}。"
            if not usage["by_model"] and usage["total_tokens"] == 0:
                line = f"- {row['id']} 请求模型：{table_value(requested)}；没有发生计费用量。"
            if usage["unconfirmed_models"]:
                line += "部分请求只有未经服务端确认的模型名。"
            if row.get("kind") == "skill" and row.get("skill_activity"):
                line += skill_note(row["skill_activity"])
            lines.append(line)
    elif not report.get("single_run_decision"):
        lines.append("未配置模型计量且未观测到模型用量。模型费用未知或不适用；未将缺失用量视为零。")
    if report.get("local_reviewer"):
        lines += ["", "**本机开发模式（可信输入）**：验收 Agent 使用独立副本与本机进程，不提供容器级隔离；仅供开发调试，不能视为严格受控评测。"]

    lines += observed_comparisons_markdown(report)
    failures = failure_groups(report, ("fail", "infra_error"))
    verification_errors = failure_groups(report, ("verification_error",))
    repeated_reasons = {}
    for prefix, groups in (("F", failures), ("V", verification_errors)):
        for index, (group, entries) in enumerate(groups.items(), 1):
            if len(entries) > 1:
                repeated_reasons[group] = f"{prefix}{index}"
    lines += ["", "## 任务和轮次", "", "| 任务 | 轮次 | " + " | ".join(row["id"] for row in candidates) + " |",
              "| --- | ---: | " + " | ".join("---" for _ in candidates) + " |"]
    for row in report["matrix"]:
        results = []
        for candidate in candidates:
            result = row["results"][candidate["id"]]
            verdict = result["verdict"]
            health = delivery(result)
            if verdict == "missing":
                verdict = result.get("reason") or "未执行"
            if result.get("record"):
                verdict = f"[{verdict}]({result['record']})"
            detail = ""
            if result["verdict"] in ("fail", "infra_error", "verification_error"):
                reason = failure_text(result)
                group = repeated_reasons.get((candidate["id"], result["verdict"], reason))
                detail = f"原因见 {group}" if group else " ".join(reason.split())
            timing_data = result.get("timing", {})
            if timing := trial_timing_text(timing_data, include_status=not timing_status_is_in_detail(timing_data, detail)):
                verdict += f" · {timing}"
            if health == "degraded":
                verdict += " · 交付异常"
            if detail:
                if len(detail) > 180:
                    detail = detail[:177] + "…（见失败明细）"
                verdict += " · " + plain_cell(detail)
            if result["verdict"] == "pending" and result.get("workspace"):
                verdict += f" · [交付物]({result['workspace']}/)"
            results.append(verdict)
        lines.append(f"| {row['task_id']} | {row['repeat']} | " + " | ".join(results) + " |")

    if failures:
        lines += ["", "## 失败与异常明细", ""]
        lines += failure_groups_markdown(failures, prefix="F")

    if verification_errors:
        lines += ["", "## 验收错误", "", "这些试次未得到有效判决，不计为候选失败，也不自动重试候选。", ""]
        lines += failure_groups_markdown(verification_errors, prefix="V")
    if report["repeats"] > 1:
        lines += ["", "## 重复试验", "", "平均通过率只统计每一轮都完成验收的题目。", "",
                  "| 候选 | 完整验收题数 | 平均逐题通过率 | 每轮均通过题数 | 既有通过又有失败的题数 |",
                  "| --- | ---: | ---: | ---: | ---: |"]
        for row in candidates:
            stats = row["stability"]
            rate = stats["mean_pass_at_1"]
            if row["missing_runs"] == row["planned_runs"]:
                status = OUTSIDE_EXECUTION_SCOPE if row.get("outside_execution_scope") else "未执行"
                lines.append(f"| {row['id']} | {status} | — | — | — |")
                continue
            lines.append(f"| {row['id']} | {stats['fully_judged_tasks']}/{row['task_count']} | "
                         f"{percent(rate * 100 if rate is not None else None)} | "
                         f"{stats['all_repeats_passed']} | {stats['flaky_tasks']} |")
    lines += timing_markdown(candidates)

    if report["comparisons"] and not local_only_pairs(report["comparisons"]):
        lines += ["", "## 逐题配对", "",
                  "下表的差值仅在配对条件允许时展示。A 为参照、B 为对照；通过率和费用差值为 B−A，节省百分比为 (A−B)/A。正式统计以题目为单位，双方有效轮次取各题两组较小值的合计；不假设重复试验按轮次配对。耗时取正常交付且通过验收的各组中位数，再对可比题目求和。", "",
                  "| A（参照） | B（对照） | 双方有效轮次（逐题取小） | B 通过率较高题数 | B 通过率较低题数 | 平均逐题通过率差值（B−A） | 双方用量完整轮次（逐题取小） | token 节省 | 可比较耗时的题数 | 执行耗时节省 | API 等价费用差值（B−A） |",
                  "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |"]
        reasons = {"missing_pairs": "有缺失配对", "incomplete_usage": "有用量缺口", "different_models": "模型组合不同",
                   "actual_model_unconfirmed": "缺少实测模型", "client_metering": "仅候选侧计量"}
        for row in report["comparisons"]:
            token = percent(row["token_savings_percent"])
            if row["token_status"] in reasons:
                token = reasons[row["token_status"]]
            points = percent(row["completion_delta_percentage_points"], " 个百分点")
            timing = row["timing"]
            cost = row["cost_delta"]
            grade = {"incompatible": "条件不同", "exploratory": "探索性", "controlled": "受控"}[row["evidence_grade"]]
            lines.append(f"| {row['baseline']} | {row['candidate']}（{grade}） | {row['valid_pairs']}/{row['planned_pairs']} "
                         f"| {number(row['improved'])} | {number(row['regressed'])} | {points} | {row['complete_usage_pairs']} | {token} "
                         f"| {timing['measured_pairs']}/{row['timing_eligible_tasks']} | {percent(timing['savings_percent'])} "
                         f"| {cost_delta_text(cost)} |")
        for row in report["comparisons"]:
            lines += ["", f"### A：{row['baseline']}；B：{row['candidate']}", "", *assessment_markdown(row, arm_labels=("A", "B"))]
            for task in row["tasks"]:
                details = condition_text([*task["incompatible"], *task["limitations"], *task["meter_limitations"]])
                if details:
                    lines.append(f"- {task['task_id']}：{details}")

    if show_model:
        lines += ["", "## 已观测模型用量", "", "| 类别 | token |", "| --- | ---: |"]
        labels = {"effective_judged": "有效试验中的候选", "pending": "等待验收的候选",
                  "infrastructure_attempts": "基础设施故障的尝试", "verifier": "独立验收",
                  "observed_total": "本次评测合计"}
        for key, label in labels.items():
            lines.append(f"| {label} | {observed_tokens(report['costs'][key])} |")

        if any(row["usage"]["by_model"] for row in candidates):
            show_cache = any(
                "cache" in usage for row in candidates for usage in row["usage"]["by_model"].values()
            )
            header = "| 候选 | 模型 | 输入 token | 输出 token | 已知未缓存输入 | 已知缓存写入 |"
            divider = "| --- | --- | ---: | ---: | ---: | ---: |"
            if show_cache:
                header += " 缓存读取 token | 缓存明细已测输入 token | 已测命中率 |"
                divider += " ---: | ---: | ---: |"
            lines += ["", "有效试验中的候选用量按模型列出。", "", header, divider]
            for row in candidates:
                for model, usage in sorted(row["usage"]["by_model"].items()):
                    label = observed_model_display(model) + ("（含未经确认的模型名）" if model in row["usage"]["unconfirmed_models"] else "")
                    line = f"| {row['id']} | {table_value(label)} | {number(usage['input_tokens'])} | {number(usage['output_tokens'])} |"
                    breakdown = usage.get("input_breakdown", {})
                    line += f" {number(breakdown.get('uncached_input_tokens'))} | {number(breakdown.get('cache_write_input_tokens'))} |"
                    if show_cache:
                        cache = usage.get("cache", {})
                        line += (
                            f" {number(cache.get('read_input_tokens'))} | {number(cache.get('measured_input_tokens'))} |"
                            f" {percent(cache.get('hit_rate_percent'))} |"
                        )
                    lines.append(line)
            if show_cache:
                lines += ["", "已测命中率为缓存读取 token 除以缓存明细已测输入 token。"]
        lines += efficiency_markdown((c["id"], c["all_attempts"], c["passed_usage"]) for c in candidates)
    if any(report.get("metric_layouts", {}).values()):
        lines += trial_overview_markdown(report)
    lines += metrics_markdown(report)
    warnings = [(row["task_id"], row["repeat"], candidate, message)
                for row in report["matrix"] for candidate, trial in row["results"].items()
                for message in trial.get("warnings", [])]
    if warnings:
        lines += ["", "## 执行与验收提示", ""]
        lines.extend(f"- {plain_cell(task)} / {plain_cell(candidate)} #{repeat}：{plain_cell(message)}"
                     for task, repeat, candidate, message in warnings)
    if show_model:
        lines += pricing_markdown(report)
    lines += ["", "## 运行记录", "", f"运行清单指纹 `{report['manifest_fingerprint']}`。"]
    return "\n".join(lines) + "\n"


def write_report(run_dir: Path, manifest: dict, *, prices: dict | None = None, destination: Path | None = None,
                 exploratory=False, author=None, offline=False, standard_only=False) -> Path:
    from ..planning.report_metrics import report_agent_profile
    from .author import CONFIG, REPORT_AGENT_STATUS, write_agent_report, write_windows_agent_report
    from .report_files import STANDARD_MARKDOWN, next_report_paths

    report = build_report(run_dir, manifest, prices=prices, exploratory=exploratory)
    destination = destination or run_dir
    if destination.resolve() != run_dir.resolve():
        report["source_manifest_uri"] = (run_dir / "manifest.json").resolve().as_uri()
        for row in report["matrix"]:
            for entry in row["results"].values():
                for key in ("record", "workspace"):
                    if entry.get(key):
                        entry[key] = (run_dir / entry[key]).resolve().as_uri()
                entry["evidence"] = [(run_dir / p).resolve().as_uri() for p in entry.get("evidence", [])]
                for item in (entry.get("failure") or {}).get("analysis", {}).get("evidence", []):
                    item["record_path"] = (run_dir / item["record_path"]).resolve().as_uri()
    json_path = destination / "report.json"
    write_json(json_path, report)
    if offline:
        return json_path
    # Keep numbered archives intact, and publish a stable current view.
    latest = destination / "report-latest.md"
    standard = markdown(report, run_dir)
    standard_path = destination / STANDARD_MARKDOWN
    status_path = destination / REPORT_AGENT_STATUS
    keep_latest = False
    if standard_only:
        if status_path.is_file():
            # Keep a valid AI report or existing retry state after a standard refresh.
            try:
                status = read_json(status_path)
            except (EvalError, OSError, ValueError):
                status = {}
            try:
                unchanged = standard_path.read_text(encoding="utf-8") == standard
            except (OSError, ValueError):
                unchanged = False
            if isinstance(status, dict) and status.get("state") == "done":
                keep_latest = unchanged and latest.is_file()
                if not keep_latest:
                    write_json(status_path, {"state": "fallback", "previous_markdown": status.get("markdown"),
                                             "reason": "当前显示新生成的标准报告，可以重试生成 AI 报告。"})
        author = None
    elif author is None and (run_dir / CONFIG).is_file():
        author = read_json(run_dir / CONFIG)
    write_text(standard_path, standard)
    windows_author = isinstance(author, dict) and author.get("runtime") == "windows"
    if windows_author:
        write_text(latest, standard)
        try:
            authored = write_windows_agent_report(report, destination, report_agent_profile(author), standard)
            write_text(latest, authored.read_text(encoding="utf-8"))
            return authored
        except (EvalError, OSError, ValueError) as error:
            print(f"cap-eval: report Agent failed; using standard Markdown: {error}", file=sys.stderr)
    elif author is None and not standard_only:
        status_path.unlink(missing_ok=True)
    if author is not None and not windows_author:
        conclusion = "\n".join(decision_markdown(report["single_run_decision"]))
        write_json(destination / REPORT_AGENT_STATUS, {"state": "running"})
        write_text(latest, standard)
        try:
            authored = write_agent_report(report, destination, report_agent_profile(author))
            title, _, body = authored.read_text(encoding="utf-8").rstrip().partition("\n")
            write_text(latest, title + "\n" + conclusion + "\n" + body + "\n")
            write_json(destination / REPORT_AGENT_STATUS, {"state": "done", "markdown": authored.name})
            return authored
        except (EvalError, OSError, ValueError) as error:
            write_json(destination / REPORT_AGENT_STATUS, {"state": "fallback", "reason": str(error)})
            print(f"cap-eval: report Agent failed; using standard Markdown: {error}", file=sys.stderr)
    markdown_path, _ = next_report_paths(destination)
    write_text(markdown_path, standard)
    if not keep_latest:
        write_text(latest, standard)
    return standard_path if standard_only else markdown_path
