import json

from cap_eval.metering import AnthropicUsage, UsageLedger
from cap_eval.report import summarize_usage


def event(name, data):
    return f"event: {name}\ndata: {json.dumps(data)}\n\n".encode()


def test_sse_merges_cumulative_output_and_cache():
    response = AnthropicUsage()
    stream = b"".join([
        event("message_start", {"type": "message_start", "message": {
            "id": "msg1", "model": "model", "usage": {
                "input_tokens": 15, "cache_read_input_tokens": 10,
                "cache_creation_input_tokens": 7, "output_tokens": 1,
            },
        }}),
        event("message_delta", {"type": "message_delta", "usage": {"output_tokens": 3}}),
        event("message_delta", {"type": "message_delta", "usage": {"output_tokens": 5}}),
        event("message_stop", {"type": "message_stop"}),
    ])
    for offset in range(0, len(stream), 7):
        response.feed(stream[offset:offset + 7])
    assert response.complete
    assert response.model == "model"
    assert response.counts == {"input_tokens": 32, "output_tokens": 5}
    assert response.input_usage == {
        "input_tokens": 15, "cache_read_input_tokens": 10, "cache_creation_input_tokens": 7,
    }


def test_ledger_keeps_failed_calls_and_deduplicates_completed_usage(tmp_path):
    ledger = UsageLedger(tmp_path / "usage.jsonl")
    for status in (200, 200):
        request = ledger.begin()
        response = AnthropicUsage()
        response.read_json(b'{"id":"same","model":"model","usage":{"input_tokens":4,"output_tokens":2}}')
        ledger.finish(request, status, response)
    failed = ledger.begin()
    ledger.finish(failed, 503, AnthropicUsage())
    snapshot = ledger.snapshot()
    assert {key: value for key, value in snapshot.items() if key != "observations"} == {
        "coverage": "partial",
        "source": "anthropic_gateway",
        "by_model": {"model": {"input_tokens": 4, "output_tokens": 2}},
        "requests": 3,
        "complete_requests": 2,
    }


def test_distinct_provider_requests_can_reuse_a_message_id(tmp_path):
    ledger = UsageLedger(tmp_path / "gateway.jsonl")
    for provider_id in ("call-1", "call-2", "call-2"):
        response = AnthropicUsage()
        response.read_json(b'{"id":"same","model":"model","usage":{"input_tokens":4,"output_tokens":2}}')
        ledger.finish(ledger.begin(), 200, response, provider_request_id=provider_id)
    assert ledger.snapshot()["by_model"]["model"]["input_tokens"] == 8
    assert len(ledger.snapshot()["observations"]) == 2


def test_missing_sse_end_keeps_observed_usage_but_marks_partial(tmp_path):
    ledger = UsageLedger(tmp_path / "usage.jsonl")
    response = AnthropicUsage()
    response.feed(event("message_start", {"type": "message_start", "message": {
        "id": "one", "model": "m", "usage": {"input_tokens": 9, "output_tokens": 1},
    }}))
    ledger.finish(ledger.begin(), 200, response)
    assert ledger.snapshot()["coverage"] == "partial"
    assert ledger.snapshot()["by_model"]["m"]["input_tokens"] == 9


def test_cache_measures_reported_input_even_when_output_is_incomplete(tmp_path):
    path = tmp_path / "usage.jsonl"
    ledger = UsageLedger(path)
    unreported = AnthropicUsage()
    unreported.read_json(b'{"id":"one","model":"m","usage":{"input_tokens":90,"output_tokens":2}}')
    ledger.finish(ledger.begin(), 200, unreported)

    response = AnthropicUsage()
    response.feed(event("message_start", {"type": "message_start", "message": {
        "id": "two", "model": "m", "usage": {
            "input_tokens": 2, "cache_read_input_tokens": 8, "cache_creation_input_tokens": 0,
        },
    }}))
    ledger.finish(ledger.begin(), 200, response)

    usage = ledger.snapshot()
    assert usage["coverage"] == "partial"
    assert usage["by_model"]["m"]["cache"] == {"measured_input_tokens": 10, "read_input_tokens": 8}
    first, second = map(json.loads, path.read_text(encoding="utf-8").splitlines())
    assert first["input_usage"] == {"input_tokens": 90}
    assert second["input_usage"]["cache_creation_input_tokens"] == 0
    assert summarize_usage([usage])["by_model"]["m"]["cache"] == {
        "measured_input_tokens": 10, "read_input_tokens": 8, "hit_rate_percent": 80.0,
    }
    assert usage["observations"][1]["output_tokens"] is None
    assert usage["observations"][1]["timestamp"].endswith("+00:00")


def test_gateway_retains_cache_write_lifetimes_and_request_id(tmp_path):
    ledger = UsageLedger(tmp_path / "requests.jsonl")
    response = AnthropicUsage()
    response.read_json(b"""{
        "id":"one", "model":"kimi-k3", "usage":{
            "input_tokens":10, "cache_creation_input_tokens":30, "cache_read_input_tokens":40,
            "output_tokens":50, "cache_creation":{"ephemeral_5m_input_tokens":20,"ephemeral_1h_input_tokens":10}
        }
    }""")
    ledger.finish(ledger.begin(), 200, response, provider_request_id="upstream-1")
    usage = ledger.snapshot()
    assert usage["coverage"] == "complete"
    first = usage["observations"][0]
    assert first["cache_write_by_ttl"] == {"5m": 20, "1h": 10}
    assert first["request_id"] == "upstream-1"
    assert first["scope"] == "request"


def test_report_cache_rates_are_weighted_by_input_tokens():
    measurements = [
        {"coverage": "complete", "by_model": {"m": {
            "input_tokens": total, "output_tokens": 10,
            "cache": {"measured_input_tokens": total, "read_input_tokens": read},
        }}} for total, read in ((100, 30), (50, 49))
    ]
    report = summarize_usage(measurements)
    assert report["observed_total_tokens"] == 170
    assert report["by_model"]["m"]["cache"] == {
        "measured_input_tokens": 150, "read_input_tokens": 79, "hit_rate_percent": 52.6667,
    }
