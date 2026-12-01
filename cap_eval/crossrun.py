"""Compare manifest-bound candidate results without modifying archived runs."""

from pathlib import Path

from .config import SAFE_ID, load_manifest
from .pricing import cost_change, summarize_pricing
from .report import amount_list, matrix_rows, number, percent, seconds_text, summarize_usage, table_value
from .storage import EvalError, json_digest
from .task_stats import task_difference, task_sample
from .trials import VALID_VERDICTS, Slot, read_attempts


def parse_arm(value):
    label, eq, source = value.partition("=")
    directory, sep, candidate = source.rpartition(":")
    if not eq or not sep or not directory or not SAFE_ID.fullmatch(label) or not SAFE_ID.fullmatch(candidate):
        raise EvalError("Use --arm LABEL=RUN_DIRECTORY:CANDIDATE_ID")
    return label, Path(directory).resolve(), candidate


def task_conditions(manifest, task, candidate):
    pins = [*manifest.get("pinned_files", []), *task.get("pinned_files", [])]
    return {
        "inputs": {key: task[key]["sha256"] for key in ("prompt", "workspace", "benchflow_target") if key in task},
        "backend": task["backend"], "verifier": task.get("verifier"), "verifier_files": task.get("verifier_files", []),
        "pinned_files": sorted((f["path"], f["sha256"]) for f in pins),
        "task_environment": task.get("environment", {}), "environment": manifest.get("environment", {}),
        "runtime": manifest.get("runtime", {}), "model": manifest["model"], "harness": candidate.get("harness"),
        "timeout_seconds": manifest["timeout_seconds"], "verifier_timeout_seconds": manifest["verifier_timeout_seconds"],
    }


def load_arm(directory, candidate_id, override):
    manifest = load_manifest(directory)
    candidate = next((c for c in manifest["candidates"] if c["id"] == candidate_id), None)
    if candidate is None:
        raise EvalError(f"Run {directory} has no candidate {candidate_id}")
    prices = override or manifest.get("pricing")
    info = {"run": str(directory), "candidate": candidate_id, "artifact_ref": candidate["artifact_ref"],
            "kind": candidate.get("kind"), "trigger_mode": candidate.get("trigger_mode"), "harness": candidate.get("harness"),
            "manifest_fingerprint": manifest["fingerprint"], "candidate_fingerprint": json_digest(candidate),
            "price_fingerprint": json_digest(prices) if prices else None}
    tasks = {}
    for task in manifest["tasks"]:
        attempts = {}
        receipts = set()
        for repeat in range(1, manifest["repeats"] + 1):
            slot = Slot(task["id"], candidate_id, repeat)
            values = read_attempts(directory, manifest, slot)
            if values and values[-1].verdict in VALID_VERDICTS:
                receipt = values[-1].record.get("isolation")
                receipts.add(json_digest(receipt) if receipt else "unrecorded")
            attempts[slot] = values
        rows = [r["results"][candidate_id] for r in matrix_rows(directory, attempts)]
        usages = [r["usage"] for r in rows if r["verdict"] in VALID_VERDICTS]
        usage = summarize_usage(usages, expected=len(rows))
        pricing = summarize_pricing(usages, prices, expected=len(rows))
        conditions = task_conditions(manifest, task, candidate)
        conditions["observed_isolation"] = sorted(receipts)
        tasks[task["id"]] = {"conditions": conditions, "fingerprint": json_digest(conditions),
                             "outcomes": task_sample(rows), "usage": usage, "pricing": pricing,
                             "records": [r.get("record") for r in rows]}
    return info, tasks


def compare_runs(arms, baseline=None, prices=None):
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
        tasks = []
        for name in sorted(a.keys() | b.keys()):
            left, right = a.get(name), b.get(name)
            conflicts = ["missing_task"] if left is None or right is None else [
                k for k in left["conditions"] if left["conditions"][k] != right["conditions"][k]
                and (k != "observed_isolation" or (left["outcomes"]["valid"] and right["outcomes"]["valid"]))]
            row = {"task_id": name, "incompatible": conflicts}
            if left and right:
                models = [e["usage"]["by_model"].keys() for e in (left, right)]
                full_usage = all(e["usage"]["total_tokens"] is not None for e in (left, right))
                if all(models) and (models[0].isdisjoint(models[1]) or (full_usage and models[0] != models[1])):
                    conflicts.append("observed_models")
            if not conflicts and len(left["conditions"]["observed_isolation"]) > 1:
                conflicts.append("mixed_isolation")
            if not conflicts:
                old, new = left["outcomes"], right["outcomes"]
                row["change"], row["pass_delta_pp"] = task_difference(old, new)
                row["token_delta"] = row["cost_delta"] = None
                if old["planned"] == new["planned"] and row["change"] != "incomplete":
                    old_tokens, new_tokens = left["usage"]["total_tokens"], right["usage"]["total_tokens"]
                    if (old_tokens is not None and new_tokens is not None and
                            left["usage"]["by_model"].keys() == right["usage"]["by_model"].keys()):
                        row["token_delta"] = new_tokens - old_tokens
                    if sources[baseline]["price_fingerprint"] == sources[label]["price_fingerprint"]:
                        row["cost_delta"] = cost_change((left["pricing"]["estimated"] or {}).get("total"),
                                                        (right["pricing"]["estimated"] or {}).get("total"))
            tasks.append(row)
        comparisons.append({"baseline": baseline, "candidate": label, "tasks": tasks})
    counts = [not row["incompatible"] for comparison in comparisons for row in comparison["tasks"]]
    status = "compatible" if counts and all(counts) else "partial" if any(counts) else "incompatible"
    return {"schema_version": 1, "status": status, "arms": sources, "evidence": evidence, "comparisons": comparisons}


def comparison_markdown(result):
    lines = ["# CapEval 跨运行对照", ""]
    for label, source in result["arms"].items():
        mode = " · ".join(v for v in (source["kind"], source["trigger_mode"], source["harness"]) if v)
        lines.append(f"- {label} · {table_value(source['candidate'])} · {table_value(source['artifact_ref'])}"
                     + (f" · {mode}" if mode else "") + f" · `{source['run']}`")
    for pair in result["comparisons"]:
        a, b = pair["baseline"], pair["candidate"]
        lines += ["", f"## {a} 与 {b}", "", "通过数的分母为有效验收次数，耗时取正常交付且通过的轮次中位数。", "",
                  "| 任务 | 通过次数 | 通过率变化 | 执行秒数 | token 差值 | API 等价费用差值 |",
                  "| --- | --- | ---: | --- | ---: | --- |"]
        for row in pair["tasks"]:
            name = row["task_id"]
            if row["incompatible"]:
                lines.append(f"| {name} | 不可比（{', '.join(row['incompatible'])}） | — | — | — | — |")
                continue
            old, new = [result["evidence"][label][name]["outcomes"] for label in (a, b)]
            passes = " → ".join(f"{o['passed']}/{o['valid']}（计划 {o['planned']}）" for o in (old, new))
            seconds = " → ".join(seconds_text(o["median_seconds"]) for o in (old, new))
            cost = row["cost_delta"]
            lines.append(f"| {name} | {passes} | {percent(row['pass_delta_pp'], ' 个百分点')} | {seconds} | "
                         f"{number(row['token_delta'])} | {amount_list({cost['currency']: cost['delta']} if cost else None)} |")
    lines += ["", "## 各候选的实测结果", "",
              "| 候选 | 任务 | 正常交付并通过 | 已观测 token | 用量完整轮次 | 已计价部分 | 完整 API 等价费用 | 计价条数 |",
              "| --- | --- | ---: | ---: | ---: | --- | --- | ---: |"]
    notes = []
    for label, tasks in result["evidence"].items():
        for task, evidence in tasks.items():
            stats, usage = evidence["outcomes"], evidence["usage"]
            price = evidence["pricing"]["estimated"] or {}
            observed = number(usage["observed_total_tokens"]) if usage["by_model"] else "—"
            priced = f"{price['priced_observations']}/{price['observations']}" if price.get("observations") else "—"
            lines.append(f"| {label} | {task} | {stats['clean_passes']}/{stats['passed']} | {observed} | "
                         f"{usage['coverage']['complete']}/{stats['planned']} | {amount_list(price.get('observed'))} | "
                         f"{amount_list(price.get('total'))} | {priced} |")
            for key, measured in stats["metrics"].items():
                notes.append(f"- {label} · {task} · {table_value(key)} 中位数为 {measured['median']:g}"
                             f"（{measured['measured']} 次测量）。")
    if notes:
        lines += ["", "## 验收指标", "", *notes]
    if any("unrecorded" in e["conditions"]["observed_isolation"] for tasks in result["evidence"].values()
           for e in tasks.values()):
        lines += ["", "部分归档缺少验收方记录的隔离信息。这些结果只能按清单中已知的条件比较。"]
    return "\n".join(lines) + "\n"
