"""Versioned, offline per-token pricing for measured model usage."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from ..storage import EvalError, read_json
from .usage import decimal_amount, decimal_text


PER_MILLION = 1_000_000
RATE_KEYS = ("input", "cache_read", "cache_write", "output")
BOUNDS = ("min_input_tokens", "max_input_tokens", "min_output_tokens", "max_output_tokens")


def load_prices(value: str, base: Path = Path()) -> dict:
    if value == "litellm":
        from .litellm import convert_catalog
        snapshot = read_json(Path(__file__).with_name("litellm-snapshot.json"))
        return validate_prices(convert_catalog(snapshot["entries"], snapshot["entries"],
                                                snapshot["as_of"], snapshot["source"]))
    path = Path(__file__).with_name("official-prices.json") if value == "official" else base / value
    return validate_prices(read_json(path))


def validate_prices(book) -> dict:
    if not isinstance(book, dict) or type(book.get("version")) is not int or book["version"] != 1:
        raise EvalError("Price snapshot version must be 1")
    try:
        date.fromisoformat(book.get("as_of"))
    except (TypeError, ValueError) as exc:
        raise EvalError("Price snapshot must have an ISO as_of date") from exc
    providers = book.get("providers")
    if not isinstance(providers, dict) or not providers:
        raise EvalError("Price snapshot must have providers")
    for name, provider in providers.items():
        if not isinstance(name, str) or not name or not isinstance(provider, dict):
            raise EvalError("Invalid pricing provider")
        currency = provider.get("currency")
        if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
            raise EvalError(f"Invalid three-letter pricing currency for {name}")
        if not isinstance(provider.get("source"), str) or not provider["source"].strip():
            raise EvalError(f"Pricing provider {name} needs a source")
        models = provider.get("models")
        if not isinstance(models, dict) or not models:
            raise EvalError(f"Missing models for pricing provider {name}")
        aliases = provider.get("aliases", {})
        if not isinstance(aliases, dict) or any(
            not isinstance(alias, str) or not isinstance(model, str) or model not in models
            for alias, model in aliases.items()
        ):
            raise EvalError(f"Invalid price model aliases for {name}")
        if provider.get("schedule") not in (None, "china-peak"):
            raise EvalError(f"Unknown pricing schedule for {name}")
        for model, rules in models.items():
            if not isinstance(model, str) or not isinstance(rules, list) or not rules:
                raise EvalError(f"Expected ordered price rules for {name}/{model}")
            for rule in rules:
                validate_rule(rule)
    reference = book.get("reference_models", {})
    if not isinstance(reference, dict) or any(not isinstance(key, str) or not isinstance(channel, str)
                                              or channel not in providers for key, channel in reference.items()):
        raise EvalError("Invalid public price reference models")
    calendar = book.get("china_calendar", {})
    if not isinstance(calendar, dict):
        raise EvalError("Price snapshot china_calendar must be a mapping")
    for year, holidays in calendar.items():
        try:
            if not isinstance(year, str) or not year.isdigit() or not isinstance(holidays, list):
                raise ValueError
            if any(str(date.fromisoformat(day).year) != year for day in holidays):
                raise ValueError
        except (ValueError, TypeError) as exc:
            raise EvalError("Invalid holiday date in price snapshot") from exc
    return book


def validate_rule(rule) -> None:
    if not isinstance(rule, dict) or rule.keys() - {*RATE_KEYS, *BOUNDS, "tier"}:
        raise EvalError("Invalid price rule")
    if "tier" in rule and (not isinstance(rule["tier"], str) or not rule["tier"]):
        raise EvalError("Invalid price rule tier")
    for key in BOUNDS:
        if key in rule and (type(rule[key]) is not int or rule[key] < 0):
            raise EvalError(f"Invalid price rule {key}")
    for key, rate in ((key, rule[key]) for key in RATE_KEYS if key in rule):
        if key == "cache_write" and isinstance(rate, dict):
            if not rate or any(not isinstance(ttl, str) or not ttl for ttl in rate):
                raise EvalError("Cache write prices must be keyed by TTL")
            for value in rate.values():
                decimal_amount(value)
        else:
            decimal_amount(rate)


def china_tier(sample: dict, calendar: dict) -> str | None:
    if sample.get("scope") != "request" or not sample.get("timestamp"):
        return None
    try:
        stamp = datetime.fromisoformat(sample["timestamp"])
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return None
    beijing = stamp.astimezone(timezone(timedelta(hours=8)))
    if beijing.weekday() >= 5 or not (9 <= beijing.hour < 12 or 14 <= beijing.hour < 18):
        return "off-peak"
    holidays = calendar.get(str(beijing.year))
    if holidays is None:
        return None
    return "off-peak" if beijing.date().isoformat() in holidays else "peak"


def bound_matches(sample: dict, rule: dict) -> bool | None:
    aggregate = sample.get("scope") != "request"
    ambiguous = False
    for key in BOUNDS:
        if key not in rule:
            continue
        limit = rule[key]
        tokens = sample["input_tokens" if "input" in key else "output_tokens"]
        if key.startswith("min") and limit == 0:
            continue
        if tokens is None:
            ambiguous = True
        elif aggregate and tokens >= limit:
            ambiguous = True
        elif (tokens >= limit) != key.startswith("min"):
            return False
    return None if ambiguous else True


def model_has_multiple_tiers(book: dict | None, sample: dict) -> bool:
    """Return True unless the frozen catalog proves the matched model has only one pricing tier."""
    if not book:
        return True
    model = sample["model"].strip().lower()
    if model == "unknown-model" or sample.get("model_source") in ("request", "unreported"):
        return True
    base_model = re.sub(r"\[(?:\d+(?:k|m))\]$", "", model)
    channel = sample.get("provider")
    if channel is None and sample.get("billing") != "gateway":
        channel = book.get("reference_models", {}).get(base_model)
    provider = book["providers"].get(channel)
    if provider is None:
        return True
    aliases = provider.get("aliases", {})
    if model not in aliases and model not in provider["models"]:
        model = base_model.removeprefix(channel + "/")
    model = aliases.get(model, model)
    rules = provider["models"].get(model)
    if not rules:
        return True
    if provider.get("schedule") == "china-peak":
        return False
    return len({rule.get("tier", "standard") for rule in rules}) > 1


def normalize_service_tier(tier: str | None) -> str | None:
    return {"auto": "standard", "default": "standard", "fast": "priority"}.get(tier, tier)


def select_rule(book: dict, sample: dict) -> tuple[str, dict] | str:
    model = sample["model"].strip().lower()
    if model == "unknown-model" or sample.get("model_source") in ("request", "unreported"):
        return "unconfirmed_model"
    base_model = re.sub(r"\[(?:\d+(?:k|m))\]$", "", model)
    channel = sample.get("provider")
    if channel is None and sample.get("billing") != "gateway":
        channel = book.get("reference_models", {}).get(base_model)
    provider = book["providers"].get(channel)
    if provider is None:
        return "unknown_provider"
    aliases = provider.get("aliases", {})
    if model not in aliases and model not in provider["models"]:
        model = base_model.removeprefix(channel + "/")
    model = aliases.get(model, model)
    rules = provider["models"].get(model)
    if not rules:
        return "unknown_model"
    tier = sample.get("price_tier")
    if tier is None and provider.get("schedule") == "china-peak":
        tier = china_tier(sample, book.get("china_calendar", {}))
        if tier is None:
            return "missing_schedule"
    if tier is None:
        tier = normalize_service_tier(sample.get("service_tier")) or "standard"
    for rule in rules:
        if rule.get("tier", "standard") != tier:
            continue
        match = bound_matches(sample, rule)
        if match is None:
            return "missing_request_size"
        if match:
            return provider["currency"], rule
    return "unknown_price_tier"


def write_charges(sample: dict, rule: dict) -> list[tuple[int | None, object]]:
    tokens = sample["cache_write_input_tokens"]
    rates = rule.get("cache_write")
    if not isinstance(rates, dict):
        return [(tokens, rates)]
    split = sample.get("cache_write_by_ttl", {})
    charges = [(size, rates.get(ttl)) for ttl, size in split.items()]
    remaining = None if tokens is None else tokens - sum(split.values())
    return [*charges, (remaining, rates.get(sample.get("cache_write_ttl")))]


def cost_change(left, right):
    if not left or not right:
        return None
    if len(left) == 1:
        currency = next(iter(left))
    elif len(right) == 1:
        currency = next(iter(right))
    elif all(Decimal(amount) == 0 for total in (left, right) for amount in total.values()):
        return {"currency": None, "delta": "0", "percent": None}
    else:
        return None
    for total in (left, right):
        if total.keys() != {currency} and (currency not in total or any(Decimal(value) for value in total.values())):
            return None
    old = Decimal(left[currency])
    delta = Decimal(right[currency]) - old
    return {"currency": currency, "delta": decimal_text(delta),
            "percent": round(float(100 * delta / old), 4) if old else None}


def price_observation(book: dict, sample: dict) -> tuple[str | None, Decimal | None, str | None]:
    matched = select_rule(book, sample)
    if isinstance(matched, str):
        return None, None, matched
    currency, rule = matched
    charges = [
        (sample["uncached_input_tokens"], rule.get("input")),
        (sample["cache_read_input_tokens"], rule.get("cache_read")),
        *write_charges(sample, rule),
        (sample["output_tokens"], rule.get("output")),
    ]
    known = [
        Decimal(0) if tokens == 0 else tokens * decimal_amount(rate) / PER_MILLION
        for tokens, rate in charges if tokens is not None and (tokens == 0 or rate is not None)
    ]
    gap = None if len(known) == len(charges) else "missing_tokens_or_rate"
    return currency, sum(known, Decimal(0)) if known else None, gap


def confirmed_free_usage(usage):
    if usage["coverage"] != "complete" or usage["by_model"] or usage.get("reported_amounts"):
        return False
    requests = usage.get("requests")
    source, provenance = usage.get("source"), usage.get("provenance")
    # Older controllers encoded provenance in their source labels.
    legacy_controller = (isinstance(source, str) and source.endswith(":no_model_call")
                         and provenance == f"{source.removesuffix(':no_model_call')}_controller")
    controller = provenance == "host_controller" or legacy_controller
    relay = provenance == "host_relay" or (provenance is None and str(source).endswith("_gateway"))
    return (
        (source == "benchflow:no_model_call" and provenance != "command_reported")
        or (controller and type(requests) is int and requests == 0)
        or (relay and type(requests) is int and 0 < requests == usage.get("non_billable_requests"))
    )


def estimate(book: dict, usages: list[dict], expected: int) -> dict:
    totals: dict[str, Decimal] = defaultdict(Decimal)
    gaps = Counter()
    covered = priced = observations = 0
    scopes, priced_scopes, assumptions = Counter(), Counter(), Counter()
    for usage in usages:
        samples = usage.get("observations", [])
        if usage["coverage"] == "complete" and (samples or confirmed_free_usage(usage)):
            covered += 1
        else:
            gaps["incomplete_usage" if samples else "missing_breakdown"] += 1
        for sample in samples:
            observations += 1
            scope = sample.get("scope", "unknown")
            scopes[scope] += 1
            currency, amount, gap = price_observation(book, sample)
            if amount is not None:
                totals[currency] += amount
            if gap:
                gaps[gap] += 1
            else:
                priced += 1
                priced_scopes[scope] += 1
                if (not sample.get("service_tier") and not sample.get("price_tier")
                        and model_has_multiple_tiers(book, sample)):
                    assumptions["standard_tier"] += 1
    if expected > len(usages):
        gaps["missing_trial"] += expected - len(usages)
    complete = expected > 0 and covered == expected and not gaps
    observed = {currency: decimal_text(amount) for currency, amount in sorted(totals.items())}
    if complete and not observations:
        # No model usage was chargeable in any included trial, regardless of the catalog currency.
        observed = {p["currency"]: "0" for p in book["providers"].values()}
    return {
        "coverage": "complete" if complete else ("partial" if observed else "unknown"),
        "observed": observed, "total": observed if complete else None,
        "observations": observations, "priced_observations": priced, "gaps": dict(gaps),
        "by_scope": dict(scopes), "priced_by_scope": dict(priced_scopes), "assumptions": dict(assumptions),
    }


def summarize_pricing(usages: list[dict], book: dict | None, *, expected: int | None = None) -> dict:
    totals: dict[tuple[str, str, str], Decimal] = defaultdict(Decimal)
    for usage in usages:
        for entry in usage.get("reported_amounts", []):
            totals[entry["kind"], entry["unit"], entry["source"]] += decimal_amount(entry["amount"])
    return {
        "billing_modes": sorted({sample["billing"] for usage in usages for sample in usage.get("observations", [])
                                if sample.get("billing")}),
        "estimated": estimate(book, usages, len(usages) if expected is None else expected) if book else None,
        "reported": [
            {"kind": kind, "unit": unit, "source": source, "amount": decimal_text(amount)}
            for (kind, unit, source), amount in sorted(totals.items())
        ],
    }


def configured_model_estimate(usage: dict, book: dict | None, model: str | None) -> dict | None:
    """Quote measured usage under a model assumption without changing attribution."""
    if not book or model in (None, "", "auto", "unknown-model"):
        return None
    observations = usage.get("observations", [])
    if not observations or any(
        sample["model"] not in (model, "unknown-model") or sample.get("model_source") not in ("request", "unreported")
        for sample in observations
    ):
        return None
    quoted = [{**sample, "model": model, "model_source": "estimate_assumption"} for sample in observations]
    reference = estimate(book, [{**usage, "observations": quoted}], 1)
    if reference["observed"]:
        return {**reference, "model": model, "price_as_of": book["as_of"]}
    return None
