from __future__ import annotations

from collections import Counter, defaultdict
from itertools import combinations
from math import inf
from pathlib import Path

from .pricing import cost_change, summarize_pricing
from .storage import json_digest, write_json, write_text
from .task_stats import delivery, task_difference, task_sample
from .usage import INPUT_COMPONENTS
from .trials import CACHE_FIELDS, TOKEN_FIELDS, VALID_VERDICTS, Attempt, Slot, read_attempts, slots


def summarize_usage(usage: list[dict], expected: int | None = None) -> dict:
    by_model = {}
    coverage = dict.fromkeys(("complete", "partial", "unknown"), 0)
    for measurement in usage:
        coverage[measurement["coverage"]] += 1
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


def duration_seconds(execution) -> int | float | None:
    seconds = execution.get("duration_seconds") if isinstance(execution, dict) else None
    return seconds if type(seconds) in (int, float) and 0 <= seconds < inf else None


def summarize_duration(records: list[dict], phase: str) -> dict:
    values = [duration_seconds(record.get(phase)) for record in records]
    measured = [value for value in values if value is not None]
    return {"measured_runs": len(measured), "observed_seconds": round(sum(measured), 3) if measured else None}


def trial_timing(record: dict) -> dict:
    execution = record.get("execution")
    execution = execution if isinstance(execution, dict) else {}
    return {
        "candidate_seconds": duration_seconds(execution),
        "candidate_status": execution.get("status"),
        "candidate_returncode": execution.get("returncode"),
        "verifier_seconds": duration_seconds(record.get("verifier_execution")),
    }


def candidate_summary(candidate: dict, trials: dict[Slot, list[Attempt]], prices: dict | None = None) -> dict:
    by_slot = {slot: attempts for slot, attempts in trials.items() if slot.candidate_id == candidate["id"]}
    effective = [(slot, attempts[-1]) for slot, attempts in by_slot.items() if attempts]
    counts = Counter(attempt.verdict for _, attempt in effective)
    judged_usage = [attempt.record["usage"] for _, attempt in effective if attempt.verdict in VALID_VERDICTS]
    usage = summarize_usage(judged_usage, expected=len(by_slot))
    total = usage["total_tokens"]
    passed = counts["pass"]
    usage["tokens_per_pass"] = round(total / passed, 2) if total is not None and passed else None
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
        "artifact_ref": candidate["artifact_ref"],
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
        "missing_runs": len(by_slot) - len(effective),
        "usage": usage,
        "timing": {"candidate": summarize_duration(records, "execution"),
                   "verifier": summarize_duration(records, "verifier_execution")},
        "costs": attempts_costs(list(by_slot.values()), prices),
    }, judged_usage, prices, expected=len(by_slot))


def matrix_rows(run_dir: Path, trials: dict[Slot, list[Attempt]], prices: dict | None = None) -> list[dict]:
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
        results[slot.candidate_id] = add_pricing({
            "verdict": attempt.verdict,
            "attempts": len(attempts),
            "attempt": record["attempt"],
            "source": judgment["source"] if judgment else record["source"],
            "reason": judgment.get("reason") if judgment else record.get("reason"),
            "metrics": (record.get("verification") or {}).get("metrics", {}),
            "usage": record["usage"],
            "timing": trial_timing(record),
            "record": (path / ("judgment.json" if judgment else "record.json")).as_posix()
            if (attempt.path / "record.json").exists() else None,
            "evidence": [(path / name).as_posix() for name in evidence],
        }, [record["usage"]], prices)
    return [{"task_id": task_id, "repeat": repeat, "results": results} for (task_id, repeat), results in rows.items()]


def summarize_paired_timing(durations: list[tuple[int | float, int | float]]) -> dict:
    baseline = candidate = delta = savings = None
    if durations:
        baseline_values, candidate_values = zip(*durations)
        baseline = round(sum(baseline_values), 3)
        candidate = round(sum(candidate_values), 3)
        delta = round(candidate - baseline, 3)
        savings = round(-delta / baseline * 100, 4) if baseline else None
    return {
        "measured_pairs": len(durations), "baseline_seconds": baseline, "candidate_seconds": candidate,
        "delta_seconds": delta, "savings_percent": savings,
    }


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
        "timing_eligible_tasks": eligible_times, "timing": summarize_paired_timing(durations),
    }


def build_report(run_dir: Path, manifest: dict, *, prices: dict | None = None) -> dict:
    prices = prices if prices is not None else manifest.get("pricing")
    trials = {slot: read_attempts(run_dir, manifest, slot) for slot in slots(manifest)}
    matrix = matrix_rows(run_dir, trials, prices)
    candidates = [candidate_summary(candidate, trials, prices) for candidate in manifest["candidates"]]
    comparisons = []
    for left, right in combinations(candidates, 2):
        result = compare(left["id"], right["id"], matrix)
        costs = [(side.get("pricing", {}).get("estimated") or {}).get("total") for side in (left, right)]
        result["cost_delta"] = cost_change(*costs) if result["token_status"] == "complete" else None
        comparisons.append(result)
    report = {
        "schema_version": 1,
        "manifest_fingerprint": manifest["fingerprint"],
        "model": manifest["model"],
        "repeats": manifest["repeats"],
        "task_count": len(manifest["tasks"]),
        "candidates": candidates,
        "comparisons": comparisons,
        "matrix": matrix,
        "costs": attempts_costs(list(trials.values()), prices),
    }
    if prices is not None:
        report["pricing_snapshot"] = {"sha256": json_digest(prices), "catalog": prices}
    return report


def number(value) -> str:
    return "—" if value is None else f"{value:,}"


def percent(value, suffix="%") -> str:
    return "—" if value is None else f"{value:.2f}{suffix}"


def table_value(value) -> str:
    return " ".join(str(value).splitlines()).replace("|", r"\|")


def amount_list(values: dict | None) -> str:
    return " / ".join(f"{unit} {amount}" for unit, amount in (values or {}).items()) or "—"


def seconds_text(value) -> str:
    return "—" if value is None else f"{value:,.3f}"


def trial_timing_text(timing: dict) -> str:
    parts = []
    if (seconds := timing.get("candidate_seconds")) is not None:
        parts.append(f"执行 {seconds_text(seconds)} 秒")
    if (seconds := timing.get("verifier_seconds")) is not None:
        parts.append(f"验收 {seconds_text(seconds)} 秒")
    status = timing.get("candidate_status")
    code = timing.get("candidate_returncode")
    if status == "timeout":
        parts.append("超时")
    elif status == "start_error":
        parts.append("启动失败")
    elif type(code) is int and code:
        parts.append(f"退出码 {code}")
    return " · ".join(parts)


def timing_markdown(candidates: list[dict]) -> list[str]:
    lines = ["", "## 耗时", "",
             "每个任务和轮次取最后一次尝试。统计包含失败和超时，缺失耗时留空。", "",
             "| 候选 | 执行合计（秒） | 执行已测轮次 | 独立验收合计（秒） | 验收已测轮次 |",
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
        "missing_tokens_or_rate": "缺用量或单价", "unknown_provider": "未知渠道",
        "unknown_model": "缺模型价格", "missing_schedule": "缺时段",
        "missing_request_size": "缺单次请求尺寸", "unknown_price_tier": "缺档位价格",
    }
    kinds = {"client_estimate": "客户端估算", "billed": "扣费", "credits": "额度", "provider_reported": "平台回报"}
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


def markdown(report: dict) -> str:
    candidates = report["candidates"]
    lines = [
        "# CapEval 评测报告", "",
        f"模型为 {table_value(report['model'])}。共 {report['task_count']} 道题，每题重复 {report['repeats']} 次。", "",
        f"运行清单指纹 `{report['manifest_fingerprint']}`。", "", "## 候选结果", "",
        "| 候选 | 至少通过一次的题数 | 有效验收 | 通过 | 失败 | 待验收 | 基础设施故障 | 缺失 | 已观测 token | 完整覆盖次数 | 每次通过的 token |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in candidates:
        usage = row["usage"]
        lines.append(f"| {row['id']} | {row['passed_tasks']}/{row['task_count']} | {row['valid_runs']}/{row['planned_runs']} "
                     f"| {row['passed_runs']} | {row['failed_runs']} | {row['pending_runs']} | {row['infra_error_runs']} "
                     f"| {row['missing_runs']} | {number(usage['observed_total_tokens'])} | {usage['coverage']['complete']} "
                     f"| {number(usage['tokens_per_pass'])} |")

    if report["repeats"] > 1:
        lines += ["", "## 重复试验", "", "平均通过率只统计每一轮都完成验收的题目。", "",
                  "| 候选 | 完整验收题数 | 平均逐题通过率 | 每轮均通过题数 | 既有通过又有失败的题数 |",
                  "| --- | ---: | ---: | ---: | ---: |"]
        for row in candidates:
            stats = row["stability"]
            rate = stats["mean_pass_at_1"]
            lines.append(f"| {row['id']} | {stats['fully_judged_tasks']}/{row['task_count']} | "
                         f"{percent(rate * 100 if rate is not None else None)} | "
                         f"{stats['all_repeats_passed']} | {stats['flaky_tasks']} |")
    lines += timing_markdown(candidates)

    if report["comparisons"]:
        lines += ["", "## 逐题配对", "",
                  "每题分别计算两组通过率。耗时取各组正常交付且通过验收的中位数，再对可比题目求和。", "",
                  "| 基线 | 对照 | 双方有效轮次 | 通过率上升题数 | 通过率下降题数 | 平均逐题通过率差值 | 双方用量完整轮次 | token 节省 | 可比较耗时的题数 | 执行耗时节省 | API 等价费用差值 |",
                  "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |"]
        reasons = {"missing_pairs": "有缺失配对", "incomplete_usage": "有用量缺口", "different_models": "模型组合不同"}
        for row in report["comparisons"]:
            token = percent(row["token_savings_percent"])
            if row["token_status"] in reasons:
                token = reasons[row["token_status"]]
            points = percent(row["completion_delta_percentage_points"], " 个百分点")
            timing = row["timing"]
            cost = row["cost_delta"]
            lines.append(f"| {row['baseline']} | {row['candidate']} | {row['valid_pairs']}/{row['planned_pairs']} "
                         f"| {row['improved']} | {row['regressed']} | {points} | {row['complete_usage_pairs']} | {token} "
                         f"| {timing['measured_pairs']}/{row['timing_eligible_tasks']} | {percent(timing['savings_percent'])} "
                         f"| {amount_list({cost['currency']: cost['delta']} if cost else None)} |")

    lines += ["", "## 任务和轮次", "", "| 任务 | 轮次 | " + " | ".join(row["id"] for row in candidates) + " |",
              "| --- | ---: | " + " | ".join("---" for _ in candidates) + " |"]
    for row in report["matrix"]:
        results = []
        for candidate in candidates:
            result = row["results"][candidate["id"]]
            verdict = result["verdict"]
            health = delivery(result)
            if result.get("record"):
                verdict = f"[{verdict}]({result['record']})"
            if timing := trial_timing_text(result.get("timing", {})):
                verdict += f" · {timing}"
            if health == "degraded":
                verdict += " · 交付异常"
            results.append(verdict)
        lines.append(f"| {row['task_id']} | {row['repeat']} | " + " | ".join(results) + " |")

    lines += ["", "## 已观测模型用量", "", "| 类别 | token |", "| --- | ---: |"]
    labels = {"effective_judged": "有效试验中的候选", "pending": "等待验收的候选",
              "infrastructure_attempts": "基础设施故障的尝试", "verifier": "独立验收",
              "observed_total": "本次评测合计"}
    for key, label in labels.items():
        lines.append(f"| {label} | {number(report['costs'][key]['observed_total_tokens'])} |")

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
                line = f"| {row['id']} | {table_value(model)} | {number(usage['input_tokens'])} | {number(usage['output_tokens'])} |"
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
    lines += pricing_markdown(report)
    return "\n".join(lines) + "\n"


def write_report(run_dir: Path, manifest: dict, *, prices: dict | None = None, destination: Path | None = None) -> dict:
    report = build_report(run_dir, manifest, prices=prices)
    destination = destination or run_dir
    if destination.resolve() != run_dir.resolve():
        for row in report["matrix"]:
            for entry in row["results"].values():
                if entry.get("record"):
                    entry["record"] = (run_dir / entry["record"]).resolve().as_uri()
                entry["evidence"] = [(run_dir / p).resolve().as_uri() for p in entry.get("evidence", [])]
    write_json(destination / "report.json", report)
    write_text(destination / "report.md", markdown(report))
    return report
