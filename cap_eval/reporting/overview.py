"""Size and format configured metric columns for a whole run."""

from html import unescape
import re

from ..metrics import valid_metric
from ..storage import EvalError


def markdown_text(value):
    value = value.strip()
    for marker in ("**", "__", "\x60"):
        if value.startswith(marker) and value.endswith(marker) and len(value) > len(marker) * 2:
            value = value[len(marker):-len(marker)]
    return unescape(re.sub(r"\\([\\`*_\[\]|!~])", r"\1", value))


def measured_cell(value, suffix="", *, precision=None):
    if value is None:
        return "—"
    return (str(value) if precision is None else f"{value:.{precision}f}") + suffix


def cost_cell(usage):
    total = usage.get("estimated_total")
    if total == 0:
        return "0"
    amounts = total or usage.get("estimated_observed")
    if not amounts:
        return "—"
    suffix = "（部分）" if usage.get("pricing_coverage") == "partial" else ""
    return " / ".join(f"{currency} {amount}" for currency, amount in sorted(amounts.items())) + suffix


def custom_cells(row, facts):
    values = row.get("metrics", {})
    rendered = {}
    for column in facts["metric_layout"].get(row["task"], []):
        parts = []
        for key, style in column["parts"]:
            value = values.get(key)
            parts.append((format(value, style.get("format", "g")) + style.get("unit", ""))
                         if valid_metric(value) else "—")
        rendered[column["label"]] = " → ".join(parts) if any(part != "—" for part in parts) else "—"
    if facts["fold_metric_columns"]:
        return {"自定义指标": "; ".join(f"{markdown_text(label)}={value}" for label, value in rendered.items()
                                       if value != "—") or "—"}
    return rendered


def check_cells(cells, headers, row, facts, location):
    usage = row.get("usage", {})
    partial = "（部分）" if usage.get("coverage") == "partial" else ""
    cache_partial = (
        "（部分）" if usage.get("cache_measured_inputs") != usage.get("input_tokens") or partial else ""
    )
    expected = {
        "交付耗时(s)": measured_cell(row.get("candidate_seconds"), precision=3),
        "验收耗时(s)": measured_cell(row.get("verifier_seconds"), precision=3),
        "输入 token": measured_cell(usage.get("input_tokens"), partial),
        "输出 token": measured_cell(usage.get("output_tokens"), partial),
        "缓存命中率": measured_cell(usage.get("cache_hit_percent"), "%" + cache_partial, precision=2),
        "折算金额": cost_cell(usage),
        "验证打回": measured_cell(row.get("diagnostics", {}).get("review_rejections")),
    }
    expected.update(custom_cells(row, facts))
    for header, cell in zip(headers[4:], cells[4:]):
        if header == "失败原因":
            continue
        found = markdown_text(cell)
        if header in ("输入 token", "输出 token", "折算金额", "验证打回"):
            found = found.replace(",", "")
        if found != expected.get(header, "—"):
            # The repair prompt contains the column and rule, never the real report value.
            raise EvalError(f"{location} 的「{markdown_text(header)}」与运行数据不符，请按该列的取数和显示规则修正")
