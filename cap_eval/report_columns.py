"""Resolve visible metric columns for planning and reporting."""

from .storage import EvalError

FIXED_OVERVIEW_COLUMNS = (
    "任务", "轮次", "候选", "结果", "交付耗时(s)", "验收耗时(s)", "输入 token", "输出 token",
    "缓存命中率", "折算金额",
)
RESERVED_OVERVIEW_COLUMNS = {*FIXED_OVERVIEW_COLUMNS, "验证打回", "失败原因", "自定义指标"}


def task_columns(layout):
    specs = layout.get("metric_display", {})
    claimed = set()
    for column in layout.get("report_columns", []):
        keys = column["pair"] if "pair" in column else [column["metric"]]
        claimed.update(keys)
        style = {"format": column["format"]} if "format" in column else {}
        yield column["label"], [(key, {**specs.get(key, {}), **style}) for key in keys]
    for key in layout.get("metric_order", layout.get("metrics", {})):
        if key not in claimed:
            spec = specs.get(key, {})
            yield (spec.get("label") or "").strip() or key, [(key, spec)]


def overview_columns(layouts):
    by_task, columns = {}, {}
    for task_id, layout in layouts.items():
        current = {}
        for label, parts in task_columns(layout):
            label = " ".join(label.split())
            if label in RESERVED_OVERVIEW_COLUMNS:
                raise EvalError(f"Task {task_id}: duplicate report column {label!r} conflicts with a built-in header")
            if label in current:
                raise EvalError(f"Task {task_id}: duplicate report column {label!r}")
            identity = tuple((key, spec.get("format", "g"), spec.get("unit", "")) for key, spec in parts)
            if label in columns and columns[label][1] != identity:
                previous_task, _ = columns[label]
                raise EvalError(f"Tasks {previous_task} and {task_id}: duplicate report column {label!r} "
                                "has different metric keys, formats or units")
            columns.setdefault(label, (task_id, identity))
            current[label] = parts
        by_task[task_id] = current
    return list(columns), by_task, len(columns) > 5
