"""Import selected public USD token rates into CapEval's offline snapshot format."""

import re
from pathlib import Path

from ..storage import EvalError, file_digest, read_json
from .usage import decimal_amount, decimal_text


SPEED_SUFFIXES = {"standard": "", "priority": "_priority", "ultrafast": "_ultrafast",
                  "flex": "_flex", "batch": "_batches"}
CONTEXT_TIER = re.compile(r"input_cost_per_token_above_(\d+)k_tokens(?:_priority|_ultrafast|_flex|_batches)?$")


def model_rules(entry):
    def price(field, suffix):
        value = entry.get(field + suffix)
        return None if value is None else decimal_text(decimal_amount(value) * 1_000_000)

    thresholds = sorted({int(match[1]) for key in entry if (match := CONTEXT_TIER.fullmatch(key))}, reverse=True)
    rules = []
    for tier, speed in SPEED_SUFFIXES.items():
        if entry.get("input_cost_per_token" + speed) is None:
            continue
        for threshold in [*thresholds, None]:
            suffix = (f"_above_{threshold}k_tokens" if threshold is not None else "") + speed
            rule = {"tier": tier}
            if threshold is not None:
                rule["min_input_tokens"] = threshold * 1000 + 1
            for name, field in (("input", "input_cost_per_token"), ("output", "output_cost_per_token"),
                                ("cache_read", "cache_read_input_token_cost")):
                rate = price(field, suffix)
                if rate is None and name == "cache_read":
                    rate = price("input_cost_per_token_cache_hit", suffix)
                if rate is not None:
                    rule[name] = rate
            write = price("cache_creation_input_token_cost", suffix)
            if write is not None:
                rule["cache_write"] = write
                for long_field, short_ttl, long_ttl in (("12hr", "30m", "12h"), ("1hr", "5m", "1h")):
                    long_rate = price(f"cache_creation_input_token_cost_above_{long_field}", suffix)
                    if long_rate is not None:
                        rule["cache_write"] = {short_ttl: write, long_ttl: long_rate}
                        break
            # Keep incomplete published tiers visible as a pricing gap.
            rules.append(rule)
    if not rules or entry.get("output_cost_per_token") is None:
        raise EvalError("LiteLLM model has no standard input/output token rates")
    return rules


def convert_catalog(entries, models, as_of, source):
    if not isinstance(entries, dict):
        raise EvalError("LiteLLM catalog must map model IDs to price entries")
    providers, reference, ambiguous = {}, {}, set()
    for key in sorted(set(models)):
        entry = entries.get(key)
        if not isinstance(entry, dict) or not isinstance(entry.get("litellm_provider"), str):
            raise EvalError(f"Missing LiteLLM model: {key}")
        provider = entry["litellm_provider"]
        name = key.removeprefix(provider + "/").lower()
        channel = providers.setdefault(provider, {"currency": "USD", "source": source, "models": {}})
        rules = model_rules(entry)
        if name in channel["models"] and channel["models"][name] != rules:
            raise EvalError(f"Conflicting LiteLLM prices for {provider}/{name}")
        channel["models"][name] = rules
        for alias in {key.lower(), name}:
            if alias in reference and reference[alias] != provider:
                ambiguous.add(alias)
            reference[alias] = provider
    return {"version": 1, "as_of": as_of, "providers": providers,
            "reference_models": {k: v for k, v in reference.items() if k not in ambiguous}}


def import_catalog(path: Path, models: list[str], as_of: str) -> dict:
    return convert_catalog(read_json(path), models, as_of, f"LiteLLM catalog sha256:{file_digest(path)}")
