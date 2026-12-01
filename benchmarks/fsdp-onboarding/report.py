"""Render the FSDPTraining delivery and verification metrics from CapEval runs."""

import argparse
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import sys
from urllib.parse import quote, urlsplit
from urllib.request import url2pathname

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from cap_eval.pricing import summarize_pricing
from cap_eval.trials import validate_usage


HEADERS = (
    "模型", "全参还是lora", "交付耗时", "复跑耗时", "token输入", "token输出", "缓存命中率",
    "费用", "验证打回次数", "验证直接通过次数", "通过与否",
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


def loss_report(rows):
    lines = [
        "## 独立复跑的 loss 变化", "",
        "训练 loss 取自 rank 0 的逐步记录。每次复跑用各自预处理后的同一批固定样本测量训练前后 loss，括号内为相对变化。"
        "各方案的预处理可能不同，降幅用于核对各自的训练进展。", "",
        "| 方案 | 模型 | 训练模式 | 训练 loss（首步 → 末步） | 固定样本 loss（训练前 → 训练后） |",
        "| --- | --- | --- | ---: | ---: |",
    ]
    for scheme, model, mode, rank in rows:
        metrics = rank.get("metrics", [])
        training = UNKNOWN
        if metrics:
            first, last = metrics[0], metrics[-1]
            training = f"第 {first['step']} 步 {loss(first.get('loss'))}"
            if len(metrics) > 1:
                training += f" → 第 {last['step']} 步 {loss(last.get('loss'))}"
        before, after = rank.get("loss_before"), rank.get("loss_after")
        start, end = loss(before), loss(after)
        probe = UNKNOWN
        if start != UNKNOWN and end != UNKNOWN and before > 0:
            probe = f"{start} → {end}（{(after - before) / before:+.1%}）"
        elif start != UNKNOWN or end != UNKNOWN:
            probe = f"{start} → {end}"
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


def markdown(sources, recovery, output):
    protocols = {}
    manifests, selected, reports = {}, {}, {}
    for _, source in sources:
        report = reports[source] = read(source)
        manifest = evidence_path(source, report.get("source_manifest_uri", "manifest.json"))
        manifests[source] = read(manifest) if manifest.is_file() else {}
        environment = manifests[source].get("environment", {})
        scope_file = manifest.with_name("execution-scope.json")
        selected[source] = set(read(scope_file)["selected"]) if scope_file.is_file() else None
        protocols[source] = environment.get("evaluation_protocol") == "post-delivery"
    if all(protocols.values()):
        scope = "评测口径为交付后独立评分。候选可以自行运行原生训练并查看日志。"
        verification_note = (
            "验证打回和验证直接通过仅统计 Workflow 的交付前 NPU 开发短训。"
            "配置预检和代码审查各有独立回执，候选自行训练可查各自的 trace。通过与否以 CapEval 交付后的独立验收为准。"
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
    lines = [
        "# FSDPTraining 模型开箱对照", "",
        "同题对照使用同一任务输入、训练模式和 CapEval 独立验收。每行对应一次候选执行。" + scope, "",
        "- 交付耗时从候选启动到交付结束，包含开发、候选自检、代码审查和返修。复跑耗时来自 CapEval 在干净工作副本上的独立验收。",
        "- token 输入包含缓存输入。缓存命中率为缓存读取 token 除以全部输入 token，用量不全时留空。Workflow 用量包含开发和 reviewer，续接使用去重后的逐请求记录。",
        "- 费用列区分明确上报的扣费和按 API 价目表计算的估算。训练进程产生的 rank 指标由宿主复核，仍依赖训练代码的配合。",
        "- " + verification_note,
        "- “—”表示该项缺少可用证据。“归档”标记沿用已有的基线。独立验收通过且候选进程异常退出时标记“交付异常”。", "",
    ]
    groups = {}
    loss_rows = []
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
                    receipt = attempt / "independent-verification/verdict.json"
                    if receipt.is_file():
                        ranks = read(receipt).get("ranks", [])
                    elif evidence.get("source") == "import":
                        ranks = (evidence.get("verification") or {}).get("ranks", ranks)
                    derived = recovery.get(record_key(evidence), {}) if evidence else {}
                    if usage.get("source") in ("mindspeed_runner_codex", "mindspeed_runner_and_reviewer_codex"):
                        # Old Runner totals were cumulative across CLI resume. They are superseded
                        # only by measured native usage for this exact attempt.
                        usage = derived.get("usage", {})
                        book = (reports[source].get("pricing_snapshot") or {}).get("catalog") or manifest.get("pricing")
                        pricing = summarize_pricing([validate_usage(usage)], book) if usage else {}
                    if protocols[source]:
                        counts = verification_counts(attempt, shared=False) if arm == "mindspeed-workflow" else {}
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
                cells = [
                    MODELS.get(family, family), MODES[mode],
                    seconds(timing.get("candidate_seconds")), seconds(timing.get("verifier_seconds")),
                    *usage_cells(usage), fee(pricing),
                    str(counts["returned"]) if counts.get("returned") is not None else UNKNOWN,
                    str(counts["first_pass"]) if counts.get("first_pass") is not None else UNKNOWN,
                    status,
                ]
                candidate = candidates.get(arm, {})
                spec = {"candidate": candidate, "protocol": {key: manifest.get(key) for key in (
                        "environment", "model", "timeout_seconds", "verifier_timeout_seconds", "infra_retries",
                        "schedule", "cache_policy", "pinned_files", "tasks")}}
                digest = sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:8]
                group = (arm, label, digest, candidate.get("artifact_ref"))
                groups.setdefault(group, []).append((mode, verdict, cells))
                scheme = f"{ARMS[arm]} {group[1]}".strip()
                rank = next((item for item in ranks if item["rank"] == 0), {})
                loss_rows.append((scheme, cells[0], cells[1], rank))
    for (arm, label, digest, ref), rows in sorted(groups.items(), key=lambda item: list(ARMS).index(item[0][0])):
        heading = f"{ARMS[arm]} {label}".strip()
        lines.extend([f"## {heading}", ""])
        if ref:
            lines.extend([f"候选版本为 `{ref}`，配置摘要为 `{digest}`。", ""])
        totals = []
        for mode, name in MODES.items():
            results = [verdict for row_mode, verdict, _ in rows if row_mode == mode]
            if results:
                valid = results.count("pass") + results.count("fail")
                totals.append(f"{name} {results.count('pass')}/{valid} 通过（计划 {len(results)}，"
                              f"环境故障 {results.count('infra_error')}，待验收 {results.count('pending')}，缺失 {results.count('missing')}）")
        lines.extend(["，".join(totals) + "。", ""])
        lines.append("| " + " | ".join(HEADERS) + " |")
        lines.append("| " + " | ".join(["---", "---", *(["---:"] * 8), "---"]) + " |")
        lines.extend("| " + " | ".join(cells) + " |" for _, _, cells in rows)
        lines.append("")
    lines.extend(loss_report(loss_rows))
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", action="append", nargs=2, metavar=("VERSION", "CAP_EVAL_JSON"), required=True)
    parser.add_argument("--recovery", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    sources = [(label, Path(source)) for label, source in args.source]
    recovery = read(args.recovery) if args.recovery else {}
    args.output.write_text(markdown(sources, recovery, args.output), encoding="utf-8")


if __name__ == "__main__":
    main()
