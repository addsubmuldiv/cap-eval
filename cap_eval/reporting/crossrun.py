"""Compare manifest-bound candidate results without modifying archived runs."""

from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from ..planning.config import SAFE_ID, load_manifest
from .report import (amount_list, assessment_markdown, cache_fraction, compare_task_evidence, condition_text, cost_delta_text,
                     efficiency_markdown, matrix_rows, number, observed_model_display, observed_tokens, percent,
                     requested_model_display, seconds_text, skill_note,
                     table_value, task_evidence)
from ..storage import EvalError, json_digest
from .task_stats import exploratory_merge_evidence, merge_evidence, pareto_outcome
from ..execution.trials import Slot, read_attempts
from ..accounting.usage import decimal_text


def parse_arm(value):
    label, eq, source = value.partition("=")
    directory, sep, candidate = source.rpartition(":")
    if not eq or not sep or not directory or not SAFE_ID.fullmatch(label) or not SAFE_ID.fullmatch(candidate):
        raise EvalError("Use --arm LABEL=RUN_DIRECTORY:CANDIDATE_ID")
    return label, Path(directory).resolve(), candidate


def load_arm(directory, candidate_id, override):
    manifest = load_manifest(directory)
    candidate = next((c for c in manifest["candidates"] if c["id"] == candidate_id), None)
    if candidate is None:
        raise EvalError(f"Run {directory} has no candidate {candidate_id}")
    prices = override or manifest.get("pricing")
    info = {"run": str(directory), "candidate": candidate_id, "artifact_ref": candidate["artifact_ref"],
            "requested_model": candidate.get("model", manifest["model"]),
            "kind": candidate.get("kind"), "trigger_mode": candidate.get("trigger_mode"), "harness": candidate.get("harness"),
            "manifest_fingerprint": manifest["fingerprint"], "candidate_fingerprint": json_digest(candidate),
            "price_fingerprint": json_digest(prices) if prices else None}
    tasks = {}
    for task in manifest["tasks"]:
        attempts = {}
        for repeat in range(1, manifest["repeats"] + 1):
            slot = Slot(task["id"], candidate_id, repeat)
            attempts[slot] = read_attempts(directory, manifest, slot)
        rows = [r["results"][candidate_id] for r in matrix_rows(directory, attempts, tasks={task["id"]: task})]
        tasks[task["id"]] = task_evidence(manifest, task, rows, list(attempts.values()), prices)
    return info, tasks


def compare_runs(arms, baseline=None, prices=None, *, exploratory=False):
    parsed = [parse_arm(v) for v in arms]
    labels = [label for label, _, _ in parsed]
    if len(set(labels)) != len(labels) or len(labels) < 2:
        raise EvalError("Comparison requires at least two uniquely labeled arms")
    baseline = baseline or labels[0]
    if baseline not in labels:
        raise EvalError(f"Unknown baseline arm: {baseline}")
    sources, evidence = {}, {}
    for label, directory, candidate in parsed:
        sources[label], evidence[label] = load_arm(directory, candidate, prices)
    comparisons = []
    for label in labels:
        if label == baseline:
            continue
        a, b = evidence[baseline], evidence[label]
        same_prices = sources[baseline]["price_fingerprint"] == sources[label]["price_fingerprint"]
        tasks = [compare_task_evidence(name, a.get(name), b.get(name), same_prices, exploratory)
                 for name in sorted(a.keys() | b.keys())]
        pair = {"baseline": baseline, "candidate": label, "tasks": tasks,
                "assessment": merge_evidence(tasks, a, b)}
        if exploratory and any(row["evidence_grade"] == "exploratory" for row in tasks):
            pair["exploratory_assessment"] = exploratory_merge_evidence(tasks, a, b)
        comparisons.append(pair)
    grades = {row["evidence_grade"] for pair in comparisons for row in pair["tasks"]}
    status = {"controlled": "compatible", "incompatible": "incompatible", "exploratory": "exploratory"}.get(
        next(iter(grades))) if len(grades) == 1 else "partial"
    return {"schema_version": 1, "status": status, "exploratory_deltas": exploratory,
            "arms": sources, "evidence": evidence, "comparisons": comparisons}


def _arm_summary_rows(result):
    pair_tasks = [{row["task_id"] for row in pair["tasks"] if not row["incompatible"]}
                  for pair in result["comparisons"]]
    compatible_tasks = sorted(set.intersection(*pair_tasks)) if pair_tasks else []
    if not compatible_tasks:
        return []
    lines = ["", "## 各候选跨题汇总（共同可比题）", "",
             f"汇总全部 {len(compatible_tasks)} 道非冲突题目上的通过率、资源消耗和缓存命中率（含失败和重试）。", "",
             "| 候选 | 通过 / 有效（计划） | 尝试（环境故障） | 输入 / 输出 token | 缓存命中率（全部 / 通过） | 完整 API 等价费用 | API 等价费用 / 通过 | 秒 / 通过 |",
             "| --- | ---: | ---: | ---: | --- | --- | --- | ---: |"]
    for label, tasks in result["evidence"].items():
        selected = [tasks[name] for name in compatible_tasks if name in tasks]
        if not selected:
            continue
        passed = sum(e["outcomes"]["passed"] for e in selected)
        valid = sum(e["outcomes"]["valid"] for e in selected)
        planned = sum(e["outcomes"]["planned"] for e in selected)
        attempts = sum(e["all_attempts"]["attempts"] for e in selected)
        infra = sum(e["all_attempts"]["infra_attempts"] for e in selected)
        all_inputs = sum(r["input_tokens"] for e in selected for r in e["all_attempts"]["usage"]["by_model"].values())
        all_outputs = sum(r["output_tokens"] for e in selected for r in e["all_attempts"]["usage"]["by_model"].values())
        has_tokens = any(e["all_attempts"]["usage"]["by_model"] or e["all_attempts"]["usage"]["total_tokens"] == 0 for e in selected)
        volumes = f"{number(all_inputs)} / {number(all_outputs)}" if has_tokens else "—"
        merged_all = {"by_model": {}}
        merged_pass = {"by_model": {}}
        for target_map, getter in ((merged_all, lambda e: e["all_attempts"]["usage"]),
                                   (merged_pass, lambda e: e["passed_usage"])):
            for e in selected:
                for model, counts in getter(e)["by_model"].items():
                    row = target_map["by_model"].setdefault(model, {"input_tokens": 0, "output_tokens": 0})
                    row["input_tokens"] += counts["input_tokens"]
                    row["output_tokens"] += counts["output_tokens"]
                    if c := counts.get("cache"):
                        cc = row.setdefault("cache", {"measured_input_tokens": 0, "read_input_tokens": 0})
                        cc["measured_input_tokens"] += c["measured_input_tokens"]
                        cc["read_input_tokens"] += c["read_input_tokens"]
        cache = f"{cache_fraction(merged_all)} / {cache_fraction(merged_pass)}"
        totals = [(e["all_attempts"]["pricing"]["estimated"] or {}).get("total") for e in selected]
        total_cost = None
        if all(totals):
            currencies = set().union(*(t.keys() for t in totals))
            total_cost = {cur: decimal_text(sum((Decimal(t.get(cur, "0")) for t in totals), Decimal(0)))
                          for cur in sorted(currencies)}
        cost_per_pass = ({cur: decimal_text(Decimal(val) / passed) for cur, val in total_cost.items()}
                         if total_cost and passed and valid == planned else None)
        secs = [e["all_attempts"]["seconds"] for e in selected]
        sec_per_pass = (round(sum(secs) / passed, 3)
                        if passed and valid == planned and all(s is not None for s in secs) else None)
        lines.append(f"| {table_value(label)} | {passed}/{valid}（{planned}） | {attempts}（{infra}） | {volumes} | "
                     f"{cache} | {amount_list(total_cost)} | {amount_list(cost_per_pass)} | {seconds_text(sec_per_pass)} |")
    return lines


def comparison_markdown(result):
    lines = ["# CapEval 跨运行对照", ""]
    for label, source in result["arms"].items():
        mode = " · ".join(v for v in (source["kind"], source["trigger_mode"], source["harness"]) if v)
        model = requested_model_display(source["requested_model"], native=bool(source["harness"]))
        lines.append(f"- {label} · {table_value(source['candidate'])} · {table_value(source['artifact_ref'])}"
                     + (f" · {mode}" if mode else "") + f" · 请求模型：{table_value(model)} · `{source['run']}`")
    lines += _arm_summary_rows(result)
    for pair in result["comparisons"]:
        a, b = pair["baseline"], pair["candidate"]
        lines += ["", f"## {a} 与 {b}", "", *assessment_markdown(pair), "",
                  "按 A → B 展示实测值；通过数的分母为有效验收次数，耗时取正常交付且通过的轮次中位数。"
                  "差值为 B−A，总资源差值包含失败和重试。缺少正式配对条件时，差值留空或标注为探索性。", "",
                  "| 任务 | 通过次数（A → B） | 通过率差值 | 执行秒数（A → B） | token 差值 | API 等价费用差值 |",
                  "| --- | --- | ---: | --- | ---: | --- |"]
        condition_groups = defaultdict(list)
        for row in pair["tasks"]:
            name = row["task_id"]
            if row["incompatible"]:
                lines.append(f"| {name} | 不可比（{condition_text(row['incompatible'])}） | — | — | — | — |")
                continue
            old, new = [result["evidence"][label][name]["outcomes"] for label in (a, b)]
            passes = " → ".join(f"{o['passed']}/{o['valid']}（计划 {o['planned']}）" for o in (old, new))
            if row["limitations"] or row["meter_limitations"]:
                condition_groups[tuple(row["limitations"]), tuple(row["meter_limitations"])].append(name)
            seconds = " → ".join(seconds_text(o["median_seconds"]) for o in (old, new))
            cost = row["cost_delta"]
            delta = percent(row["pass_delta_pp"], " 个百分点")
            if row["pass_delta_pp"] is not None and row["evidence_grade"] == "exploratory":
                delta += "（探索性）"
            lines.append(f"| {name} | {passes} | {delta} | {seconds} | "
                         f"{number(row['token_delta'])} | {cost_delta_text(cost)} |")
        if condition_groups:
            lines += ["", "**适用条件与计量限制（相同条件合并列出）**", ""]
            for (limits, meters), names in condition_groups.items():
                scope = f"全部 {len(names)} 题" if len(names) == len(pair["tasks"]) else (
                    f"{len(names)} 题：" + "、".join(names[:12])
                    + (f"（另 {len(names) - 12} 题）" if len(names) > 12 else ""))
                details = []
                if limits:
                    details.append("正式配对条件：" + condition_text(limits))
                if meters:
                    details.append("计量条件：" + condition_text(meters))
                lines.append(f"- {scope}；" + "；".join(details) + "。")
    lines += ["", "## 各候选的实测结果", "",
              "| 候选 | 任务 | 正常交付并通过 | 已观测 token | 用量完整轮次 | 已计价部分 | 完整 API 等价费用 | 计价条数 |",
              "| --- | --- | ---: | ---: | ---: | --- | --- | ---: |"]
    notes = []
    for label, tasks in result["evidence"].items():
        for task, evidence in tasks.items():
            stats, usage = evidence["outcomes"], evidence["usage"]
            if result["arms"][label].get("kind") == "skill" and stats.get("skill_activity"):
                notes.append(f"- {label} · {task} · " + skill_note(stats["skill_activity"]))
            price = evidence["pricing"]["estimated"] or {}
            conditions = evidence["conditions"]
            routes = [f"{observed_model_display(model)}（{', '.join(sorted({r[1] or r[2] or '档位未知' for r in values}))}）"
                      for model, values in conditions["routes"].items()]
            if conditions["observed_models"]:
                notes.append(f"- {label} · {task} · 实测模型 " + "、".join(
                    routes or [observed_model_display(model) for model in conditions["observed_models"]]) + "。")
            if conditions["unconfirmed_models"]:
                notes.append(f"- {label} · {task} · 部分请求缺少实际返回的模型标识，记录中的名称为 "
                             + "、".join(requested_model_display(model) for model in conditions["unconfirmed_models"]) + "。")
            observed = observed_tokens(usage)
            priced = f"{price['priced_observations']}/{price['observations']}" if price.get("observations") else "—"
            lines.append(f"| {label} | {task} | {stats['clean_passes']}/{stats['passed']} | {observed} | "
                         f"{usage['coverage']['complete']}/{stats['planned']} | {amount_list(price.get('observed'))} | "
                         f"{amount_list(price.get('total'))} | {priced} |")
            for key, measured in stats["metrics"].items():
                notes.append(f"- {label} · {task} · {table_value(key)} 中位数为 {measured['median']:g}"
                             f"（{measured['measured']} 次测量）。")
    if notes:
        lines += ["", "## 验收指标", "", *notes]
    lines += efficiency_markdown((f"{arm} / {task}", e["all_attempts"], e["passed_usage"])
                                 for arm, tasks in result["evidence"].items() for task, e in tasks.items())
    repeated = [(arm, task, e["outcomes"]) for arm, tasks in result["evidence"].items()
                for task, e in tasks.items() if e["outcomes"]["valid"] >= 2]
    if repeated:
        lines += ["", "## 重复试验", "", "区间为逐题通过率的 Wilson 95% 区间。仅列出至少有两次有效验收的组合。", "",
                  "| 候选 / 任务 | 通过率区间 | k | 至少一次通过 | 全部通过 |", "| --- | --- | ---: | ---: | ---: |"]
        for arm, task, stats in repeated:
            bounds = " – ".join(percent(100*x) for x in stats["wilson_95"]) if stats["wilson_95"] else "—"
            k = str(min(3, stats["valid"]))
            rep = stats["repeat_rates"].get(k)
            lines.append(f"| {arm} / {task} | {bounds} | {k if rep else '—'} | "
                         f"{percent(100*rep['pass_at_k']) if rep else '—'} | {percent(100*rep['pass_all_k']) if rep else '—'} |")
    return "\n".join(lines) + "\n"
