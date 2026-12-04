"""Validate and freeze task metric declarations and display columns."""

import re

from ..storage import EvalError

KEY = re.compile(r"[A-Za-z0-9_.-]{1,64}")
FORMAT = re.compile(r"g|\.[0-8][fg%]")


def text(value, name, limit):
    if not isinstance(value, str) or len(value) > limit or any(ord(char) < 32 for char in value):
        raise EvalError(f"{name} must be single-line text of at most {limit} characters")
    return value


def check_format(settings, name):
    if "format" in settings and (
        not isinstance(settings["format"], str) or not FORMAT.fullmatch(settings["format"])
    ):
        raise EvalError(f"{name}.format must be g or a precision from 0 to 8 with f, g or %")


def task_metric_config(task, layers):
    definitions, locations, sources, columns = {}, {}, {}, []
    tool_names = {tool["id"] for tool in task.get("reviewer", {}).get("tools", [])}
    for location, layer in layers:
        raw = layer.get("metrics", {})
        if not isinstance(raw, dict):
            raise EvalError(f"{location}.metrics must be a mapping")
        for key, value in raw.items():
            where = f"{location}.metrics.{key}"
            if not isinstance(key, str) or not KEY.fullmatch(key):
                raise EvalError(f"{where}: invalid metric name")
            if key in locations:
                raise EvalError(f"Task {task['id']}: duplicate metric {key!r} at {locations[key]} and {where}")
            locations[key] = where
            spec = {"direction": value} if isinstance(value, str) else value
            if not isinstance(spec, dict) or spec.keys() - {"direction", "label", "format", "unit", "source"}:
                raise EvalError(f"{where} must be higher, lower or a metric declaration")
            if "direction" in spec and spec["direction"] not in ("higher", "lower"):
                raise EvalError(f"{where}.direction must be higher or lower")
            text(spec.get("label", key), f"{where}.label", 100)
            text(spec.get("unit", ""), f"{where}.unit", 24)
            check_format(spec, where)
            if "source" in spec:
                source = spec["source"]
                if (not isinstance(source, dict) or set(source) != {"tool", "metric"}
                        or not isinstance(source["tool"], str) or source["tool"] not in tool_names
                        or not isinstance(source["metric"], str) or not KEY.fullmatch(source["metric"])):
                    raise EvalError(f"{where}.source must bind a configured Reviewer tool and a metric key")
                sources[key] = source
            definitions[key] = spec

        declared = layer.get("report_columns", [])
        if not isinstance(declared, list):
            raise EvalError(f"{location}.report_columns must be a list")
        columns.extend((location, column) for column in declared)

    valid_columns = []
    labels = set()
    for location, column in columns:
        where = f"{location}.report_columns"
        if (not isinstance(column, dict) or column.keys() - {"label", "metric", "pair", "format"}
                or ("metric" in column) == ("pair" in column)):
            raise EvalError(f"{where} needs a label and exactly one of metric or pair")
        label = text(column.get("label"), f"{where}.label", 100)
        if not label.strip() or label in labels:
            raise EvalError(f"Task {task['id']}: empty or duplicate report column label {label!r}")
        labels.add(label)
        keys = column.get("pair") if "pair" in column else [column["metric"]]
        if (not isinstance(keys, list) or len(keys) != (2 if "pair" in column else 1)
                or any(not isinstance(key, str) or key not in definitions for key in keys)):
            raise EvalError(f"Task {task['id']}: {where} column {label!r} references an undeclared metric. "
                            "For a task-only column, declare it in that task's configuration.")
        check_format(column, where)
        valid_columns.append(column)

    scored = {key: spec["direction"] for key, spec in definitions.items() if "direction" in spec}
    if scored or any("metrics" in layer for _, layer in layers):
        task["metrics"] = scored
    if sources:
        task["metric_sources"] = sources
    if valid_columns or any(isinstance(value, dict) for _, layer in layers for value in layer.get("metrics", {}).values()):
        task["metric_display"] = {
            key: {field: spec[field] for field in ("label", "format", "unit") if field in spec}
            for key, spec in definitions.items()
        }
        task["metric_order"] = list(definitions)
    if valid_columns:
        task["report_columns"] = valid_columns


def report_agent_profile(value):
    if not isinstance(value, dict) or value.keys() - {"agent", "image", "model", "host", "timeout"}:
        raise EvalError("report_agent must specify agent, image, model and optional host or timeout")
    agent, image, model = value.get("agent", "codex"), value.get("image"), value.get("model")
    timeout = value.get("timeout", 180)
    if agent not in ("codex", "claude-code"):
        raise EvalError("report_agent.agent must be codex or claude-code")
    if not isinstance(image, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise EvalError("report_agent.image must be an immutable Docker sha256 image ID")
    if not isinstance(model, str) or not re.fullmatch(r"[\w./:+-]{1,160}", model):
        raise EvalError("report_agent.model must be a model ID or auto")
    if type(timeout) is not int or not 1 <= timeout <= 600:
        raise EvalError("report_agent.timeout must be from 1 to 600 seconds")
    profile = {"agent": agent, "image": image, "model": model, "timeout": timeout}
    if "host" in value:
        from ..sandbox.remote_docker import parse_remote_host
        parse_remote_host(value["host"], user_config=True)
        profile["host"] = value["host"]
    return profile
