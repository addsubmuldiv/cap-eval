"""Read usage from a trial-scoped native CLI log or API/SDK export."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .metering import AnthropicUsage
from .storage import EvalError
from .usage import (
    anthropic_sample, cache_ttl, count, decimal_amount, mapping, observation,
    reported_amount, route_observation, usage_result,
)


@dataclass
class Measurement:
    observations: list[dict] = field(default_factory=list)
    complete: bool = False
    amounts: list[dict] = field(default_factory=list)


def objects(value) -> list[dict]:
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def reject_constant(value: str):
    raise ValueError(f"Invalid JSON number: {value}")


def read_events(path: Path) -> tuple[list[dict], bool]:
    content = path.read_bytes()
    encoding = "utf-16" if content.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    text = content.decode(encoding, errors="replace")
    try:
        parsed = json.loads(text, parse_constant=reject_constant)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        return [parsed], False
    if isinstance(parsed, list):
        events = objects(parsed)
        return events, len(events) != len(parsed)
    events, truncated = [], False
    for line in text.split("\n"):
        line = line.strip()
        if line.startswith("data:"):
            line = line[5:].lstrip()
        if not line.startswith("{"):
            continue
        try:
            events.append(json.loads(line, parse_constant=reject_constant))
        except ValueError:
            truncated = True
    return events, truncated


def model_id(value, settings: dict) -> str:
    if isinstance(value, dict):
        value = value.get("id") or value.get("modelID") or value.get("model_id") or value.get("model")
    return value if isinstance(value, str) and value.strip() else settings.get("model", "unknown-model")


def timestamp(event: dict) -> str | None:
    value = event.get("timestamp") or event.get("created") or event.get("created_at")
    if isinstance(value, str):
        return value
    if type(value) is int and 0 < value < 253402300799000:
        seconds = value / 1000 if value >= 10**12 else value
        if seconds < 253402300799:
            return datetime.fromtimestamp(seconds, timezone.utc).isoformat()
    return None


def event_metadata(event: dict) -> dict:
    return {
        "timestamp": timestamp(event),
        "request_id": event.get("id") or event.get("request_id"),
        "service_tier": event.get("service_tier"),
    }


def camel_sample(model: str, usage: dict, *, cache_read: str, cache_write: str, **meta) -> dict:
    return observation(
        model, input_value=usage.get("inputTokens"), output=usage.get("outputTokens"),
        cache_read=usage.get(cache_read), cache_write=usage.get(cache_write),
        reasoning=usage.get("reasoningTokens"), inclusive=False, raw_usage=usage, **meta,
    )


def last_usage(events: list[dict], kind: str) -> dict:
    return next((event for event in reversed(events) if event.get("type") == kind), {})


def codex_sample(model: str, usage: dict, **metadata) -> dict:
    return observation(
        model, input_value=usage.get("input_tokens"), output=usage.get("output_tokens"),
        cache_read=usage.get("cached_input_tokens", 0), cache_write=usage.get("cache_write_input_tokens", 0),
        reasoning=usage.get("reasoning_output_tokens"), inclusive=True, raw_usage=usage, **metadata,
    )


def codex_rollout(events: list[dict], settings: dict) -> Measurement:
    rows = {}
    model = model_id(None, settings)
    tier = None
    complete, missing_ids = False, False
    meta = next((event for event in events if event.get("type") == "session_meta"), {})
    provenance = mapping(meta.get("payload"))
    spawned = mapping(mapping(provenance.get("source")).get("subagent")).get("thread_spawn")
    forked = bool(provenance.get("forked_from_id") or spawned)
    fork_timestamp = timestamp(meta)
    if forked and fork_timestamp is None:
        raise EvalError("A copied Codex rollout needs a session timestamp to exclude inherited requests")
    for event in events:
        kind, payload = event.get("type"), mapping(event.get("payload"))
        if kind == "turn_context":
            model = model_id(payload.get("model"), settings)
        if kind == "event_msg":
            if payload.get("type") == "thread_settings_applied":
                tier = mapping(payload.get("thread_settings")).get("service_tier")
            if payload.get("type") in ("task_started", "turn_started", "turn_aborted", "task_aborted"):
                complete = False
            if payload.get("type") in ("task_complete", "turn_complete"):
                complete = True
        if kind != "token_usage_record" or not (usage := mapping(payload.get("usage"))):
            continue
        stamp, identifier = timestamp(event), payload.get("response_id")
        if forked and (stamp is None or stamp < fork_timestamp):
            continue
        if not isinstance(identifier, str) or not identifier:
            missing_ids = True
            continue
        complete = False
        rows[identifier] = codex_sample(
            model_id(payload.get("model"), {"model": model}), usage, scope="request",
            request_id=identifier, timestamp=stamp, service_tier=payload.get("service_tier") or tier,
        )
    return Measurement(list(rows.values()), complete and not missing_ids)


def codex(events: list[dict], settings: dict) -> Measurement:
    if any(event.get("type") == "token_usage_record" for event in events):
        return codex_rollout(events, settings)
    terminal = [event for event in events if event.get("type") in ("turn.completed", "turn.failed", "turn.started")]
    result = next((event for event in reversed(terminal)
                   if event["type"] == "turn.completed" and mapping(event.get("usage"))), None)
    if result is None:
        return Measurement()
    usage = result["usage"]
    row = codex_sample(model_id(result.get("model"), settings), usage, scope="session", **event_metadata(result))
    return Measurement([row], result is terminal[-1])


def model_usage(result: dict, settings: dict) -> list[dict]:
    return [
        camel_sample(
            model_id(model, settings), counts, cache_read="cacheReadInputTokens",
            cache_write="cacheCreationInputTokens", scope="session",
        )
        for model, counts in mapping(result.get("modelUsage") or result.get("model_usage")).items()
        if isinstance(counts, dict)
    ]


def claude(events: list[dict], settings: dict) -> Measurement:
    result = last_usage(events, "result")
    amounts = reported_amount(result.get("total_cost_usd"), "client_estimate", "USD", "claude-code")
    rows = model_usage(result, settings)
    terminal = result.get("subtype") in ("success", "error_max_budget_usd", "error_max_turns")
    if rows:
        return Measurement(rows, terminal, amounts)
    if terminal and (usage := mapping(result.get("usage"))):
        return Measurement(
            [anthropic_sample(model_id(result.get("model"), settings), usage, scope="session")],
            False, amounts,
        )
    # The JSONL assistant entry can repeat per content block and has stream-start output counts.
    messages = {}
    for event in events:
        if not (event.get("type") == "assistant" and (message := mapping(event.get("message")))):
            continue
        identifier, usage = message.get("id"), mapping(message.get("usage"))
        if not isinstance(identifier, str) or not identifier or not usage:
            continue
        key = (event.get("requestId") or event.get("request_id"), identifier)
        messages[key] = anthropic_sample(
            model_id(message.get("model"), settings), usage, output_known=False, scope="request",
            **{**event_metadata(event), "request_id": key[0] or identifier},
        )
    return Measurement(list(messages.values()), False, amounts if terminal else [])


def api_payloads(events: list[dict]) -> tuple[list[dict], bool]:
    measured, seen = {}, set()
    for index, event in enumerate(events):
        payload = event
        if response := mapping(event.get("response")):
            context = {key: event[key] for key in ("headers", "timestamp") if key in event}
            payload = {**context, **response}
        identifier = payload.get("id")
        key = identifier if isinstance(identifier, str) and identifier else index
        if isinstance(identifier, str) and identifier:
            seen.add(key)
        if mapping(payload.get("usage")):
            measured[key] = payload
    return list(measured.values()), seen <= measured.keys()


def has_no_write_charge(model: str, provider: str | None) -> bool:
    return provider in {"deepseek", "deepseek-usd", "zhipu", "zai"} or (
        provider in {"kimi", "kimi-usd"} and model.startswith(("kimi-k2", "moonshot-v1"))
    )


def openai_sample(payload: dict, settings: dict) -> dict:
    usage = payload["usage"]
    model = model_id(payload.get("model"), settings)
    details = mapping(usage.get("prompt_tokens_details") or usage.get("input_tokens_details"))
    outputs = mapping(usage.get("completion_tokens_details") or usage.get("output_tokens_details"))
    total = count(usage.get("prompt_tokens", usage.get("input_tokens")))
    read = usage.get("prompt_cache_hit_tokens", details.get("cached_tokens"))
    write = details.get("cache_write_tokens")
    split = cache_ttl(mapping(details.get("cache_write_tokens_details")), {
        "30m": "ttl_30m_tokens", "12h": "ttl_12h_tokens",
    })
    headers = {key.lower(): value for key, value in mapping(payload.get("headers")).items()}
    kimi_split = {}
    for ttl in ("5m", "1h"):
        value = str(headers.get(f"msh-usage-cache-write-tokens-{ttl}", ""))
        if value.isascii() and value.isdigit():
            kimi_split[ttl] = int(value)
    if kimi_split:
        split = kimi_split
        if write is None and len(split) == 2:
            write = sum(split.values())
    if write is None and has_no_write_charge(model, settings.get("provider")):
        write = 0
    if (total is not None and count(read) is not None and count(usage.get("prompt_cache_miss_tokens")) is not None
            and total != read + usage["prompt_cache_miss_tokens"]):
        raise EvalError(f"Inconsistent cache hit and miss counts for {model}")
    return observation(
        model, input_value=total, output=usage.get("completion_tokens", usage.get("output_tokens")),
        cache_read=read, cache_write=write, reasoning=outputs.get("reasoning_tokens"),
        inclusive=True, raw_usage=usage, scope="request", cache_write_by_ttl=split,
        **event_metadata(payload),
    )


def openai_api(events: list[dict], settings: dict) -> Measurement:
    payloads, all_responses = api_payloads(events)
    complete = all_responses and all(payload.get("status") not in {"incomplete", "failed", "cancelled"} for payload in payloads)
    return Measurement([openai_sample(payload, settings) for payload in payloads], complete)


def anthropic_api(events: list[dict], settings: dict) -> Measurement:
    if any(event.get("type") == "message_start" for event in events):
        messages: list[tuple[AnthropicUsage, dict]] = []
        for event in events:
            if event.get("type") == "message_start":
                messages.append((AnthropicUsage(), event_metadata(event)))
            if messages:
                messages[-1][0].take_event(event)
        rows = [
            anthropic_sample(
                model_id(message.model, settings), message.raw_usage, scope="request",
                output_known=message.final_output, **{**meta, "request_id": message.message_id},
            )
            for message, meta in messages
        ]
        return Measurement(rows, all(message.complete for message, _ in messages))
    payloads, all_responses = api_payloads(events)
    return Measurement([
        anthropic_sample(model_id(payload.get("model"), settings), payload["usage"],
                         scope="request", **event_metadata(payload))
        for payload in payloads
    ], all_responses and all(payload.get("stop_reason") is not None for payload in payloads))


def grok(events: list[dict], settings: dict) -> Measurement:
    result = next((event for event in reversed(events) if event.get("type") in {"end", "result"}), events[-1] if events else {})
    rows = model_usage(result, settings)
    if not rows and (usage := mapping(result.get("usage"))):
        rows = [anthropic_sample(model_id(result.get("model"), settings), usage, scope="session")]
    amount = result.get("total_cost_usd_ticks")
    amounts = (
        reported_amount(amount, "provider_reported", "USD", "grok-build", divisor=10**10)
        if amount is not None else
        reported_amount(result.get("total_cost_usd"), "provider_reported", "USD", "grok-build")
    )
    # Headless results do not cover side-model calls such as compaction.
    return Measurement(rows, False, [] if result.get("cost_is_partial") else amounts)


def cursor(events: list[dict], settings: dict) -> Measurement:
    result = events[-1] if events else {}
    usage = mapping(result.get("usage"))
    if not usage:
        return Measurement()
    rows = [camel_sample(
        model_id(result.get("model"), settings), usage, cache_read="cacheReadTokens",
        cache_write="cacheWriteTokens", scope="session",
    )]
    amounts = reported_amount(mapping(result.get("cost")).get("chargedCents"), "billed", "USD",
                              "cursor-sdk", divisor=100)
    return Measurement(rows, result.get("status", "finished") == "finished", amounts)


def copilot(events: list[dict], settings: dict) -> Measurement:
    rows = []
    for event in events:
        if event.get("type") != "assistant.usage" or not (usage := mapping(event.get("data"))):
            continue
        rows.append(observation(
            model_id(usage.get("model"), settings),
            input_value=usage.get("inputTokens"), output=usage.get("outputTokens"),
            cache_read=usage.get("cacheReadTokens"), cache_write=usage.get("cacheWriteTokens"),
            reasoning=usage.get("reasoningTokens"), raw_usage=usage, scope="request",
            request_id=usage.get("apiCallId") or event.get("id"), timestamp=timestamp(event),
            inclusive=True,
        ))
    totals = next((event for event in reversed(events) if "totalNanoAiu" in event), {})
    amounts = reported_amount(totals.get("totalNanoAiu"), "credits", "nano_aiu", "copilot-sdk")
    return Measurement(rows, any(event.get("type") == "session.idle" for event in events), amounts)


def opencode_records(events: list[dict]) -> list[dict]:
    steps = [mapping(event.get("part")) for event in events if event.get("type") == "step_finish"]
    if steps:
        return steps
    for event in events:
        if isinstance(event.get("messages"), list):
            return [mapping(message.get("info")) or message for message in objects(event["messages"])]
    return events


def opencode(events: list[dict], settings: dict) -> Measurement:
    rows, amounts = [], []
    for record in opencode_records(events):
        if record.get("role") not in {None, "assistant"} or not (tokens := mapping(record.get("tokens"))):
            continue
        cache, output, thinking = mapping(tokens.get("cache")), count(tokens.get("output")), count(tokens.get("reasoning"))
        # V1 assistant / step records keep the reasoning count outside output.
        output = output + (thinking or 0) if output is not None else None
        rows.append(observation(
            model_id(record.get("modelID") or record.get("model"), settings), input_value=tokens.get("input"),
            output=output, reasoning=thinking, cache_read=cache.get("read"), cache_write=cache.get("write"),
            inclusive=False, raw_usage=tokens, scope="turn", **event_metadata(record),
        ))
        cost = record.get("cost")
        if cost is not None and decimal_amount(cost) > 0:
            amounts.extend(reported_amount(cost, "client_estimate", "USD", "opencode"))
    # A step_finish event ends a model step, while message export covers the saved session.
    complete = any(isinstance(event.get("messages"), list) for event in events)
    return Measurement(rows, complete, amounts)


def gemini(events: list[dict], settings: dict) -> Measurement:
    result = next((event for event in reversed(events) if mapping(event.get("stats"))), {})
    stats = mapping(result.get("stats"))
    models = mapping(stats.get("models"))
    rows = []
    complete = not result.get("error") and result.get("status") != "error"
    for model, summary in models.items():
        if not isinstance(summary, dict):
            continue
        raw = mapping(summary.get("tokens")) or summary
        thinking = count(raw.get("thoughts"))
        output = count(raw.get("candidates", raw.get("output_tokens")))
        prompt = count(raw.get("prompt", raw.get("input_tokens")))
        total = count(raw.get("total", raw.get("total_tokens")))
        output = output + (thinking or 0) if output is not None else None
        tool = count(raw.get("tool")) or 0
        if None not in (prompt, output) and total == prompt + output + tool:
            prompt += tool
        if total != (prompt or 0) + (output or 0):
            complete = False
        rows.append(observation(
            model_id(model, settings), input_value=prompt, output=output,
            cache_read=raw.get("cached"), cache_write=0, reasoning=thinking,
            inclusive=True, raw_usage=raw, scope="session",
        ))
    if not rows and stats:
        rows.append(observation(
            model_id(result.get("model"), settings), input_value=stats.get("input_tokens"),
            output=stats.get("output_tokens"), cache_read=stats.get("cached"), cache_write=0,
            inclusive=True, raw_usage=stats, scope="session",
        ))
        complete &= count(stats.get("total_tokens")) == (rows[0]["input_tokens"] or 0) + (rows[0]["output_tokens"] or 0)
    return Measurement(rows, complete)


def antigravity(events: list[dict], settings: dict) -> Measurement:
    result = next((mapping(event.get("result")) or event for event in reversed(events)
                   if event.get("event") == "result" or mapping(event.get("usage"))), {})
    usage = mapping(result.get("usage"))
    if not usage:
        return Measurement()
    row = observation(
        model_id(result.get("model"), settings), input_value=usage.get("input_tokens"),
        output=usage.get("output_tokens"), reasoning=usage.get("thinking_tokens"),
        cache_read=usage.get("cache_read_tokens"), cache_write=usage.get("cache_creation_input_tokens"),
        inclusive=True, raw_usage=usage, scope="session",
    )
    costs = reported_amount(mapping(result.get("cost")).get("total_usd"), "client_estimate", "USD", "antigravity-cli")
    return Measurement([row], result.get("status") == "SUCCESS", costs)


def pi(events: list[dict], settings: dict) -> Measurement:
    messages = [mapping(event.get("message")) for event in events if event.get("type") == "message_end"]
    if not messages:
        messages = objects(last_usage(events, "agent_end").get("messages"))
    rows, amounts = [], []
    for message in messages:
        if not (usage := mapping(message.get("usage"))):
            continue
        rows.append(observation(
            model_id(message.get("responseModel") or message.get("model"), settings),
            input_value=usage.get("input"), output=usage.get("output"),
            cache_read=usage.get("cacheRead"), cache_write=usage.get("cacheWrite"), reasoning=usage.get("reasoning"),
            cache_write_by_ttl=cache_ttl(usage, {"1h": "cacheWrite1h"}),
            inclusive=False, raw_usage=usage, scope="request", request_id=message.get("responseId"),
            timestamp=timestamp(message),
        ))
        amounts.extend(reported_amount(mapping(usage.get("cost")).get("total"), "client_estimate", "USD", "pi"))
    return Measurement(rows, bool(last_usage(events, "agent_end")), amounts)


READERS = {
    "codex": codex, "claude-code": claude, "openai-api": openai_api, "anthropic-api": anthropic_api,
    "grok-build": grok, "cursor-sdk": cursor, "copilot-sdk": copilot, "opencode": opencode,
    "gemini-cli": gemini, "antigravity-cli": antigravity, "pi": pi,
}


def read_native_usage(path: Path, settings: dict, *, partial: bool = False) -> dict:
    format_name = settings["format"]
    events, truncated = read_events(path)
    try:
        measurement = READERS[format_name](events, settings)
    except (KeyError, OverflowError, TypeError, ValueError) as exc:
        raise EvalError(f"Invalid {format_name} usage fields in {path.name}") from exc
    # The process may stop after emitting usage. A session summary and its request events never get added together.
    observations = [route_observation(sample, settings) for sample in measurement.observations]
    return usage_result(
        format_name, observations, complete=measurement.complete and not partial and not truncated,
        amounts=measurement.amounts, reason="The native source did not establish complete usage coverage",
    )
