"""Shared handling of metrics received from independent verifiers."""

from math import isfinite


def valid_metric(value):
    return (
        (type(value) is int and -10**300 <= value <= 10**300)
        or (type(value) is float and isfinite(value) and abs(value) <= 1e300)
    )


def checked_verdict_metrics(receipt):
    if not isinstance(receipt, dict) or "metrics" not in receipt:
        return receipt
    raw = receipt["metrics"]
    if not isinstance(raw, dict):
        return {**receipt, "metrics": {}, "metric_warnings": ["Expected a metrics object"]}
    valid = {key: value for key, value in raw.items() if valid_metric(value)}
    if len(valid) == len(raw):
        return receipt
    return {
        **receipt, "metrics": valid,
        "metric_warnings": [f"Invalid metric: {key}" for key in raw if key not in valid],
    }


def verifier_metrics(task, verification):
    raw = verification.get("metrics")
    metrics = {key: value for key, value in raw.items() if valid_metric(value)} if isinstance(raw, dict) else {}
    tools = verification.get("tools")
    tools = tools if isinstance(tools, dict) else {}
    for name, source in task.get("metric_sources", {}).items():
        metrics.pop(name, None)
        tool = tools.get(source["tool"], {})
        values = tool.get("metrics") if isinstance(tool, dict) else None
        value = values.get(source["metric"]) if isinstance(values, dict) else None
        if valid_metric(value):
            metrics[name] = value
    return metrics
