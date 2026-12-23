"""Normalized token observations shared by native adapters and the model relay."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from ..storage import EvalError


NATIVE_FORMATS = (
    "codex", "claude-code", "cursor-sdk", "copilot-sdk", "opencode", "gemini-cli",
    "antigravity-cli", "grok-build", "pi", "openai-api", "anthropic-api",
)
TOKEN_FIELDS = ("input_tokens", "output_tokens")
CACHE_FIELDS = ("measured_input_tokens", "read_input_tokens")
INPUT_COMPONENTS = ("uncached_input_tokens", "cache_read_input_tokens", "cache_write_input_tokens")
TOKEN_COMPONENTS = (*INPUT_COMPONENTS, "output_tokens")
AMOUNT_KINDS = ("client_estimate", "provider_reported", "reported_unspecified", "billed", "credits")
HOST_CODEX_SUBSCRIPTION = "codex-host-subscription"
RELAY_MODES = ("anthropic-relay", "openai-relay", "gemini-relay", HOST_CODEX_SUBSCRIPTION)


def count(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def mapping(value) -> dict:
    return value if isinstance(value, dict) else {}


def cache_ttl(usage: dict, fields: dict[str, str]) -> dict | None:
    split = {ttl: usage[name] for ttl, name in fields.items() if count(usage.get(name)) is not None}
    return split or None


def decimal_amount(value) -> Decimal:
    if type(value) not in (int, float, str) and not isinstance(value, Decimal):
        raise EvalError("Expected a nonnegative decimal amount")
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise EvalError("Expected a nonnegative decimal amount") from exc
    if not number.is_finite() or number < 0 or abs(number.adjusted()) > 30:
        raise EvalError("Expected a finite nonnegative decimal amount")
    return number


def decimal_text(value: Decimal) -> str:
    text = format(value, "f")
    return (text.rstrip("0").rstrip(".") if "." in text else text) if value else "0"


def reported_amount(value, kind: str, unit: str, source: str, *, divisor: int = 1) -> list[dict]:
    if value is None:
        return []
    return [{
        "amount": decimal_text(decimal_amount(value) / divisor),
        "kind": kind, "unit": unit, "source": source,
    }]


def observation(
    model: str, *, input_value=None, output=None, cache_read=None, cache_write=None, inclusive: bool,
    reasoning=None, raw_usage=None, **metadata,
) -> dict:
    inputs, output, cache_read, cache_write, reasoning = map(
        count, (input_value, output, cache_read, cache_write, reasoning),
    )
    cached = (cache_read or 0) + (cache_write or 0)
    if inclusive:
        if inputs is not None and cached > inputs:
            raise EvalError(f"Cache token counts exceed total input for {model}")
        uncached = inputs - cached if None not in (inputs, cache_read, cache_write) else None
        total = inputs
    else:
        uncached = inputs
        total = inputs + cached if None not in (inputs, cache_read, cache_write) else None
    if output is not None and reasoning is not None and reasoning > output:
        raise EvalError(f"Reasoning tokens exceed output for {model}")
    item = {
        "model": model, "input_tokens": total, "output_tokens": output,
        "uncached_input_tokens": uncached, "cache_read_input_tokens": cache_read,
        "cache_write_input_tokens": cache_write,
    }
    if reasoning is not None:
        item["reasoning_tokens"] = reasoning
    if raw_usage is not None:
        item["raw_usage"] = raw_usage
    return {**item, **{key: value for key, value in metadata.items() if value is not None}}


def known_no_write_charge(model: str, settings: dict) -> bool:
    """Only infer a missing write counter on a known billing channel and model family."""
    provider = settings.get("provider")
    model = settings.get("model_aliases", {}).get(model, model).lower()
    # These channels report cache hits and ordinary input. DeepSeek also accepts Claude model aliases.
    if provider in ("deepseek", "deepseek-usd", "zhipu", "zai"):
        return True
    if provider in ("kimi", "kimi-usd"):
        return model.startswith(("kimi-k2", "moonshot-v1"))
    # The OpenAI prompt caching guide distinguishes GPT-5.6+ write charges from older models.
    return provider == "openai" and re.fullmatch(
        r"(?:gpt-4(?:o|\.\d+)?|gpt-5(?:\.[0-5])?)(?:-[a-z0-9-]+)?", model,
    ) is not None


def write_count(model: str, value, settings: dict | None, split=None):
    if value is None and split:
        if len(split) == 2:
            return sum(split.values())
        if any(split.values()):
            return None
    if value is None and settings and known_no_write_charge(model, settings):
        return 0
    return value


def anthropic_sample(model: str, usage: dict, *, output_known=True, settings=None, **metadata) -> dict:
    split = cache_ttl(mapping(usage.get("cache_creation")), {
        "5m": "ephemeral_5m_input_tokens", "1h": "ephemeral_1h_input_tokens",
    })
    return observation(
        model, input_value=usage.get("input_tokens"),
        output=usage.get("output_tokens") if output_known else None,
        cache_read=usage.get("cache_read_input_tokens"),
        cache_write=write_count(model, usage.get("cache_creation_input_tokens"), settings, split),
        reasoning=mapping(usage.get("output_tokens_details")).get("thinking_tokens"),
        cache_write_by_ttl=split,
        inclusive=False, raw_usage=usage,
        **{**metadata, "service_tier": usage.get("speed") or usage.get("service_tier") or metadata.get("service_tier")},
    )


def openai_sample(model: str, usage: dict, *, settings: dict, headers=None, **metadata) -> dict:
    details = mapping(usage.get("prompt_tokens_details") or usage.get("input_tokens_details"))
    outputs = mapping(usage.get("completion_tokens_details") or usage.get("output_tokens_details"))
    total = count(usage.get("prompt_tokens", usage.get("input_tokens")))
    read = usage.get("prompt_cache_hit_tokens", details.get("cached_tokens"))
    write = details.get("cache_write_tokens")
    split = cache_ttl(mapping(details.get("cache_write_tokens_details")), {
        "30m": "ttl_30m_tokens", "12h": "ttl_12h_tokens",
    })
    headers = {key.lower(): value for key, value in (headers or {}).items()}
    kimi_split = {}
    for ttl in ("5m", "1h"):
        value = str(headers.get(f"msh-usage-cache-write-tokens-{ttl}", ""))
        if value.isascii() and value.isdigit() and len(value) <= 18:
            kimi_split[ttl] = int(value)
    if kimi_split:
        split = kimi_split
    if (total is not None and count(read) is not None and count(usage.get("prompt_cache_miss_tokens")) is not None
            and total != read + usage["prompt_cache_miss_tokens"]):
        raise EvalError(f"Inconsistent cache hit and miss counts for {model}")
    return observation(
        model, input_value=total, output=usage.get("completion_tokens", usage.get("output_tokens")),
        cache_read=read, cache_write=write_count(model, write, settings, split), reasoning=outputs.get("reasoning_tokens"),
        inclusive=True, raw_usage=usage, scope="request", cache_write_by_ttl=split, **metadata,
    )


def by_model(observations: list[dict]) -> dict:
    result: dict[str, dict] = {}
    for sample in observations:
        total, output = sample["input_tokens"], sample["output_tokens"]
        observed_input = total if total is not None else sum(sample[key] or 0 for key in INPUT_COMPONENTS)
        if total is None and output is None and all(sample[key] is None for key in INPUT_COMPONENTS):
            continue
        row = result.setdefault(sample["model"], {"input_tokens": 0, "output_tokens": 0})
        row["input_tokens"] += observed_input
        row["output_tokens"] += output or 0
        read = sample["cache_read_input_tokens"]
        if total is not None and read is not None:
            cache = row.setdefault("cache", {"measured_input_tokens": 0, "read_input_tokens": 0})
            cache["measured_input_tokens"] += total
            cache["read_input_tokens"] += read
    return result


def usage_result(
    source: str, observations: list[dict], *, complete: bool, amounts: list[dict] | None = None,
    reason: str | None = None,
) -> dict:
    counts = by_model(observations)
    complete = complete and bool(counts) and all(
        sample["input_tokens"] is not None and sample["output_tokens"] is not None for sample in observations
    )
    result = {
        "source": source, "coverage": "complete" if complete else ("partial" if counts else "unknown"),
        "by_model": counts, "observations": observations,
    }
    if amounts:
        result["reported_amounts"] = amounts
    if not complete and reason:
        result["reason"] = reason
    return result


def usage_settings(value, *, input_file: bool = False) -> dict:
    allowed = {"format", "provider", "model", "model_aliases", "price_tier", "cache_write_ttl", "billing"}
    if input_file:
        allowed |= {"file", "partial"}
    else:
        allowed.add("metering")
    if not isinstance(value, dict) or value.keys() - allowed:
        raise EvalError("Invalid usage settings")
    if "format" in value and value["format"] not in NATIVE_FORMATS:
        raise EvalError(f"Unsupported usage format: {value['format']}")
    if "billing" in value and value["billing"] not in ("api", "subscription", "gateway"):
        raise EvalError("usage.billing must be api, subscription, or gateway")
    if "metering" in value and value["metering"] not in RELAY_MODES:
        raise EvalError(f"usage.metering must be one of {', '.join(RELAY_MODES)}")
    for key in allowed - {"format", "model_aliases", "partial"}:
        if key in value and (not isinstance(value[key], str) or not value[key].strip()):
            raise EvalError(f"usage.{key} must be a nonempty string")
    aliases = value.get("model_aliases", {})
    if not isinstance(aliases, dict) or any(
        not isinstance(part, str) or not part.strip() for pair in aliases.items() for part in pair
    ):
        raise EvalError("usage.model_aliases must map model IDs to model IDs")
    if input_file and ("format" not in value or "file" not in value or type(value.get("partial", False)) is not bool):
        raise EvalError("native_usage requires format and file, with optional boolean partial")
    return value


def subscription_gateway(settings):
    """An explicitly named third-party API gateway can itself be subscription billed.

    This is accounting metadata, not permission to reuse a native CLI login.
    The relay still requires the configured gateway's API credentials and URL.
    """
    return bool(settings.get("metering") and settings.get("billing") == "subscription"
                and settings.get("provider") not in (None, "openai", "anthropic", "google", "gemini"))


def route_observation(sample: dict, settings: dict) -> dict:
    aliases = settings.get("model_aliases", {})
    model = sample["model"]
    result = {**sample}
    if model in aliases and aliases[model] != model:
        result.update(model=aliases[model], reported_model=model)
    for key in ("provider", "price_tier", "cache_write_ttl", "billing"):
        if key in settings:
            result[key] = settings[key]
    inferred = (write_count(result["model"], None, result, result.get("cache_write_by_ttl"))
                if result.get("model_source") not in ("request", "unreported") else None)
    if result["cache_write_input_tokens"] is None and inferred is not None:
        result["cache_write_input_tokens"] = inferred
        read = result["cache_read_input_tokens"]
        if read is not None:
            if result["input_tokens"] is not None:
                result["uncached_input_tokens"] = result["input_tokens"] - read - inferred
            elif result["uncached_input_tokens"] is not None:
                result["input_tokens"] = result["uncached_input_tokens"] + read + inferred
    return result


def route_usage(usage: dict, settings: dict) -> dict:
    if not settings or not usage.get("observations"):
        return usage
    observations = [route_observation(sample, settings) for sample in usage["observations"]]
    result = {**usage, "observations": observations, "by_model": by_model(observations)}
    # Legacy host relays predate provider settings. Recover a missing input total only when
    # their per-request ledger independently proves all generation requests were accounted for.
    if (usage["source"] == "anthropic_gateway" and usage.get("requests")
            and usage.get("complete_requests", 0) + usage.get("non_billable_requests", 0) == usage["requests"]
            and any(sample["input_tokens"] is None for sample in usage["observations"])
            and all(None not in (sample["input_tokens"], sample["output_tokens"]) for sample in observations)):
        result["coverage"] = "complete"
    return result


def unknown_usage(reason: str) -> dict:
    return {"coverage": "unknown", "source": "not_reported", "by_model": {}, "reason": reason}


def validate_usage(value) -> dict:
    if not isinstance(value, dict) or value.get("coverage") not in ("complete", "partial", "unknown"):
        raise EvalError("Usage must specify complete, partial, or unknown coverage")
    if not isinstance(value.get("source"), str) or not value["source"].strip():
        raise EvalError("Usage must specify a nonempty source")
    if not isinstance(value.get("by_model"), dict):
        raise EvalError("Usage must contain a by_model mapping")
    for model, counts in value["by_model"].items():
        if not isinstance(model, str) or not model.strip() or not isinstance(counts, dict):
            raise EvalError("Usage model names must be nonempty and contain token counts")
        if any(type(counts.get(key)) is not int or counts[key] < 0 for key in TOKEN_FIELDS):
            raise EvalError(f"Usage counts for {model} must be nonnegative integers")
        if "cache" in counts:
            cache = counts["cache"]
            if not isinstance(cache, dict) or any(type(cache.get(key)) is not int for key in CACHE_FIELDS):
                raise EvalError(f"Cache usage counts for {model} must be integers")
            if not 0 <= cache["read_input_tokens"] <= cache["measured_input_tokens"] <= counts["input_tokens"]:
                raise EvalError(f"Cache use for {model} exceeds the corresponding input count")
    validate_usage_details(value)
    source = str(value.get("source", ""))
    native_format = value.get("native_format")
    legacy_codex = native_format is None and (source in ("codex", "codex_rollouts") or source.endswith("_codex_native"))
    if native_format == "codex" or legacy_codex:
        samples = value.get("observations", [])
        corrected = []
        for sample in samples:
            raw = sample.get("raw_usage")
            if isinstance(raw, dict) and "input_tokens" in raw:
                if raw.get("cached_input_tokens") is None and sample["cache_read_input_tokens"] == 0:
                    sample = {**sample, "cache_read_input_tokens": None, "uncached_input_tokens": None}
                if (raw.get("cache_write_input_tokens") is None and sample["cache_write_input_tokens"] == 0
                        and not known_no_write_charge(sample["model"], sample)):
                    sample = {**sample, "cache_write_input_tokens": None, "uncached_input_tokens": None}
            corrected.append(sample)
        if corrected != samples:
            return {**value, "observations": corrected, "by_model": by_model(corrected)}
    return value


def validate_usage_details(usage: dict) -> None:
    if "observations" in usage:
        samples = usage["observations"]
        if not isinstance(samples, list):
            raise EvalError("Usage observations must be a list")
        for sample in samples:
            validate_observation(sample)
        if by_model(samples) != usage["by_model"]:
            raise EvalError("Usage observations do not match the token totals")
    amounts = usage.get("reported_amounts", [])
    if not isinstance(amounts, list):
        raise EvalError("Reported amounts must be a list")
    for amount in amounts:
        if (not isinstance(amount, dict) or amount.get("kind") not in AMOUNT_KINDS
                or any(not isinstance(amount.get(key), str) or not amount[key] for key in ("unit", "source"))):
            raise EvalError("Invalid reported amount")
        decimal_amount(amount.get("amount"))


def validate_observation(sample) -> None:
    if not isinstance(sample, dict) or not isinstance(sample.get("model"), str) or not sample["model"].strip():
        raise EvalError("A usage observation needs a model ID")
    for key in ("input_tokens", *TOKEN_COMPONENTS):
        if key not in sample or (sample[key] is not None and count(sample[key]) is None):
            raise EvalError(f"Invalid observation token count: {key}")
    inputs = [sample[key] for key in INPUT_COMPONENTS]
    known = sum(number for number in inputs if number is not None)
    total = sample["input_tokens"]
    if total is not None and (known > total or (None not in inputs and known != total)):
        raise EvalError("Observation input components do not match total input")
    split = sample.get("cache_write_by_ttl")
    if split is not None:
        if (not isinstance(split, dict) or any(
            not isinstance(ttl, str) or not ttl or count(tokens) is None for ttl, tokens in split.items()
        ) or (sample["cache_write_input_tokens"] is not None and sum(split.values()) > sample["cache_write_input_tokens"])):
            raise EvalError("Invalid cache write TTL counts")
    for key in ("scope", "provider", "price_tier", "service_tier", "cache_write_ttl", "timestamp", "request_id", "billing"):
        if key in sample and (not isinstance(sample[key], str) or not sample[key].strip()):
            raise EvalError(f"Invalid observation {key}")
