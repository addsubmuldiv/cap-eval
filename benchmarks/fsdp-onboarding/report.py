"""Render the FSDPTraining per-task delivery and verification diagnostics from CapEval runs."""

import argparse
from collections import Counter
import hashlib
import json
from math import isfinite
from pathlib import Path
import re
from statistics import median
import sys
from urllib.parse import quote, urlsplit
from urllib.request import url2pathname

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from cap_eval.accounting.pricing import summarize_pricing
from cap_eval.accounting.usage import validate_usage


HEADERS = (
    "模型", "全参还是lora", "交付耗时", "复跑耗时", "token输入", "token输出", "缓存命中率",
    "费用", "验证打回次数", "验证直接通过次数", "训练 loss（首步 → 末步）",
    "固定样本 loss（训练前 → 训练后）", "通过与否",
)
MODELS = {
    "minicpm5": "MiniCPM5-2B-Base",
    "lfm3": "LFM3-1.7B-Base",
    "minicpmv": "MiniCPM-V-4.7-1B",
    "lfm-moe": "LFM2.5-24B-A2B-Base",
}
ARMS = {"mindspeed-workflow": "Workflow", "integration-skill": "Skill", "raw-codex": "原生 Agent"}
MODES = {"full": "全参", "lora": "LoRA"}
VERDICTS = {"pass": "通过", "fail": "失败", "infra_error": "环境故障", "pending": "待验收", "missing": "缺失"}
UNKNOWN = "—"


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def record_key(record):
    return "/".join(str(record[key]) for key in ("manifest_fingerprint", "task_id", "candidate_id", "repeat", "attempt"))


def evidence_path(source, reference):
    uri = urlsplit(reference)
    if uri.scheme == "file":
        return Path(url2pathname(("//" + uri.netloc if uri.netloc else "") + uri.path)).resolve()
    return (source.parent / reference).resolve()


def verification_counts(attempt, *, shared=True):
    patterns = ["checks/*/verdict.json"]
    if shared:
        patterns.append("self-checks/*/verification/verdict.json")
    receipts = [
        (path.stat().st_mtime_ns, read(path)["verdict"])
        for pattern in patterns
        for path in attempt.glob(pattern)
    ]
    scored = [(stamp, verdict) for stamp, verdict in receipts if verdict in ("pass", "fail")]
    first = min((stamp for stamp, _ in scored), default=None)
    first_verdicts = {verdict for stamp, verdict in scored if stamp == first}
    return {
        "returned": sum(verdict == "fail" for _, verdict in scored)
        if receipts or (shared and (attempt / "self-checks").is_dir()) else None,
        "first_pass": int("pass" in first_verdicts) if len(first_verdicts) == 1 else None,
        "infra": sum(verdict == "infra_error" for _, verdict in receipts),
    }


def workflow_verification_counts(attempt):
    journal = attempt / "state_transitions.jsonl"
    if not journal.is_file():
        journal = attempt / "candidate/state_transitions.jsonl"
    if not journal.is_file():
        return {}
    try:
        transitions = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, ValueError):
        return {}

    results = {}
    for transition in transitions:
        if transition.get("from") != "develop":
            continue
        gates = [item.get("gate") for item in transition.get("skipped_gates", [])]
        gates.append(transition.get("gate"))
        for gate in gates:
            receipt = (gate or {}).get("receipt") or {}
            directory = receipt.get("evidence_dir", "").replace("\\", "/")
            verdict = receipt.get("verdict")
            if re.fullmatch(r"checks/[A-Za-z0-9_-]+", directory) and verdict in ("pass", "fail"):
                results.setdefault(directory, (verdict, transition.get("to") == "develop",
                                               not receipt.get("automatic_retry_from")))
    if not results:
        return {}
    first_verdict, _, direct = next(iter(results.values()))
    return {"returned": sum(verdict == "fail" and resumed for verdict, resumed, _ in results.values()),
            "first_pass": int(first_verdict == "pass" and direct)}


def usage_cells(usage):
    counts = list(usage.get("by_model", {}).values())
    if not counts:
        return UNKNOWN, UNKNOWN, UNKNOWN
    inputs = sum(row["input_tokens"] for row in counts)
    outputs = sum(row["output_tokens"] for row in counts)
    measured = sum(row.get("cache", {}).get("measured_input_tokens", 0) for row in counts)
    cached = sum(row.get("cache", {}).get("read_input_tokens", 0) for row in counts)
    complete = usage.get("coverage") == "complete"
    suffix = "" if complete else "（部分）"
    rate = f"{cached / inputs:.1%}" if complete and inputs and measured == inputs else UNKNOWN
    return f"{inputs:,}{suffix}", f"{outputs:,}{suffix}", rate


def fee(pricing):
    billed = [entry for entry in pricing.get("reported", []) if entry["kind"] == "billed"]
    if billed:
        return " / ".join(f"{entry['unit']} {entry['amount']}（扣费）" for entry in billed)
    estimated = (pricing.get("estimated") or {}).get("total") or {}
    return " / ".join(f"{currency} {amount}（估算）" for currency, amount in estimated.items()) or UNKNOWN


def seconds(value):
    return UNKNOWN if value is None else f"{value:,.1f} 秒"


def loss(value):
    return f"{value:.4f}" if type(value) in (int, float) and isfinite(value) else UNKNOWN


def loss_summary(rank):
    metrics = rank.get("metrics", [])
    training = UNKNOWN
    if metrics:
        first, last = metrics[0], metrics[-1]
        training = f"第 {first['step']} 步 {loss(first.get('loss'))}"
        if len(metrics) > 1:
            training += f" → 第 {last['step']} 步 {loss(last.get('loss'))}"
    before, after = rank.get("loss_before"), rank.get("loss_after")
    start, end = loss(before), loss(after)
    if start != UNKNOWN and end != UNKNOWN and before > 0:
        change = (after - before) / before
        percentage = f"{change:+.2%}" if abs(change) < 0.001 else f"{change:+.1%}"
        probe = f"{start} → {end}（{percentage}）"
    elif start != UNKNOWN or end != UNKNOWN:
        probe = f"{start} → {end}"
    else:
        probe = UNKNOWN
    return training, probe


def loss_report(rows):
    lines = [
        "## 独立复跑的 loss 变化", "",
        "训练 loss 取自 rank 0 的逐步记录。每次复跑用各自预处理后的同一批固定样本测量训练前后 loss，括号内为相对变化。"
        "各方案的预处理可能不同，降幅用于核对各自的训练进展。", "",
        "| 方案 | 模型 | 训练模式 | 训练 loss（首步 → 末步） | 固定样本 loss（训练前 → 训练后） |",
        "| --- | --- | --- | ---: | ---: |",
    ]
    for scheme, model, mode, rank in rows:
        training, probe = loss_summary(rank)
        lines.append(f"| {scheme} | {model} | {mode} | {training} | {probe} |")
    lines.append("")
    for scheme, model, mode, rank in rows:
        if not (metrics := rank.get("metrics")):
            continue
        lines.extend([
            "<details>", f"<summary>{scheme} · {model} · {mode} · 逐步训练 loss</summary>", "",
            "| 训练步 | loss |", "| ---: | ---: |",
        ])
        lines.extend(f"| {step['step']} | {loss(step.get('loss'))} |" for step in metrics)
        lines.extend(["", "</details>", ""])
    return lines


def sha256_hex(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def workload_key(recipe, ranks):
    if not sha256_hex(recipe) or not ranks:
        return None
    if any(not isinstance(rank, dict) or type(rank.get("rank")) is not int or type(rank.get("world_size")) is not int
           for rank in ranks):
        return None
    ordered = sorted(ranks, key=lambda rank: rank["rank"])
    if [rank["rank"] for rank in ordered] != list(range(len(ordered))):
        return None
    signatures = []
    for rank in ordered:
        workload = rank.get("workload")
        steps = rank.get("optimizer_steps")
        if not isinstance(workload, dict) or rank["world_size"] != len(ordered) or type(steps) is not int:
            return None
        training, probe = workload.get("training"), workload.get("probe")
        if not all(isinstance(batch, list) and batch and all(sha256_hex(value) for value in batch)
                   for batch in (training, probe)) or len(training) != steps:
            return None
        signatures.append((rank.get("model_type"), rank.get("layers"), rank.get("sharded_modules"),
                           tuple(training), tuple(probe)))
    return recipe, tuple(signatures)


def step_times(ranks):
    per_rank = []
    for rank in ranks:
        metrics = rank.get("metrics", [])
        if [step.get("step") for step in metrics] != list(range(1, rank["optimizer_steps"] + 1)):
            return []
        times = [step.get("step_seconds") for step in metrics]
        if any(type(time) not in (int, float) or not isfinite(time) or time <= 0 for time in times):
            return []
        per_rank.append(times)
    if not per_rank or len({len(times) for times in per_rank}) != 1:
        return []
    return [max(times) for times in zip(*per_rank)]


def workload_report(rows):
    lines = [
        "## 固定配方的训练批次与步耗时对照", "",
        "在同一道题中，只有独立验收通过、配方摘要、模型与分片拓扑以及各 rank 批次指纹与另一方案完全一致的复跑，"
        "才在此表并列展示 loss 和单步耗时。每步取各 rank 的最大耗时，后续步中位数从第 2 步算起。"
        "说明：训练步批次指纹精确覆盖文本 token 及紧凑整数元数据，但多模态浮点图像张量仅覆盖形状和数据类型，"
        "不能据此判断图像内容相同（保留样本探针批次则覆盖完整张量内容）。", "",
        "| 方案 | 模型 | 训练模式 | 轮次 | 训练 loss（首步 → 末步） | 固定样本 loss（训练前 → 训练后） | 首步耗时 | 后续步中位耗时 | 对照证据 |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    cohorts = {}
    for row in rows:
        if row["key"] is not None:
            cohorts.setdefault(row["task"], {}).setdefault(row["key"], set()).add(row["scheme"])
    for row in rows:
        key = row["key"]
        training, probe, first, warm = (UNKNOWN,) * 4
        if row["verdict"] != "pass":
            status = "独立验收失败" if row["verdict"] == "fail" else VERDICTS[row["verdict"]]
        elif key is None:
            status = "配方、批次指纹或拓扑证据缺失"
        else:
            by_key = cohorts[row["task"]]
            peers = by_key[key] - {row["scheme"]}
            if peers:
                training, probe = loss_summary(row["rank_zero"])
                status = "批次指纹一致 · " + "、".join(sorted(peers))
                times = step_times(row["ranks"])
                if times:
                    first = f"{times[0]:.3f} 秒"
                    if len(times) > 1:
                        warm = f"{median(times[1:]):.3f} 秒"
                else:
                    status += "（步耗时证据缺失）"
            else:
                other = [item for item, schemes in by_key.items() if schemes - {row["scheme"]}]
                if any(item[0] == key[0] for item in other):
                    status = "实际批次或拓扑不一致"
                elif other:
                    status = "冻结配方不一致"
                else:
                    status = "缺少另一方案的可用结果"
        cells = [row["scheme"], row["model"], row["mode"], str(row["repeat"]),
                 training, probe, first, warm, status]
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")
    return lines


def markdown(sources, recovery, output, *, group_by_task=False):
    protocols = {}
    fixed_recipes = {}
    manifests, selected, reports = {}, {}, {}
    for _, source in sources:
        report = reports[source] = read(source)
        manifest = evidence_path(source, report.get("source_manifest_uri", "manifest.json"))
        manifests[source] = read(manifest) if manifest.is_file() else {}
        environment = manifests[source].get("environment", {})
        scope_file = manifest.with_name("execution-scope.json")
        selected[source] = set(read(scope_file)["selected"]) if scope_file.is_file() else None
        protocols[source] = environment.get("evaluation_protocol") == "post-delivery"
        fixed_recipes[source] = environment.get("training_recipe_contract") == "fixed-v1"
    fixed_recipe = all(fixed_recipes.values())
    if not fixed_recipe and any(fixed_recipes.values()):
        raise ValueError("Render fixed-recipe and flexible-recipe evaluations in separate reports")
    if all(protocols.values()):
        scope = "评测口径为交付后独立评分。候选可以自行运行原生训练并查看日志。"
        verification_note = (
            "验证打回按 Runner 的 NPU 门禁失败后退回开发的次数统计，首次 NPU 门禁通过记 1。"
            "配置预检、代码审查和候选自测可在各自回执或 trace 查看。通过与否以 CapEval 交付后的独立验收为准。"
            "“复评”沿用原候选的补丁、交付耗时和 token，只重新运行独立验收。"
        )
    elif not any(protocols.values()):
        scope = "该批次采用共享 CapEval 自检口径。"
        verification_note = (
            "验证打回统计交付前的 CapEval 自检和 Workflow 短训门禁给出的失败回执，环境故障和代码审查另计。"
            "首次有效验证通过记 1，首次失败记 0。通过与否以最后一次独立验收为准。"
        )
    else:
        raise ValueError("Render shared-self-check and post-delivery evaluations in separate reports")
    if fixed_recipe:
        scope += "复跑使用任务冻结的训练配置和拉起脚本。"
    loss_note = ("两列 loss 取独立复跑的 rank 0。训练 loss 来自首末两步各自的训练批次，"
                 "批次可能不同。固定样本 loss 在训练前后用同一批保留样本测量，括号内为相对变化。")
    if not fixed_recipe:
        loss_note += "各方案的预处理可能不同，降幅用于核对各自的训练进展。"
    lines = [
        "# FSDPTraining 模型开箱逐题诊断", "",
        "本报告展示每个试次的交付与独立复跑证据；跨轮次对比、条件核验与重试用量统计请使用 `cap-eval compare`。" + scope, "",
        "- 交付耗时从候选启动到交付结束，包含开发、候选自检、代码审查和返修。复跑耗时来自 CapEval 在干净工作副本上的独立验收。",
        "- token 输入包含缓存输入。缓存命中率为缓存读取 token 除以全部输入 token，用量不全时留空。Workflow 用量包含开发和 reviewer，续接使用去重后的逐请求记录。",
        "- 费用列区分明确上报的扣费和按 API 价目表计算的估算。训练进程产生的 rank 指标由宿主复核，仍依赖训练代码的配合。",
        "- " + verification_note,
        "- " + loss_note,
        "- “—”表示该项缺少可用证据。“归档”标记沿用已有的基线。独立验收通过且候选进程异常退出时标记“交付异常”。", "",
    ]
    groups = {}
    task_rows = {}
    workload_rows = []
    seen = set()
    for label, source in sources:
        manifest = manifests[source]
        candidates = {item["id"]: item for item in manifest.get("candidates", [])}
        for row in reports[source]["matrix"]:
            family, mode = row["task_id"].rsplit("-", 1)
            for arm, result in row["results"].items():
                verdict = result["verdict"]
                if verdict == "missing" and selected[source] is not None and arm not in selected[source]:
                    continue
                record_path = result.get("record")
                usage = result.get("usage", {})
                pricing = result.get("pricing", {})
                ranks = result.get("ranks", [])
                verification = result.get("verification") or {}
                counts = {}
                status = VERDICTS[verdict]
                identity = (source.resolve(), row["task_id"], arm, row.get("repeat"))
                if record_path:
                    path = evidence_path(source, record_path)
                    attempt = path.parent
                    record = attempt / "record.json"
                    evidence = read(record) if record.is_file() else {}
                    identity = ("path", path)
                    if evidence.get("execution_id"):
                        identity = ("execution", evidence["execution_id"])
                    elif evidence.get("started_at") and evidence.get("finished_at"):
                        identity = (record_key(evidence), evidence["started_at"], evidence["finished_at"])
                    incident = attempt / "network-interruption.json"
                    if verdict == "fail" and evidence and incident.is_file():
                        interruption = read(incident)
                        if (interruption.get("reason") == "candidate_proxy_interrupted"
                                and interruption.get("record_sha256") == hashlib.sha256(record.read_bytes()).hexdigest()):
                            verdict = "infra_error"
                            status = "环境故障（代理中断）"
                    receipt = attempt / "independent-verification/verdict.json"
                    if receipt.is_file():
                        verification = read(receipt)
                        ranks = verification.get("ranks", [])
                    elif evidence.get("verification") or evidence.get("source") == "import" or fixed_recipe:
                        verification = evidence.get("verification") or verification
                        ranks = verification.get("ranks", ranks)
                    derived = recovery.get(record_key(evidence), {}) if evidence else {}
                    if usage.get("source") in ("mindspeed_runner_codex", "mindspeed_runner_and_reviewer_codex"):
                        # Old Runner totals were cumulative across CLI resume. They are superseded
                        # only by measured native usage for this exact attempt.
                        usage = derived.get("usage", {})
                        book = (reports[source].get("pricing_snapshot") or {}).get("catalog") or manifest.get("pricing")
                        pricing = summarize_pricing([validate_usage(usage)], book) if usage else {}
                    if protocols[source]:
                        counts = workflow_verification_counts(attempt) if arm == "mindspeed-workflow" else {}
                    else:
                        counts = derived.get("verification")
                        if counts is None:
                            counts = {} if result.get("origin") == "archived" else verification_counts(attempt)
                    try:
                        link = path.relative_to(output.parent.resolve()).as_posix()
                    except ValueError:
                        link = path.as_posix()
                    status = f"[{status}]({quote(link, safe='/:')})"
                if identity in seen:
                    continue
                seen.add(identity)
                if result.get("origin") == "archived":
                    status += "（归档）"
                elif protocols[source] and result.get("source") == "import":
                    status += "（复评）"
                timing = result.get("timing", {})
                if verdict == "pass" and (
                    timing.get("candidate_status") == "timeout"
                    or timing.get("candidate_returncode") not in (0, None)
                ):
                    status += "（交付异常）"
                rank = next((item for item in ranks if isinstance(item, dict) and item.get("rank") == 0), {})
                cells = [
                    MODELS.get(family, family), MODES[mode],
                    seconds(timing.get("candidate_seconds")), seconds(timing.get("verifier_seconds")),
                    *usage_cells(usage), fee(pricing),
                    str(counts["returned"]) if counts.get("returned") is not None else UNKNOWN,
                    str(counts["first_pass"]) if counts.get("first_pass") is not None else UNKNOWN,
                    *loss_summary(rank), status,
                ]
                candidate = candidates.get(arm, {})
                spec = {"candidate": candidate, "protocol": {key: manifest.get(key) for key in (
                        "environment", "model", "timeout_seconds", "verifier_timeout_seconds", "infra_retries",
                        "schedule", "cache_policy", "pinned_files", "tasks")}}
                digest = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:8]
                group = (arm, label, digest, candidate.get("artifact_ref"))
                groups.setdefault(group, []).append((mode, verdict, cells))
                scheme = f"{ARMS[arm]} {label}".strip()
                slot = (row["task_id"], row.get("repeat", 1))
                if group_by_task:
                    task_rows.setdefault(slot, []).append((arm, [*cells[:2], scheme, *cells[2:]]))
                if fixed_recipe and not group_by_task:
                    comparison_verdict = verification.get("verdict", verdict) if verdict == "pass" else verdict
                    independently_passed = verdict == verification.get("verdict") == "pass"
                    workload_rows.append({
                        "scheme": scheme, "model": cells[0], "mode": cells[1], "task": row["task_id"],
                        "repeat": row.get("repeat", 1), "verdict": comparison_verdict,
                        "rank_zero": rank, "ranks": ranks,
                        "key": workload_key(verification.get("recipe_sha256"), ranks) if independently_passed else None,
                    })
    if group_by_task:
        headers = [*HEADERS[:2], "方案", *HEADERS[2:]]
        lines.extend(["## 按题对照", "", "| " + " | ".join(headers) + " |",
                      "| " + " | ".join(["---"] * 3 + ["---:"] * 10 + ["---"]) + " |"])
        for rows in task_rows.values():
            lines.extend("| " + " | ".join(cells) + " |" for _, cells in
                         sorted(rows, key=lambda item: list(ARMS).index(item[0])))
        lines.extend(["", "## 结果汇总", "", "| 方案 | 通过 | 失败 | 其他原因 |", "| --- | ---: | ---: | --- |"])
        for (arm, label, _, _), rows in sorted(groups.items(), key=lambda item: list(ARMS).index(item[0][0])):
            counts = Counter(verdict for _, verdict, _ in rows)
            passed = counts.pop("pass", 0)
            failed = counts.pop("fail", 0)
            other = "0"
            if counts:
                breakdown = "、".join(f"{VERDICTS[verdict]} {count}" for verdict, count in counts.items())
                other = f"{sum(counts.values())}（{breakdown}）"
            scheme = f"{ARMS[arm]} {label}".strip()
            lines.append(f"| {scheme} | {passed} | {failed} | {other} |")
        return "\n".join([*lines, ""])
    for (arm, label, digest, ref), rows in sorted(groups.items(), key=lambda item: list(ARMS).index(item[0][0])):
        heading = f"{ARMS[arm]} {label}".strip()
        lines.extend([f"## {heading}", ""])
        if ref:
            lines.extend([f"候选版本为 `{ref}`，配置摘要为 `{digest}`。", ""])
        totals = []
        for mode, name in MODES.items():
            verdicts = [verdict for row_mode, verdict, _ in rows if row_mode == mode]
            if verdicts:
                valid = verdicts.count("pass") + verdicts.count("fail")
                totals.append(f"{name} {verdicts.count('pass')}/{valid} 通过（计划 {len(verdicts)}，"
                              f"环境故障 {verdicts.count('infra_error')}，待验收 {verdicts.count('pending')}，缺失 {verdicts.count('missing')}）")
        lines.extend(["，".join(totals) + "。", ""])
        lines.append("| " + " | ".join(HEADERS) + " |")
        lines.append("| " + " | ".join(["---", "---", *(["---:"] * 10), "---"]) + " |")
        lines.extend("| " + " | ".join(cells) + " |" for _, _, cells in rows)
        lines.append("")
    if fixed_recipe and len(groups) > 1:
        lines.extend(workload_report(workload_rows))
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", action="append", nargs=2, metavar=("VERSION", "CAP_EVAL_JSON"), required=True)
    parser.add_argument("--group-by-task", action="store_true", help="Place schemes side by side by task and repeat")
    parser.add_argument("--recovery", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    sources = [(label, Path(source)) for label, source in args.source]
    recovery = read(args.recovery) if args.recovery else {}
    args.output.write_text(markdown(sources, recovery, args.output, group_by_task=args.group_by_task), encoding="utf-8")


if __name__ == "__main__":
    main()
