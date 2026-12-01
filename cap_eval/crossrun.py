"""Compare manifest-bound candidate results without modifying archived runs."""

from pathlib import Path

from .config import SAFE_ID, load_manifest
from .report import (amount_list, assessment_markdown, compare_task_evidence, condition_text, efficiency_markdown, matrix_rows,
                     number, observed_tokens, percent, seconds_text, skill_note, table_value, task_evidence)
from .storage import EvalError, json_digest
from .task_stats import merge_evidence, pareto_outcome
from .trials import Slot, read_attempts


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
        rows = [r["results"][candidate_id] for r in matrix_rows(directory, attempts)]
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
        comparisons.append({"baseline": baseline, "candidate": label, "tasks": tasks,
                            "assessment": merge_evidence(tasks, a, b)})
    grades = {row["evidence_grade"] for pair in comparisons for row in pair["tasks"]}
    status = {"controlled": "compatible", "incompatible": "incompatible", "exploratory": "exploratory"}.get(
        next(iter(grades))) if len(grades) == 1 else "partial"
    return {"schema_version": 1, "status": status, "exploratory_deltas": exploratory,
            "arms": sources, "evidence": evidence, "comparisons": comparisons}


def comparison_markdown(result):
    lines = ["# CapEval 跨运行对照", ""]
    for label, source in result["arms"].items():
        mode = " · ".join(v for v in (source["kind"], source["trigger_mode"], source["harness"]) if v)
        lines.append(f"- {label} · {table_value(source['candidate'])} · {table_value(source['artifact_ref'])}"
                     + (f" · {mode}" if mode else "") + f" · 请求模型 {source['requested_model']} · `{source['run']}`")
    for pair in result["comparisons"]:
        a, b = pair["baseline"], pair["candidate"]
        lines += ["", f"## {a} 与 {b}", "", *assessment_markdown(pair), "",
                  "通过数的分母为有效验收次数，耗时取正常交付且通过的轮次中位数。总差值包含失败和重试。", "",
                  "| 任务 | 通过次数 | 通过率变化 | 执行秒数 | token 差值 | API 等价费用差值 |",
                  "| --- | --- | ---: | --- | ---: | --- |"]
        for row in pair["tasks"]:
            name = row["task_id"]
            if row["incompatible"]:
                lines.append(f"| {name} | 不可比（{condition_text(row['incompatible'])}） | — | — | — | — |")
                continue
            old, new = [result["evidence"][label][name]["outcomes"] for label in (a, b)]
            passes = " → ".join(f"{o['passed']}/{o['valid']}（计划 {o['planned']}）" for o in (old, new))
            if row["limitations"]:
                passes += " · 探索性（" + condition_text(row["limitations"]) + "）"
            if row["meter_limitations"]:
                passes += " · 计量条件（" + condition_text(row["meter_limitations"]) + "）"
            seconds = " → ".join(seconds_text(o["median_seconds"]) for o in (old, new))
            cost = row["cost_delta"]
            lines.append(f"| {name} | {passes} | {percent(row['pass_delta_pp'], ' 个百分点')} | {seconds} | "
                         f"{number(row['token_delta'])} | {amount_list({cost['currency']: cost['delta']} if cost else None)} |")
        labels = {"candidate_dominates": "对照占优", "baseline_dominates": "基线占优", "tied": "持平",
                  "tradeoff": "各有取舍", "insufficient_evidence": "证据不足"}
        lines += ["", "逐题比较通过率、正常交付率、每次通过的 API 等价费用和耗时，以及任务预先指定的验收指标。", "",
                  *[f"- {name} · {labels[value]}" for name, value in pair["assessment"]["pareto"].items()]]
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
            routes = [f"{model}（{', '.join(sorted({r[1] or r[2] or '档位未知' for r in values}))}）"
                      for model, values in conditions["routes"].items()]
            if conditions["observed_models"]:
                notes.append(f"- {label} · {task} · 实测模型 " + "、".join(routes or conditions["observed_models"]) + "。")
            if conditions["unconfirmed_models"]:
                notes.append(f"- {label} · {task} · 部分请求缺少实际返回的模型标识，记录中的名称为 "
                             + "、".join(conditions["unconfirmed_models"]) + "。")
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
    lines += ["", "## 重复试验", "", "区间为逐题通过率的 Wilson 95% 区间。至少两次有效验收时列出重复试验的结果。", "",
              "| 候选 / 任务 | 通过率区间 | k | 至少一次通过 | 全部通过 |", "| --- | --- | ---: | ---: | ---: |"]
    for arm, tasks in result["evidence"].items():
        for task, e in tasks.items():
            stats = e["outcomes"]
            bounds = " – ".join(percent(100*x) for x in stats["wilson_95"]) if stats["wilson_95"] else "—"
            k = str(min(3, stats["valid"]))
            rep = stats["repeat_rates"].get(k) if stats["valid"] >= 2 else None
            lines.append(f"| {arm} / {task} | {bounds} | {k if rep else '—'} | "
                         f"{percent(100*rep['pass_at_k']) if rep else '—'} | {percent(100*rep['pass_all_k']) if rep else '—'} |")
    return "\n".join(lines) + "\n"
