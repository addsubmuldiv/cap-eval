"""Describe the final delivery and acceptance without parsing candidate logs."""

from html import escape
import re

PHASES = {
    "preflight": "运行环境预检失败，候选未启动",
    "delivery": "最终交付失败",
    "read_delivery": "读取交付物失败",
    "verification": "独立验收未通过",
    "unknown": "最终结果失败",
}


def failure(record):
    judgment = record.get("judgment")
    result = judgment or record
    if result["verdict"] not in ("fail", "infra_error", "verification_error"):
        return None

    verification, candidate, verifier = (record.get(key) for key in ("verification", "execution", "verifier_execution"))
    verification = verification if isinstance(verification, dict) else {}
    candidate = candidate if isinstance(candidate, dict) else {}
    verifier = verifier if isinstance(verifier, dict) else {}
    phase = verification.get("phase")
    phase = phase if isinstance(phase, str) and phase in PHASES else None
    detail = result.get("reason") or (verification.get("reason") if not judgment else None)
    source = "judgment" if judgment else verification.get("verdict_source")
    note = None

    if not judgment and candidate.get("failure_phase") == "preflight":
        phase, source = "preflight", "runner"
    elif not judgment and candidate.get("failure_phase") == "read_delivery":
        phase, source = "read_delivery", "runner"
    elif not judgment and not verification and (candidate.get("failure_phase") == "delivery"
                                               or candidate.get("status") == "start_error"
                                               or (result["verdict"] == "infra_error" and not verifier
                                                   and candidate.get("returncode") == 70)):
        phase, source = "delivery", "runner"
    elif not judgment and verifier and not verification:
        phase, source = "verification", "runner"
    elif not judgment and verification:
        phase = phase or "verification"
        source = source or "verifier"
    elif not judgment and candidate.get("status") == "timeout":
        phase, source = "delivery", "runner"

    if not judgment and phase != "delivery" and candidate.get("status") == "timeout":
        note = "候选超时"
    elif not judgment and phase != "delivery" and candidate.get("returncode") not in (None, 0):
        if type(candidate["returncode"]) is int:
            note = f"候选退出码 {candidate['returncode']}"

    prefix = PHASES[phase or "unknown"]
    if source == "judgment":
        prefix = "[人工] 验收未通过"
    elif source == "reviewer_tool":
        prefix = f"[工具:{verification.get('verdict_tool') or '未知'}] {prefix}"
    elif source == "reviewer":
        prefix = f"[审查] {prefix}"
    elif result["verdict"] == "infra_error" and phase == "verification":
        prefix = "验收超时" if verifier.get("status") == "timeout" else "独立验收未完成"
    elif result["verdict"] == "infra_error" and source is None:
        prefix = "基础设施故障"
    if result["verdict"] == "verification_error":
        prefix, phase = "验收执行错误（未判定任务通过或失败）", "verification"
    if phase == "delivery" and candidate.get("status") == "timeout":
        prefix += "：候选超时"
    detail = detail.strip() if isinstance(detail, str) else None
    summary = " · ".join(part for part in (note, f"{prefix}：{detail}" if detail else prefix) if part)
    category = verification.get("category") if not judgment else None
    citations = verification.get("citations") if not judgment else None
    return {"source": source or record.get("source", "unknown"), "phase": phase or "unknown",
            "summary": summary, "detail": detail,
            "citations": [item for item in citations if isinstance(item, str)] if isinstance(citations, list) else [],
            "category": category if isinstance(category, str) and len(category) <= 64 else None}


def plain_cell(value):
    line = " ".join(str(value).split())
    return re.sub(r"([\\`*_\[\]|!~])", r"\\\1", escape(line, quote=False))
