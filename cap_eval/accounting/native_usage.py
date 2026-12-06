"""Read usage from a trial-scoped native CLI log or API/SDK export."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from .relay_protocols import AnthropicUsage
from ..storage import EvalError
from .usage import (
    anthropic_sample, cache_ttl, count, decimal_amount, mapping, observation, openai_sample,
    reported_amount, route_observation, usage_result, validate_observation, write_count,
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
    truncated = False
    try:
        parsed = json.loads(text, parse_constant=reject_constant)
    except RecursionError:
        parsed = None
        truncated = True
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        return [parsed], False
    if isinstance(parsed, list):
        events = objects(parsed)
        return events, len(events) != len(parsed)
    events = []
    for line in text.split("\n"):
        line = line.strip()
        if line.startswith("data:"):
            line = line[5:].lstrip()
        if not line.startswith("{"):
            continue
        try:
            events.append(json.loads(line, parse_constant=reject_constant))
        except (ValueError, RecursionError):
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


def camel_sample(model: str, usage: dict, *, cache_read: str, cache_write: str, settings=None, **meta) -> dict:
    return observation(
        model, input_value=usage.get("inputTokens"), output=usage.get("outputTokens"),
        cache_read=usage.get(cache_read), cache_write=write_count(model, usage.get(cache_write), settings),
        reasoning=usage.get("reasoningTokens"), inclusive=False, raw_usage=usage, **meta,
    )


def last_usage(events: list[dict], kind: str) -> dict:
    return next((event for event in reversed(events) if event.get("type") == kind), {})


def measured_rows(items, sample, *, complete):
    rows = []
    for item in items:
        try:
            row = sample(item)
            validate_observation(row)
        except (EvalError, KeyError, OverflowError, TypeError, ValueError):
            complete = False
        else:
            rows.append(row)
    return Measurement(rows, complete)


def codex_sample(model: str, usage: dict, settings: dict, **metadata) -> dict:
    return observation(
        model, input_value=usage.get("input_tokens"), output=usage.get("output_tokens"),
        # Codex includes cache reads and writes in its input total. Older logs omit counters.
        cache_read=usage.get("cached_input_tokens"),
        cache_write=write_count(model, usage.get("cache_write_input_tokens"), settings),
        reasoning=usage.get("reasoning_output_tokens"), inclusive=True, raw_usage=usage, **metadata,
    )


def rollout_instant(stamp: str | None) -> datetime | None:
    if stamp is None:
        return None
    try:
        instant = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return instant if instant.tzinfo is not None else None


def codex_rollout(events: list[dict], settings: dict) -> Measurement:
    rows = {}
    model = model_id(None, settings)
    tier = None
    complete, missing_ids = False, False
    meta = next((event for event in events if event.get("type") == "session_meta"), {})
    provenance = mapping(meta.get("payload"))
    spawned = mapping(mapping(provenance.get("source")).get("subagent")).get("thread_spawn")
    forked = bool(provenance.get("forked_from_id") or spawned)
    fork_timestamp = rollout_instant(timestamp(meta)) if forked else None
    if forked and fork_timestamp is None:
        raise EvalError("A copied Codex rollout needs a valid session timestamp with a timezone to exclude inherited requests")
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
        if forked:
            instant = rollout_instant(stamp)
            if instant is None:
                missing_ids = True  # Cannot assign this request to the parent or child session.
                continue
            if instant < fork_timestamp:
                continue
        if not isinstance(identifier, str) or not identifier:
            missing_ids = True
            continue
        complete = False
        try:
            row = codex_sample(
                model_id(payload.get("model"), {"model": model}), usage, settings, scope="request",
                request_id=identifier, timestamp=stamp, service_tier=payload.get("service_tier") or tier,
            )
            validate_observation(row)
        except (EvalError, TypeError, ValueError, OverflowError):
            missing_ids = True
        else:
            rows[identifier] = row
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
    row = codex_sample(model_id(result.get("model"), settings), usage, settings, scope="session", **event_metadata(result))
    return Measurement([row], result is terminal[-1] and sum(e["type"] == "turn.completed" for e in terminal) == 1)


def codex_session_usage(stdout: Path, codex_home: Path, settings: dict, *, partial=False) -> dict | None:
    """Read measured requests before the isolated Codex home is removed."""
    events, truncated = read_events(stdout)
    thread_id = last_usage(events, "thread.started").get("thread_id")
    if (truncated and not partial) or not isinstance(thread_id, str):
        return None
    try:
        if str(UUID(thread_id)) != thread_id:
            return None
    except ValueError:
        return None
    session = codex(events, {"model": "unknown-model"})
    if not partial and (not session.complete or len(session.observations) != 1):
        return None
    sessions = codex_home / "sessions"
    paths = list(sessions.glob(f"*/*/*/rollout-*-{thread_id}.jsonl"))
    if len(paths) != 1 or not paths[0].resolve().is_relative_to(codex_home.resolve()):
        return None
    rollout, truncated = read_events(paths[0])
    metadata = mapping(last_usage(rollout, "session_meta").get("payload"))
    if (truncated and not partial) or (metadata.get("id") or metadata.get("session_id")) != thread_id:
        return None
    provider = metadata.get("model_provider")
    if "provider" not in settings and isinstance(provider, str) and provider.strip():
        settings = {**settings, "provider": provider}
    # Only attribute requests whose usage events name the model. A turn's requested
    # configuration cannot establish which model actually answered every request.
    requests = [mapping(event.get("payload")) for event in rollout if event.get("type") == "token_usage_record"]
    if not requests or any(model_id(req.get("model"), {"model": ""}) in ("", "auto", "unknown-model") for req in requests):
        return None
    if partial:
        if any(event.get("thread_id") != thread_id for event in events if event.get("type") == "thread.started"):
            return None
        # Reject conflicting copies of a request, including runs without a terminal total.
        seen = {}
        for request in requests:
            identifier = request.get("response_id")
            if not isinstance(identifier, str) or not identifier:
                continue
            receipt = (request.get("model"), request.get("usage"))
            if identifier in seen and seen[identifier] != receipt:
                return None
            seen[identifier] = receipt
    measurement = codex_rollout(rollout, {**settings, "model": "unknown-model"})
    counters = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_write_input_tokens", "reasoning_tokens")
    if not measurement.observations or (not partial and not measurement.complete):
        return None
    if session.complete and len(session.observations) == 1:
        for key in counters:
            total = session.observations[0].get(key)
            values = [sample.get(key) for sample in measurement.observations]
            if total is not None and (None in values or sum(values) != total):
                return None
    observations = [route_observation(
        {key: value for key, value in sample.items() if key != "raw_usage"} | {"model_source": "codex_session"}, settings,
    ) for sample in measurement.observations]
    return {**usage_result("codex_rollouts", observations, complete=not partial),
            "session_id": thread_id, "provenance": "native_cli"}


def model_usage(result: dict, settings: dict) -> list[dict]:
    return [
        camel_sample(
            model_id(model, settings), counts, cache_read="cacheReadInputTokens",
            cache_write="cacheCreationInputTokens", settings=settings, scope="session",
        )
        for model, counts in mapping(result.get("modelUsage") or result.get("model_usage")).items()
        if isinstance(counts, dict)
    ]


def claude(events: list[dict], settings: dict) -> Measurement:
    results = [event for event in events if event.get("type") == "result"]
    result = results[-1] if results else {}
    amounts = reported_amount(result.get("total_cost_usd"), "client_estimate", "USD", "claude-code")
    rows = model_usage(result, settings)
    terminal = result.get("subtype") in ("success", "error_max_budget_usd", "error_max_turns")
    if rows:
        return Measurement(rows, terminal and len(results) == 1, amounts)
    if terminal and (usage := mapping(result.get("usage"))):
        return Measurement(
            [anthropic_sample(model_id(result.get("model"), settings), usage, settings=settings, scope="session")],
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
            model_id(message.get("model"), settings), usage, settings=settings, output_known=False, scope="request",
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


def openai_api(events: list[dict], settings: dict) -> Measurement:
    payloads, all_responses = api_payloads(events)
    complete = all_responses and all("status" not in payload or payload["status"] == "completed" for payload in payloads)

    def sample(payload):
        return openai_sample(model_id(payload.get("model"), settings), payload["usage"], settings=settings,
                             headers=mapping(payload.get("headers")), **event_metadata(payload))
    return measured_rows(payloads, sample, complete=complete)


def anthropic_api(events: list[dict], settings: dict) -> Measurement:
    if any(event.get("type") == "message_start" for event in events):
        messages: list[tuple[AnthropicUsage, dict]] = []
        for event in events:
            if event.get("type") == "message_start":
                messages.append((AnthropicUsage(), event_metadata(event)))
            if messages:
                messages[-1][0].take_event(event)
        def sample(item):
            message, meta = item
            return anthropic_sample(
                model_id(message.model, settings), message.raw_usage, settings=settings, scope="request",
                output_known=message.final_output, **{**meta, "request_id": message.message_id},
            )
        return measured_rows(messages, sample, complete=all(message.complete for message, _ in messages))
    payloads, all_responses = api_payloads(events)
    def sample(payload):
        return anthropic_sample(model_id(payload.get("model"), settings), payload["usage"], settings=settings,
                                scope="request", **event_metadata(payload))
    complete = all_responses and all(payload.get("stop_reason") is not None for payload in payloads)
    return measured_rows(payloads, sample, complete=complete)


def grok(events: list[dict], settings: dict) -> Measurement:
    result = next((event for event in reversed(events) if event.get("type") in {"end", "result"}), events[-1] if events else {})
    rows = model_usage(result, settings)
    if not rows and (usage := mapping(result.get("usage"))):
        rows = [anthropic_sample(model_id(result.get("model"), settings), usage, settings=settings, scope="session")]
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
        # Preserve whether a name came from the response or only from the requested configuration.
        measurement = READERS[format_name](events, {**settings, "model": "unknown-model"})
    except (KeyError, OverflowError, TypeError, ValueError) as exc:
        raise EvalError(f"Invalid {format_name} usage fields in {path.name}") from exc
    # The process may stop after emitting usage. A session summary and its request events never get added together.
    observations = []
    for sample in measurement.observations:
        if sample["model"] == "unknown-model":
            requested = settings.get("model")
            sample = {**sample, "model": requested or "unknown-model", "model_source": "request" if requested else "unreported"}
        observations.append(route_observation(sample, settings))
    return usage_result(
        format_name, observations, complete=measurement.complete and not partial and not truncated,
        amounts=measurement.amounts, reason="The native source did not establish complete usage coverage",
    )
