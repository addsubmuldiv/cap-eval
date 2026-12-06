import json

import pytest

from cap_eval.cli import main
from cap_eval.storage import read_json


def write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def write_events(path, *events):
    path.write_text("".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events), encoding="utf-8")


def test_controller_zero_usage_depends_on_receipt_not_source_name():
    from cap_eval.accounting.pricing import estimate

    book = {"providers": {"provider": {"currency": "USD"}}}
    usage = {"coverage": "complete", "source": "custom-preflight", "by_model": {}, "requests": 0}
    assert estimate(book, [{**usage, "provenance": "host_controller"}], 1)["total"] == {"USD": "0"}
    assert estimate(book, [{**usage, "provenance": "command_reported"}], 1)["total"] is None
    assert estimate(book, [{**usage, "provenance": "host_controller", "requests": 1}], 1)["total"] is None
    legacy = {**usage, "source": "legacy:no_model_call", "provenance": "legacy_controller"}
    assert estimate(book, [legacy], 1)["total"] == {"USD": "0"}


def test_freeze_litellm_catalog_prices_request_boundaries_without_charging_a_gateway(tmp_path):
    from cap_eval.accounting.pricing import load_prices, summarize_pricing
    from cap_eval.accounting.usage import observation, usage_result

    catalog, snapshot = tmp_path / "catalog.json", tmp_path / "prices.json"
    write_json(catalog, {"sample": {"litellm_provider": "openai", "input_cost_per_token": 0.000001,
        "output_cost_per_token": 0.000002, "input_cost_per_token_above_1k_tokens": 0.000003,
        "output_cost_per_token_above_1k_tokens": 0.000004, "cache_read_input_token_cost": 0.0000005,
        "cache_creation_input_token_cost": 0.000002, "cache_creation_input_token_cost_above_12hr": 0.000003}})
    assert main(["freeze-prices", str(catalog), "--model", "sample", "--as-of", "2026-12-01", "-o", str(snapshot)]) == 0
    book = load_prices(str(snapshot))
    def measured(inputs, **fields):
        return observation("sample", input_value=inputs, output=10, cache_read=0, cache_write=0,
                           inclusive=True, **fields)

    rows = [measured(1000, scope="request"), measured(1001, scope="request"),
            measured(1001, scope="session", billing="subscription")]
    usage = usage_result("codex", rows, complete=True)
    estimate = summarize_pricing([usage], book)["estimated"]
    assert estimate["observed"] == {"USD": "0.004063"} and estimate["total"] is None
    assert estimate["gaps"] == {"missing_request_size": 1}
    assert estimate["priced_by_scope"] == {"request": 2} and estimate["assumptions"] == {}
    samples = [measured(100, provider="my-router"), measured(100, billing="gateway")]
    unknown = summarize_pricing([usage_result("api", samples, complete=True)], book)["estimated"]
    assert unknown["gaps"] == {"unknown_provider": 2} and unknown["observed"] == {}
    ttl = observation("sample", input_value=8, output=0, cache_read=0, cache_write=8, inclusive=True,
                      cache_write_by_ttl={"30m": 1, "12h": 7}, scope="request")
    assert summarize_pricing([usage_result("api", [ttl], complete=True)], book)["estimated"]["total"] == {"USD": "0.000023"}


def test_bundled_luna_catalog_distinguishes_partial_billing_and_service_tier(tmp_path):
    source, output = tmp_path / "events.jsonl", tmp_path / "usage.json"
    write_events(source, {"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 900,
                                                               "output_tokens": 100, "reasoning_output_tokens": 10}})
    assert main(["usage", "codex", str(source), "--model", "gpt-6-luna", "--billing", "subscription",
                 "--prices", "litellm", "-o", str(output)]) == 0
    price = read_json(output)["pricing"]
    assert price["estimated"]["total"] is None
    assert price["estimated"]["gaps"] == {"unconfirmed_model": 1}
    from cap_eval.accounting.pricing import configured_model_estimate, load_prices
    snapshot = load_prices("litellm")
    requested_usage = read_json(output)
    quote = configured_model_estimate(requested_usage, snapshot, "gpt-6-luna")
    assert quote["model"] == "gpt-6-luna" and quote["coverage"] == "partial"
    assert quote["observed"]["USD"]
    assert configured_model_estimate(requested_usage, snapshot, "auto") is None
    assert requested_usage["observations"][0]["model_source"] == "request"
    assert read_json(output)["observations"][0]["model_source"] == "request"
    assert read_json(output)["observations"][0]["cache_write_input_tokens"] is None
    assert price["billing_modes"] == ["subscription"] and price["reported"] == []
    write_events(source, {"type": "turn.completed", "model": "gpt-6-luna", "usage": {"input_tokens": 1000, "cached_input_tokens": 900,
                                                               "cache_write_input_tokens": 0, "output_tokens": 100}})
    assert main(["usage", "codex", str(source), "--model", "gpt-6-luna", "--billing", "subscription",
                 "--prices", "litellm", "-o", str(output)]) == 0
    assert read_json(output)["pricing"]["estimated"]["total"] == {"USD": "0.000069"}


@pytest.mark.parametrize(("provider", "model", "expected_write"), [
    ("openai", "gpt-6.2-sol", None), ("openai", "gpt-5.5", 0),
    ("kimi", "kimi-k3", None), ("deepseek", "deepseek-v4-flash", 0),
    ("private", "gpt-5.5", None),
])
def test_codex_missing_cache_counters_require_independent_evidence(tmp_path, provider, model, expected_write):
    from cap_eval.accounting.native_usage import read_native_usage

    source = tmp_path / "codex.jsonl"
    write_events(source, {"type": "turn.completed", "model": model, "usage": {"input_tokens": 50, "output_tokens": 3}})
    sample = read_native_usage(source, {"format": "codex", "model": model, "provider": provider})["observations"][0]
    assert sample["cache_read_input_tokens"] is None and sample["uncached_input_tokens"] is None
    assert sample["input_tokens"] == 50 and sample["cache_write_input_tokens"] == expected_write


@pytest.mark.parametrize("format_name", ["anthropic-api", "claude-code"])
def test_anthropic_compatible_native_infers_only_a_known_write_channel(tmp_path, format_name):
    from cap_eval.accounting.native_usage import read_native_usage

    path = tmp_path / "claude.json"
    if format_name == "anthropic-api":
        value = {"id": "x", "model": "alias", "stop_reason": "end_turn",
                 "usage": {"input_tokens": 4, "cache_read_input_tokens": 6, "output_tokens": 2}}
    else:
        value = {"type": "result", "subtype": "success", "modelUsage": {
            "alias": {"inputTokens": 4, "cacheReadInputTokens": 6, "outputTokens": 2}}}
    write_json(path, value)
    settings = {"format": format_name, "model_aliases": {"alias": "deepseek-v4-flash"}}
    known = read_native_usage(path, {**settings, "provider": "deepseek"})
    unknown = read_native_usage(path, {**settings, "provider": "private"})
    assert known["coverage"] == "complete" and known["observations"][0]["input_tokens"] == 10
    assert known["observations"][0]["cache_write_input_tokens"] == 0
    assert unknown["coverage"] == "partial" and unknown["observations"][0]["cache_write_input_tokens"] is None


def claude_result(model="claude-sonnet-4-6"):
    return {
        "type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 9.99,
        "usage": {"input_tokens": 1, "output_tokens": 1},
        "modelUsage": {model: {
            "inputTokens": 1000, "cacheReadInputTokens": 2000,
            "cacheCreationInputTokens": 0, "outputTokens": 100,
        }},
    }


def test_claude_code_can_price_glm_under_an_alias(tmp_path):
    source, output = tmp_path / "native.json", tmp_path / "usage.json"
    write_json(source, claude_result())
    assert main([
        "usage", "claude-code", str(source), "--provider", "zhipu", "--model-alias",
        "claude-sonnet-4-6=glm-5.3", "--prices", "official", "-o", str(output),
    ]) == 0
    usage = read_json(output)
    assert usage["by_model"]["glm-5.3"]["input_tokens"] == 3000
    assert usage["by_model"]["glm-5.3"]["output_tokens"] == 100
    assert usage["observations"][0]["reported_model"] == "claude-sonnet-4-6"
    assert usage["pricing"]["estimated"]["total"] == {"CNY": "0.0148"}
    assert usage["reported_amounts"][0] == {
        "amount": "9.99", "unit": "USD", "kind": "client_estimate", "source": "claude-code",
    }


def test_codex_total_input_and_reasoning_do_not_double_count(tmp_path):
    source, output = tmp_path / "codex.jsonl", tmp_path / "usage.json"
    write_events(source, {"type": "turn.started"}, {"type": "turn.completed", "usage": {
        "input_tokens": 1000, "cached_input_tokens": 900, "cache_write_input_tokens": 40,
        "output_tokens": 30, "reasoning_output_tokens": 20,
    }})
    assert main(["usage", "codex", str(source), "--model", "gpt-6.2-sol", "-o", str(output)]) == 0
    usage = read_json(output)
    assert usage["observations"][0]["uncached_input_tokens"] == 60
    assert usage["observations"][0]["reasoning_tokens"] == 20
    assert usage["by_model"]["gpt-6.2-sol"] == {
        "input_tokens": 1000, "output_tokens": 30,
        "cache": {"measured_input_tokens": 1000, "read_input_tokens": 900},
    }


def test_claude_interruption_keeps_input_without_using_placeholder_output(tmp_path):
    source, output = tmp_path / "claude.jsonl", tmp_path / "usage.json"
    event = {"type": "assistant", "message": {"id": "once", "model": "glm-5.3", "usage": {
        "input_tokens": 10, "cache_read_input_tokens": 90, "cache_creation_input_tokens": 0,
        "output_tokens": 1,
    }}}
    write_events(source, event, event)
    assert main([
        "usage", "claude-code", str(source), "--provider", "zhipu", "--prices", "official",
        "-o", str(output),
    ]) == 0
    usage = read_json(output)
    assert usage["coverage"] == "partial"
    assert len(usage["observations"]) == 1
    assert usage["by_model"]["glm-5.3"]["input_tokens"] == 100
    assert usage["observations"][0]["output_tokens"] is None
    assert usage["pricing"]["estimated"]["observed"] == {"CNY": "0.00026"}
    assert usage["pricing"]["estimated"]["total"] is None


@pytest.mark.parametrize(("time", "amount"), [
    ("2026-11-30T01:00:00Z", "0.01008"),
    ("2026-11-30T11:00:00Z", "0.00504"),
    ("2026-10-01T01:00:00Z", "0.00504"),
    ("2027-01-01T01:00:00Z", "0.00504"),
    ("2027-01-04T01:00:00Z", "0.01008"),
    ("2027-01-04T11:00:00Z", "0.00504"),
    ("2028-01-04T01:00:00Z", None),
])
def test_deepseek_prices_each_completed_request_at_beijing_time(tmp_path, time, amount):
    source, output = tmp_path / "deepseek.json", tmp_path / "usage.json"
    write_json(source, {"id": "req", "created": time, "model": "deepseek-v4-flash", "usage": {
        "prompt_tokens": 3000, "prompt_cache_hit_tokens": 2000,
        "prompt_cache_miss_tokens": 1000, "completion_tokens": 1000,
    }})
    assert main([
        "usage", "openai-api", str(source), "--provider", "deepseek", "--prices", "official",
        "-o", str(output),
    ]) == 0
    assert read_json(output)["pricing"]["estimated"]["total"] == ({"CNY": amount} if amount is not None else None)


def test_one_bad_api_usage_sample_keeps_other_requests(tmp_path):
    from cap_eval.accounting.native_usage import read_native_usage

    source = tmp_path / "api.jsonl"
    write_events(
        source,
        {"id": "good", "model": "test-model", "usage": {"input_tokens": 12, "output_tokens": 5}},
        {"id": "bad", "model": "test-model", "usage": {
            "input_tokens": 1, "input_tokens_details": {"cached_tokens": 7}, "output_tokens": 5,
        }},
    )
    measured = read_native_usage(source, {"format": "openai-api"})
    assert measured["coverage"] == "partial"
    assert measured["by_model"]["test-model"]["input_tokens"] == 12
    assert len(measured["observations"]) == 1


@pytest.mark.parametrize("status", ["in_progress", {"invalid": True}, []])
def test_nonterminal_openai_response_keeps_counts_but_leaves_coverage_partial(tmp_path, status):
    from cap_eval.accounting.native_usage import read_native_usage

    source = tmp_path / "api.jsonl"
    counts = {"input_tokens": 12, "output_tokens": 5}
    write_events(source, {"id": "one", "model": "test-model", "usage": counts},
                 {"id": "two", "model": "test-model", "usage": counts, "status": status})
    measured = read_native_usage(source, {"format": "openai-api"})
    assert measured["coverage"] == "partial"
    assert measured["by_model"]["test-model"]["input_tokens"] == 24


def test_kimi_prices_two_write_lifetimes_without_recounting_input(tmp_path):
    source, output = tmp_path / "kimi.json", tmp_path / "usage.json"
    write_json(source, {"id": "req", "model": "kimi-k3", "usage": {
        "prompt_tokens": 1000, "completion_tokens": 25,
        "prompt_tokens_details": {"cached_tokens": 400, "cache_write_tokens": 500},
    }, "headers": {"Msh-Usage-Cache-Write-Tokens-5m": "300", "Msh-Usage-Cache-Write-Tokens-1h": "200"}})
    assert main([
        "usage", "openai-api", str(source), "--provider", "kimi", "--prices", "official",
        "-o", str(output),
    ]) == 0
    usage = read_json(output)
    assert usage["by_model"]["kimi-k3"]["input_tokens"] == 1000
    assert usage["observations"][0]["uncached_input_tokens"] == 100
    assert usage["pricing"]["estimated"]["total"] == {"CNY": "0.0193"}

    payload = read_json(source)
    del payload["headers"]
    write_json(source, payload)
    assert main(["usage", "openai-api", str(source), "--provider", "kimi", "--prices", "official",
                 "-o", str(output)]) == 0
    estimate = read_json(output)["pricing"]["estimated"]
    assert estimate["observed"] == {"CNY": "0.0053"}
    assert estimate["total"] is None


def test_glm_prices_request_size_not_session_total(tmp_path):
    source, output = tmp_path / "glm.jsonl", tmp_path / "usage.json"
    write_events(source, *[
        {"id": identifier, "model": "glm-5.1", "usage": {
            "prompt_tokens": inputs, "completion_tokens": 100,
            "prompt_tokens_details": {"cached_tokens": hits},
        }}
        for identifier, inputs, hits in (("short", 25000, 5000), ("long", 40000, 10000))
    ])
    assert main(["usage", "openai-api", str(source), "--provider", "zhipu", "--prices", "official",
                 "-o", str(output)]) == 0
    assert read_json(output)["pricing"]["estimated"]["total"] == {"CNY": "0.3917"}

    write_json(source, {"type": "result", "subtype": "success", "modelUsage": {"glm-5.1": {
        "inputTokens": 50000, "cacheReadInputTokens": 15000, "cacheCreationInputTokens": 0, "outputTokens": 200,
    }}})
    assert main(["usage", "claude-code", str(source), "--provider", "zhipu", "--prices", "official",
                 "-o", str(output)]) == 0
    pricing = read_json(output)["pricing"]["estimated"]
    assert pricing["total"] is None
    assert pricing["gaps"] == {"missing_request_size": 1}


def test_unrecognized_gateway_does_not_inherit_model_makers_price(tmp_path):
    source, output = tmp_path / "claude.json", tmp_path / "usage.json"
    write_json(source, claude_result("glm-5.3"))
    assert main(["usage", "claude-code", str(source), "--provider", "a-private-gateway", "--prices", "official",
                 "-o", str(output)]) == 0
    pricing = read_json(output)["pricing"]
    assert pricing["estimated"]["total"] is None
    assert pricing["estimated"]["gaps"] == {"unknown_provider": 1}
    assert pricing["reported"][0]["kind"] == "client_estimate"


def test_codex_does_not_add_cumulative_turn_summaries(tmp_path):
    source, output = tmp_path / "codex.jsonl", tmp_path / "usage.json"
    write_events(source, {"type": "turn.started"}, {"type": "turn.completed", "usage": {
        "input_tokens": 100, "cached_input_tokens": 10, "cache_write_input_tokens": 0, "output_tokens": 10,
    }}, {"type": "turn.started"}, {"type": "turn.completed", "usage": {
        "input_tokens": 200, "cached_input_tokens": 70, "cache_write_input_tokens": 0, "output_tokens": 30,
    }})
    assert main(["usage", "codex", str(source), "--model", "actual", "-o", str(output)]) == 0
    usage = read_json(output)
    assert usage["by_model"]["actual"]["input_tokens"] == 200
    assert usage["coverage"] == "partial"


def test_codex_request_ledger_can_be_priced_by_request(tmp_path):
    source, output = tmp_path / "codex-rollout.jsonl", tmp_path / "usage.json"
    usage = {"input_tokens": 150000, "cached_input_tokens": 100000, "cache_write_input_tokens": 0,
             "output_tokens": 100, "reasoning_output_tokens": 25}
    charge = {"type": "token_usage_record", "payload": {"response_id": "one", "usage": usage}}
    write_events(source,
                 {"type": "session_meta", "payload": {"id": "actual-run"}},
                 {"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}},
                 {"type": "response_item", "payload": {"output": "a\u2028b\u2029c"}},
                 charge, charge, {"type": "token_usage_record", "payload": {"response_id": "two", "usage": usage}},
                 {"type": "event_msg", "payload": {"type": "task_complete"}})
    assert main(["usage", "codex", str(source), "--provider", "openai", "--prices", "official",
                 "-o", str(output)]) == 0
    report = read_json(output)
    assert report["by_model"]["gpt-6.2-sol"]["input_tokens"] == 300000
    assert report["pricing"]["estimated"]["total"] == {"USD": "0.222"}


@pytest.mark.parametrize(("format_name", "events", "input_tokens", "output_tokens", "kind"), [
    ("cursor-sdk", [{"model": {"id": "actual"}, "usage": {
        "inputTokens": 10, "outputTokens": 12, "cacheReadTokens": 20, "cacheWriteTokens": 5,
        "reasoningTokens": 4,
    }, "cost": {"chargedCents": 2}}], 35, 12, "billed"),
    ("copilot-sdk", [{"type": "assistant.usage", "data": {
        "model": "actual", "inputTokens": 35, "outputTokens": 12, "cacheReadTokens": 20, "cacheWriteTokens": 5,
        "reasoningTokens": 4,
    }}, {"type": "session.idle"}, {"totalNanoAiu": 1000000000}], 35, 12, "credits"),
    ("opencode", [{"messages": [{"info": {"role": "assistant", "modelID": "actual", "cost": 0.1, "tokens": {
        "input": 10, "cache": {"read": 20, "write": 5}, "output": 8, "reasoning": 4,
    }}}]}], 35, 12, "client_estimate"),
    ("gemini-cli", [{"stats": {"models": {"actual": {"tokens": {
        "prompt": 35, "cached": 20, "candidates": 8, "thoughts": 4, "tool": 0, "total": 47,
    }}}}}], 35, 12, None),
    ("gemini-cli", [{"type": "result", "status": "success", "stats": {"models": {"actual": {
        "input_tokens": 35, "cached": 20, "output_tokens": 12, "total_tokens": 47,
    }}}}], 35, 12, None),
    ("antigravity-cli", [{"event": "result", "result": {"status": "SUCCESS", "usage": {
        "input_tokens": 35, "output_tokens": 12, "thinking_tokens": 4, "cache_read_tokens": 20, "total_tokens": 47,
    }}}], 35, 12, None),
    ("grok-build", [{"type": "end", "modelUsage": {"actual": {
        "inputTokens": 10, "cacheReadInputTokens": 20, "cacheCreationInputTokens": 5, "outputTokens": 12,
    }}, "total_cost_usd_ticks": 250000000}], 35, 12, "provider_reported"),
    ("pi", [{"type": "message_end", "message": {"role": "assistant", "model": "actual", "usage": {
        "input": 10, "output": 12, "cacheRead": 20, "cacheWrite": 5, "reasoning": 4, "cost": {"total": 0.1},
    }}}, {"type": "agent_end"}], 35, 12, "client_estimate"),
])
def test_native_usage_formats(tmp_path, format_name, events, input_tokens, output_tokens, kind):
    source, output = tmp_path / "native.jsonl", tmp_path / "usage.json"
    write_events(source, *events)
    assert main(["usage", format_name, str(source), "--model", "actual", "-o", str(output)]) == 0
    usage = read_json(output)
    assert usage["by_model"]["actual"]["input_tokens"] == input_tokens
    assert usage["by_model"]["actual"]["output_tokens"] == output_tokens
    assert [amount["kind"] for amount in usage.get("reported_amounts", [])] == ([kind] if kind else [])


def test_zero_usage_can_be_compared_to_single_currency_cost():
    from cap_eval.accounting.pricing import cost_change

    assert cost_change({"USD": "0", "CNY": "0"}, {"USD": "1"}) == {
        "currency": "USD", "delta": "1", "percent": None,
    }
    assert cost_change({"USD": "1"}, {"USD": "0", "CNY": "0"}) == {
        "currency": "USD", "delta": "-1", "percent": -100.0,
    }
    assert cost_change({"USD": "1", "CNY": "2"}, {"USD": "0"}) is None


@pytest.mark.parametrize("inherited_time", ["2026-11-01T00:00:00Z", "2026-11-01T08:00:00+08:00"])
def test_codex_fork_excludes_inherited_events_at_their_actual_time(inherited_time):
    from cap_eval.accounting.native_usage import codex_rollout

    events = [{"type": "session_meta", "timestamp": "2026-11-01T00:00:00.500Z",
               "payload": {"forked_from_id": "parent"}}]
    for when, name in [(inherited_time, "inherited"), ("2026-11-01T00:00:01Z", "child")]:
        events.append({"type": "token_usage_record", "timestamp": when,
                       "payload": {"response_id": name, "usage": {"input_tokens": 12, "output_tokens": 3}}})
    got = codex_rollout(events, {"model": "test"})
    assert [item["request_id"] for item in got.observations] == ["child"]


def test_deep_native_event_preserves_other_usage_evidence(tmp_path):
    from cap_eval.accounting.native_usage import read_events

    logfile = tmp_path / "events.jsonl"
    good = '{"type":"turn.completed"}'
    nested = '{"detail":' + '[' * 3000 + '0' + ']' * 3000 + '}'
    logfile.write_text(nested + "\n" + good + "\n", encoding="utf-8")
    assert read_events(logfile) == ([{"type": "turn.completed"}], True)
