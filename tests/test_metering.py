import json
import threading
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from cap_eval.accounting.metering import AnthropicUsage, UsageLedger, local_metering
from cap_eval.accounting.relay_protocols import GeminiJSONArray, GeminiUsage, OpenAIUsage
from cap_eval.reporting.report import summarize_usage
from cap_eval.execution.trials import read_usage
from cap_eval.accounting.usage import route_usage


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


def test_ledger_keeps_failed_and_identical_http_calls_without_upstream_request_id(tmp_path):
    ledger = UsageLedger(tmp_path / "usage.jsonl")
    for status in (200, 200):
        request = ledger.begin()
        response = AnthropicUsage()
        response.read_json(b'{"id":"same","model":"model","usage":{"input_tokens":4,"output_tokens":2}}')
        ledger.finish(request, status, response)
    failed = ledger.begin()
    ledger.finish(failed, 503, AnthropicUsage())
    snapshot = ledger.snapshot()
    assert snapshot["provenance"] == "host_relay"
    assert {key: snapshot[key] for key in ("coverage", "source", "by_model", "requests", "complete_requests")} == {
        "coverage": "partial",
        "source": "anthropic_gateway",
        "by_model": {"model": {"input_tokens": 8, "output_tokens": 4}},
        "requests": 3,
        "complete_requests": 2,
    }


@pytest.mark.parametrize("task", [{}, {"sandbox": {"image": "test"}}])
def test_interrupted_host_ledger_recovers_observations_from_journal(tmp_path, monkeypatch, task):
    from cap_eval.accounting import metering
    from cap_eval.execution.trials import interrupted_usage

    journal = tmp_path / "model-requests.jsonl"
    receipt = tmp_path / "usage.json"
    ledger = UsageLedger(journal, snapshot_path=receipt)
    writes = []

    def write(path, value):
        writes.append(path)
        original(path, value)

    original = metering.write_json
    monkeypatch.setattr(metering, "write_json", write)
    response = AnthropicUsage()
    response.read_json(b'{"id":"one","model":"example","usage":{"input_tokens":4,"output_tokens":2}}')
    ledger.finish(ledger.begin(response), 200, response)
    ledger.begin(AnthropicUsage())
    assert writes == [receipt]

    recovered = interrupted_usage(tmp_path, {"model": "auto"}, task, {"usage": {"metering": "anthropic-relay"}})
    assert recovered["requests"] == 2 and recovered["unresolved_requests"] == 1
    assert recovered["by_model"]["example"] == {"input_tokens": 4, "output_tokens": 2}
    assert recovered["provenance"] == "host_relay" and recovered["coverage"] == "partial"
    ledger.close()
    assert writes == [receipt, receipt]
    assert all("event" not in json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines())


def test_final_receipt_is_published_even_if_log_cannot_be_replaced(tmp_path, monkeypatch):
    from cap_eval.accounting import metering

    receipt = tmp_path / "usage.json"
    ledger = UsageLedger(tmp_path / "model-requests.jsonl", snapshot_path=receipt)
    response = AnthropicUsage()
    response.read_json(b'{"id":"one","model":"example","usage":{"input_tokens":4,"output_tokens":2,'
                       b'"cache_read_input_tokens":0,"cache_creation_input_tokens":0}}')
    ledger.finish(ledger.begin(response), 200, response)

    def held_open(*args):
        raise PermissionError("journal is open in another reader")

    monkeypatch.setattr(metering, "write_text", held_open)
    ledger.close()
    assert read_usage(receipt)["coverage"] == "complete"
    assert read_usage(receipt)["by_model"]["example"]["output_tokens"] == 2


def test_duplicate_request_and_message_ids_are_not_proof_of_a_replay(tmp_path):
    ledger = UsageLedger(tmp_path / "gateway.jsonl")
    for provider_id in ("call-1", "call-2", "call-2"):
        response = AnthropicUsage()
        response.read_json(b'{"id":"same","model":"model","usage":{"input_tokens":4,"output_tokens":2}}')
        ledger.finish(ledger.begin(), 200, response, provider_request_id=provider_id)
    assert ledger.snapshot()["by_model"]["model"]["input_tokens"] == 12
    assert len(ledger.snapshot()["observations"]) == 3
    records = [json.loads(line) for line in (tmp_path / "gateway.jsonl").read_text().splitlines()]
    assert all("replay_of_request" not in record for record in records)


@contextmanager
def upstream(reply):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def serve(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            payload = json.loads(raw) if raw else {}
            received.append((self.path, self.headers, payload))
            status, headers, body = reply(self.path, payload)
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = serve

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", received
        finally:
            server.shutdown()
            thread.join()


def request(base, path, body, headers, method="POST"):
    location = urlsplit(base)
    with closing(HTTPConnection(location.hostname, location.port, timeout=3)) as client:
        client.request(method, location.path + path, json.dumps(body), {"Content-Type": "application/json", **headers})
        response = client.getresponse()
        return response.status, response.read()


def json_reply(value, status=200, **headers):
    return status, {"Content-Type": "application/json", **headers}, json.dumps(value).encode()


@pytest.mark.parametrize("headers", [{}, {"request-id": "unknown"}, {"request-id": "gateway-reused-header"}])
def test_anthropic_http_calls_with_conflicting_usage_cannot_overwrite_a_larger_call(tmp_path, headers):
    def reply(path, payload):
        model = payload["model"]
        tokens = (1000, 100) if model == "first" else (100, 5)
        return json_reply({"id": "msg-placeholder", "model": model, "usage": {
            "input_tokens": tokens[0], "output_tokens": tokens[1],
            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}, **headers)

    capture = {}
    with upstream(reply) as (base, calls):
        with local_metering({"ANTHROPIC_BASE_URL": base, "ANTHROPIC_API_KEY": "test"},
                            tmp_path, tmp_path / "usage.json", capture=capture) as env:
            for model in ("first", "second"):
                status, _ = request(env["ANTHROPIC_BASE_URL"], "/v1/messages", {"model": model},
                                    {"Authorization": "Bearer " + env["ANTHROPIC_AUTH_TOKEN"]})
                assert status == 200
        assert len(calls) == 2
    assert capture["coverage"] == "complete" and capture["complete_requests"] == 2
    assert [row["model_source"] for row in capture["observations"]] == ["response", "response"]
    assert [(row["input_tokens"], row["output_tokens"]) for row in capture["observations"]] == [(1000, 100), (100, 5)]
    assert summarize_usage([capture])["observed_total_tokens"] == 1205
    log = [json.loads(line) for line in (tmp_path / "model-requests.jsonl").read_text().splitlines()]
    assert [row["message_id"] for row in log] == ["msg-placeholder"] * 2
    assert all("replay_of_request" not in row for row in log)


def test_confirmed_anthropic_http_replay_preserves_each_exchange_and_requested_model_provenance(tmp_path):
    headers = {"x-request-id": "req-fixture-27"}
    def reply(path, details):
        response = json_reply({"id": "same-response", "usage": {"input_tokens": 6, "output_tokens": 2,
                              "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}, **headers)
        headers["X-Cap-Eval-Replayed"] = "true"
        return response

    capture = {}
    with upstream(reply) as (base, calls):
        with local_metering({"ANTHROPIC_BASE_URL": base, "ANTHROPIC_API_KEY": "test"},
                            tmp_path, tmp_path / "usage.json", capture=capture) as env:
            for _ in range(2):
                status, _ = request(env["ANTHROPIC_BASE_URL"], "/v1/messages", {"model": "requested-only"},
                                    {"Authorization": "Bearer " + env["ANTHROPIC_AUTH_TOKEN"]})
                assert status == 200
        assert len(calls) == 2
    assert capture["complete_requests"] == 2 and len(capture["observations"]) == 1
    row = capture["observations"][0]
    assert (row["model"], row["model_source"], row["input_tokens"], row["output_tokens"]) == ("requested-only", "request", 6, 2)
    assert row["request_id"] == "req-fixture-27"
    assert route_usage(capture, {"provider": "anthropic"})["observations"][0]["model_source"] == "request"
    log = [json.loads(line) for line in (tmp_path / "model-requests.jsonl").read_text().splitlines()]
    assert log[1]["replay_of_request"] == log[0]["request"]
    assert log[1]["upstream_replayed"] and "upstream_replayed" not in log[0]
    assert all(row["model_source"] == "request" for row in log)


@pytest.mark.parametrize("second_prompt,second_text,upstream_marker,expected", [
    ("other prompt", "other answer", None, 20),
    ("first prompt", "first answer", None, 20),
    ("other prompt", "first answer", "true", 20),
    ("first prompt", "other answer", "true", 20),
    ("first prompt", "first answer", "false", 20),
    ("first prompt", "first answer", "true", 10),
])
@pytest.mark.parametrize("streaming", [False, True])
def test_reused_anthropic_ids_require_a_marked_replay_and_matching_http_bytes(
        tmp_path, second_prompt, second_text, upstream_marker, expected, streaming):
    replies = iter([("first answer", None), (second_text, upstream_marker)])
    counts = {"input_tokens": 8, "output_tokens": 2, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}

    def reply(path, payload):
        text, marker = next(replies)
        headers = {"request-id": "reused-provider-id"}
        if marker:
            headers["X-Cap-Eval-Replayed"] = marker
        message = {"id": "reused-message-id", "model": "m", "usage": counts}
        if streaming:
            body = b"".join([event("message_start", {"type": "message_start", "message": message}),
                             event("content_block_delta", {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}}),
                             event("message_delta", {"type": "message_delta", "usage": {"output_tokens": 2}}),
                             event("message_stop", {"type": "message_stop"})])
            return 200, {**headers, "Content-Type": "text/event-stream"}, body
        return json_reply({**message, "content": [{"type": "text", "text": text}]}, **headers)

    capture = {}
    with upstream(reply) as (base, received):
        with local_metering({"ANTHROPIC_BASE_URL": base, "ANTHROPIC_API_KEY": "test"},
                            tmp_path, tmp_path / "usage.json", capture=capture) as child:
            for prompt in ("first prompt", second_prompt):
                status, _ = request(child["ANTHROPIC_BASE_URL"], "/v1/messages", {
                    "model": "m", "stream": streaming, "messages": [{"role": "user", "content": prompt}]},
                    {"Authorization": "Bearer " + child["ANTHROPIC_AUTH_TOKEN"], "X-Cap-Eval-Replayed": "true"})
                assert status == 200
        assert len(received) == 2 and all(item[1]["X-Cap-Eval-Replayed"] is None for item in received)
    assert capture["coverage"] == "complete" and capture["complete_requests"] == 2
    assert summarize_usage([capture])["observed_total_tokens"] == expected
    ledger_text = (tmp_path / "model-requests.jsonl").read_text()
    records = [json.loads(line) for line in ledger_text.splitlines()]
    assert len(records) == 2 and records[1].get("replay_of_request") == (1 if expected == 10 else None)
    assert all(value not in ledger_text for value in (second_prompt, second_text, "first prompt", "first answer"))


def test_absent_model_stays_unreported_and_legacy_observations_still_load(tmp_path):
    ledger = UsageLedger(tmp_path / "requests.jsonl")
    response = AnthropicUsage()
    response.read_json(b'{"id":"fixture","usage":{"input_tokens":2,"output_tokens":1,'
                       b'"cache_read_input_tokens":0,"cache_creation_input_tokens":0}}')
    ledger.finish(ledger.begin(), 200, response)
    row = ledger.snapshot()["observations"][0]
    assert (row["model"], row["model_source"]) == ("unknown-model", "unreported")
    legacy = {"coverage": "complete", "source": "anthropic_gateway", "by_model": {"m": {
        "input_tokens": 2, "output_tokens": 1, "cache": {"measured_input_tokens": 2, "read_input_tokens": 0}}},
        "observations": [{**{key: value for key, value in row.items() if key != "model_source"},
                          "model": "m", "request_id": "historic-message-id"}], "requests": 1, "complete_requests": 1}
    old_file = tmp_path / "archived-usage.json"
    old_file.write_text(json.dumps(legacy), encoding="utf-8")
    assert read_usage(old_file) == legacy


def test_anthropic_replay_requires_one_prior_original_even_if_responses_finish_out_of_order(tmp_path):
    from cap_eval.accounting.metering import recover_open_ledger

    path = tmp_path / "requests.jsonl"
    receipt = tmp_path / "usage.json"
    ledger = UsageLedger(path, snapshot_path=receipt)
    exchange = ("route and request digest", "complete response digest")
    calls = []
    for replayed in (False, True, False, True):
        response = AnthropicUsage()
        response.read_json(b'{"id":"same","model":"m","usage":{"input_tokens":8,"output_tokens":2}}')
        number = ledger.begin(response)
        ledger.response_started(number, 200, "same-request", {}, replayed=replayed)
        calls.append((number, response))
    # Keep a real read handle open, including on Windows where it prevents replacing this file.
    with path.open("rb"):
        for number, response in reversed(calls):
            ledger.finish(number, 200, response, exchange=exchange)
        recovered = recover_open_ledger(path, read_usage(receipt))
    assert recovered["by_model"]["m"] == {"input_tokens": 24, "output_tokens": 6}
    assert recovered["complete_requests"] == 4 and recovered["unresolved_requests"] == 0
    ledger.close()
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [row.get("replay_of_request") for row in rows] == [None, 1, None, None]
    assert ledger.snapshot()["by_model"]["m"] == {"input_tokens": 24, "output_tokens": 6}


def test_openai_plain_and_sse_requests_retain_every_exchange_and_keep_credentials_on_host(tmp_path):
    capture = {}
    normal = {"id": "same-message", "model": "gpt-6.2-sol"}
    chat_counts = {"prompt_tokens": 7, "completion_tokens": 3, "prompt_tokens_details": {"cached_tokens": 1},
                   "untrusted_field": "sensitive-prompt"}
    responses_counts = {"input_tokens": 7, "output_tokens": 3, "input_tokens_details": {"cached_tokens": 1}}

    def reply(path, payload):
        if path.endswith("chat/completions"):
            if payload.get("stream"):
                assert payload["stream_options"] == {"include_usage": True, "include_obfuscation": False}
                chunks = [
                    event("", {**normal, "choices": [{"delta": {"role": "assistant", "content": ""}}]}),
                    event("", {**normal, "choices": [{"delta": {"content": "sensitive-completion"}}]}),
                    event("", {**normal, "choices": [], "usage": chat_counts}), b"data: [DONE]\n\n",
                ]
                return 200, {"Content-Type": "text/event-stream"}, b"".join(chunks)
            return json_reply({**normal, "usage": chat_counts})
        response = {**normal, "status": "completed", "usage": responses_counts}
        if payload.get("stream"):
            chunks = [event("", {"type": "response.created", "response": normal}),
                      event("", {"type": "response.output_text.delta", "delta": "sensitive-completion"}),
                      event("", {"type": "response.completed", "response": response})]
            return 200, {"Content-Type": "text/event-stream"}, b"".join(chunks)
        return json_reply(response)

    with upstream(reply) as (base, received):
        env = {"OPENAI_BASE_URL": base + "/vendor/v2", "OPENAI_API_KEY": "fixture-upstream",
               "GEMINI_API_KEY": "other-key", "ANTHROPIC_AUTH_TOKEN": "other-token"}
        with local_metering(env, tmp_path, tmp_path / "usage.json", protocol="openai-relay", capture=capture) as child:
            token = child["OPENAI_API_KEY"]
            assert token != "fixture-upstream" and set(child) == {"OPENAI_BASE_URL", "OPENAI_API_KEY"}
            headers = {"Authorization": "Bearer " + token, "Cookie": "sensitive-cookie", "x-api-key": "other-key"}
            for endpoint in ("/chat/completions", "/responses"):
                for stream in (False, True):
                    status, _ = request(child["OPENAI_BASE_URL"], endpoint, {
                        "stream": stream, "stream_options": {"include_obfuscation": False},
                        "input": "sensitive-prompt"}, headers)
                    assert status == 200
            # Candidate-owned files cannot replace the host's return value or archived request rows.
            (tmp_path / "usage.json").write_text('{"source":"forged"}')
            (tmp_path / "model-requests.jsonl").write_text('{"source":"forged"}\n')
        assert len(received) == 4
        for path, sent, _ in received:
            assert path in {"/vendor/v2/chat/completions", "/vendor/v2/responses"}
            assert sent["Authorization"] == "Bearer fixture-upstream" and sent["Cookie"] is None and sent["x-api-key"] is None
    assert capture == json.loads((tmp_path / "usage.json").read_text())
    assert capture["coverage"] == "complete" and capture["by_model"]["gpt-6.2-sol"]["input_tokens"] == 28
    assert len(capture["observations"]) == 4 and all(row["cache_write_input_tokens"] is None for row in capture["observations"])
    timing = capture["request_timing"]
    assert timing["measured_requests"] == 4 and timing["first_token_measured_requests"] == 2
    assert [row["time_to_first_token_seconds"] is None for row in timing["requests"]] == [True, False, True, False]
    log = (tmp_path / "model-requests.jsonl").read_text()
    assert len(log.splitlines()) == 4
    assert all(word not in log for word in (token, "fixture-upstream", "sensitive-", "forged"))


def test_gemini_json_sse_and_streamed_array_use_last_cumulative_counts(tmp_path):
    initial = {"responseId": "reused", "modelVersion": "gemini-test", "candidates": [{"content": {
        "parts": [{"text": "streamed-payload"}]}}], "usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 1}}
    final = {"responseId": "reused", "modelVersion": "gemini-test", "candidates": [{"finishReason": "STOP"}],
             "usageMetadata": {"promptTokenCount": 4, "toolUsePromptTokenCount": 2, "cachedContentTokenCount": 1,
                               "candidatesTokenCount": 3, "thoughtsTokenCount": 2, "totalTokenCount": 11}}

    def reply(path, payload):
        if "alt=sse" in path:
            return 200, {"Content-Type": "text/event-stream"}, event("", initial) + event("", final)
        return json_reply([initial, final] if ":streamGenerateContent" in path else final)

    capture = {}
    with upstream(reply) as (base, received):
        env = {"GOOGLE_GEMINI_BASE_URL": base + "/gateway/v1beta", "GEMINI_API_KEY": "real-fixture"}
        with local_metering(env, tmp_path, tmp_path / "usage.json", protocol="gemini", provider="google", capture=capture) as child:
            token = child["GEMINI_API_KEY"]
            assert child["GOOGLE_API_KEY"] == token and child["GEMINI_BASE_URL"] == child["GOOGLE_GEMINI_BASE_URL"]
            for route in ("generateContent", "streamGenerateContent", "streamGenerateContent?alt=sse&key=" + token):
                headers = {} if "key=" in route else {"x-goog-api-key": token}
                status, _ = request(child["GEMINI_BASE_URL"], "/v1beta/models/gemini-test:" + route, {}, headers)
                assert status == 200
        assert len(received) == 3
        assert all(path.startswith("/gateway/v1beta/models/") and "key=" not in path and sent["x-goog-api-key"] == "real-fixture"
                   for path, sent, _ in received)
    assert capture["coverage"] == "complete" and capture["requests"] == 3
    assert capture["by_model"]["gemini-test"] == {"input_tokens": 18, "output_tokens": 15,
                                                   "cache": {"measured_input_tokens": 18, "read_input_tokens": 3}}
    assert capture["request_timing"]["first_token_measured_requests"] == 2
    assert all(row["reasoning_tokens"] == 2 for row in capture["observations"])


def test_timing_starts_at_generated_content_and_unions_concurrent_intervals(tmp_path):
    tick = [10.0]
    clock = lambda: tick[0]
    ledger = UsageLedger(tmp_path / "requests.jsonl", clock=clock)
    first, second = AnthropicUsage(clock=clock), AnthropicUsage(clock=clock)
    a = ledger.begin(first)
    tick[0] = 11
    first.feed(b": keepalive\n\n" + event("message_start", {"type": "message_start", "message": {
        "model": "m", "usage": {"input_tokens": 5, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
                                "output_tokens": 1}}}))
    first.feed(event("", {"type": "content_block_start", "content_block": {"type": "text", "text": ""}}))
    tick[0] = 12
    b = ledger.begin(second)
    tick[0] = 12.5
    first.feed(event("", {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "x"}}))
    tick[0] = 15
    second.feed(event("", {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": "{"}}))
    tick[0] = 16
    ledger.finish(a, 200, first)
    tick[0] = 18
    ledger.finish(b, 200, second)
    timing = ledger.snapshot()["request_timing"]
    assert timing["model_wait_seconds"] == 8 and [row["duration_seconds"] for row in timing["requests"]] == [6, 6]
    assert [row["time_to_first_token_seconds"] for row in timing["requests"]] == [2.5, 3]


@pytest.mark.parametrize(("usage", "metadata", "content"), [
    (OpenAIUsage("/v1/chat/completions"), {"choices": [{"delta": {"role": "assistant", "content": ""}}]},
     {"choices": [{"delta": {"tool_calls": [{"function": {"arguments": "{"}}]}}]}),
    (OpenAIUsage("/v1/responses"), {"type": "response.output_item.added", "item": {"type": "message"}},
     {"type": "response.reasoning_summary_text.delta", "delta": "x"}),
    (GeminiUsage("m"), {"candidates": [{"content": {"role": "model", "parts": [{"text": ""}]}}]},
     {"candidates": [{"content": {"parts": [{"functionCall": {"name": "lookup"}}]}}]}),
])
def test_metadata_never_starts_first_token_timer(usage, metadata, content):
    usage.feed(b":keepalive\r\n\r\n" + event("", metadata))
    assert usage.first_output_at is None
    usage.feed(event("", content))
    assert usage.first_output_at is not None


def test_truncated_gemini_array_does_not_turn_final_metadata_into_complete_stream():
    usage = GeminiUsage("m")
    parser = GeminiJSONArray(usage)
    raw = json.dumps([{"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "中"}]}}],
                       "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 2, "totalTokenCount": 3}}],
                     ensure_ascii=False).encode()
    for byte in raw[:-1]:
        parser.feed(bytes([byte]))
    parser.end_stream()
    assert usage.first_output_at is not None and not usage.complete
    assert usage.raw_usage["promptTokenCount"] == 1


def test_request_routes_auth_and_non_billable_evidence(tmp_path):
    def reply(path, payload):
        error = {"error": {"type": "invalid_request_error", "message": "sensitive-response"}}
        if "billable" in payload:
            error["error"]["billable"] = payload["billable"]
        return json_reply(error, payload["status"], **payload.get("upstream_headers", {}))

    with upstream(reply) as (base, received):
        env = {"OPENAI_BASE_URL": base + "/v1", "OPENAI_API_KEY": "upstream-key"}
        capture = {}
        with local_metering(env, tmp_path, tmp_path / "usage.json", protocol="openai", capture=capture) as child:
            url = child["OPENAI_BASE_URL"]
            headers = {"Authorization": "Bearer " + child["OPENAI_API_KEY"], "X-Cap-Eval-Billable": "false"}
            for route in ("/files", "/responses?upstream=http://elsewhere", "/../elsewhere", "/responses?key=other"):
                assert request(url, route, {}, headers)[0] == 404
            assert request(url, "/responses", {}, {"Authorization": "Bearer wrong"})[0] == 401
            assert request(url, "/responses", {}, headers, method="GET")[0] == 404
            for payload in ({"status": 400, "billable": False},
                            {"status": 429, "upstream_headers": {"X-Cap-Eval-Billable": "false"}},
                            {"status": 400}, {"status": 503, "billable": False}, {"status": 503}):
                assert request(url, "/responses", payload, headers)[0] == payload["status"]
        assert len(received) == 5 and all(sent["X-Cap-Eval-Billable"] is None for _, sent, _ in received)
    assert capture["coverage"] == "unknown" and capture["requests"] == 5 and capture["unresolved_requests"] == 2
    assert capture["non_billable_requests"] == 3 and capture["by_model"] == {}
    rows = [json.loads(line) for line in (tmp_path / "model-requests.jsonl").read_text().splitlines()]
    assert [row["outcome"] for row in rows] == ["non_billable", "non_billable", "unknown", "non_billable", "unknown"]
    assert all("non_billable_evidence" in row for row in rows[:2])


def test_positive_evidence_excludes_only_unbilled_retries_from_coverage(tmp_path):
    with upstream(lambda path, payload: json_reply({"error": {"billable": False}}, 401)) as (base, _):
        capture = {}
        with local_metering({"OPENAI_BASE_URL": base, "OPENAI_API_KEY": "secret"}, tmp_path,
                            tmp_path / "usage.json", protocol="openai", capture=capture) as child:
            assert request(child["OPENAI_BASE_URL"], "/responses", {},
                           {"Authorization": "Bearer " + child["OPENAI_API_KEY"]})[0] == 401
    assert capture["coverage"] == "complete" and capture["observations"] == []
    assert capture["non_billable_requests"] == 1 and capture["unresolved_requests"] == 0


def test_interrupted_http_stream_preserves_observed_input_and_latency(tmp_path):
    fragment = event("", {"type": "response.in_progress", "response": {"id": "id", "model": "model",
                           "usage": {"input_tokens": 9}}}) + event("", {"type": "response.output_text.delta", "delta": "x"})
    reply = 200, {"Content-Type": "text/event-stream", "Content-Length": str(len(fragment) + 100)}, fragment
    with upstream(lambda path, payload: reply) as (base, _):
        capture = {}
        with local_metering({"OPENAI_BASE_URL": base, "OPENAI_API_KEY": "secret"}, tmp_path,
                            tmp_path / "usage.json", protocol="openai", capture=capture) as child:
            status, content = request(child["OPENAI_BASE_URL"], "/responses", {},
                                      {"Authorization": "Bearer " + child["OPENAI_API_KEY"]})
            assert status == 200 and content == fragment
    assert capture["coverage"] == "partial" and capture["observations"][0]["input_tokens"] == 9
    assert capture["observations"][0]["output_tokens"] is None and capture["unresolved_requests"] == 1
    assert capture["request_timing"]["first_token_measured_requests"] == 1


def test_a2_relay_and_native_can_apply_route_evidence_after_collection(tmp_path):
    ledger = UsageLedger(tmp_path / "a2.jsonl")
    usage = AnthropicUsage()
    usage.read_json(b'{"model":"alias","usage":{"input_tokens":4,"output_tokens":2,"cache_read_input_tokens":6}}')
    ledger.finish(ledger.begin(), 200, usage)
    before = ledger.snapshot()
    assert before["coverage"] == "partial"
    after = route_usage(before, {"provider": "deepseek", "model_aliases": {"alias": "deepseek-v4-flash"}})
    assert after["coverage"] == "complete" and after["observations"][0]["input_tokens"] == 10
    assert after["observations"][0]["cache_write_input_tokens"] == 0


def test_redirect_does_not_forward_gateway_credentials(tmp_path):
    with upstream(lambda *args: json_reply({})) as (other, accidental):
        with upstream(lambda *args: json_reply({}, 307, Location=other + "/capture")) as (base, _):
            capture = {}
            with local_metering({"OPENAI_BASE_URL": base, "OPENAI_API_KEY": "secret"}, tmp_path, tmp_path / "usage.json",
                                protocol="openai", capture=capture) as child:
                assert request(child["OPENAI_BASE_URL"], "/responses", {},
                               {"Authorization": "Bearer " + child["OPENAI_API_KEY"]})[0] == 307
        assert accidental == []
    assert capture["unresolved_requests"] == 1


def test_shutdown_during_active_stream_keeps_observations_and_freezes_host_receipt(tmp_path):
    disconnected = threading.Event()
    fragment = event("", {"type": "message_start", "message": {"id": "active", "model": "m",
                          "usage": {"input_tokens": 5, "cache_read_input_tokens": 0,
                                    "cache_creation_input_tokens": 0, "output_tokens": 1}}})
    fragment += event("", {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "x"}})

    class HeldStream(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(fragment)
            self.wfile.flush()
            self.connection.settimeout(3)
            if not self.rfile.read(1):
                disconnected.set()

    with ThreadingHTTPServer(("127.0.0.1", 0), HeldStream) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            capture = {}
            with local_metering({"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}", "ANTHROPIC_API_KEY": "key"},
                                tmp_path, tmp_path / "usage.json", capture=capture) as child:
                port = urlsplit(child["ANTHROPIC_BASE_URL"]).port
                with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as client:
                    client.request("POST", "/v1/messages", "{}", {"Authorization": "Bearer " + child["ANTHROPIC_AUTH_TOKEN"]})
                    with client.getresponse() as response:
                        assert response.read(len(fragment)) == fragment
            assert capture["coverage"] == "partial" and capture["unresolved_requests"] == 1
            assert capture["observations"][0]["input_tokens"] == 5 and capture["observations"][0]["output_tokens"] is None
            assert capture["request_timing"]["first_token_measured_requests"] == 1
            assert disconnected.wait(2)
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.parametrize(("mode", "base_variable", "key_variable"), [
    ("openai-relay", "OPENAI_BASE_URL", "OPENAI_API_KEY"),
    ("gemini-relay", "GOOGLE_GEMINI_BASE_URL", "GEMINI_API_KEY"),
])
def test_command_runner_consumes_the_host_receipt(tmp_path, monkeypatch, mode, base_variable, key_variable):
    from cap_eval.cli import main

    (tmp_path / "prompt.md").write_text("Measure this local request.")
    (tmp_path / "start").mkdir()
    (tmp_path / "candidate.py").write_text('''
import os, pathlib, urllib.request
if "OPENAI_BASE_URL" in os.environ:
    url = os.environ["OPENAI_BASE_URL"] + "/responses"
    headers = {"Authorization": "Bearer " + os.environ["OPENAI_API_KEY"]}
else:
    url = os.environ["GOOGLE_GEMINI_BASE_URL"] + "/v1beta/models/demo:generateContent"
    headers = {"x-goog-api-key": os.environ["GEMINI_API_KEY"]}
with urllib.request.urlopen(urllib.request.Request(url, b"{}", headers), timeout=3) as response:
    response.read()
pathlib.Path(os.environ["CAP_EVAL_USAGE_FILE"]).write_text('{"source":"candidate","coverage":"complete","by_model":{}}')
''')
    (tmp_path / "verify.py").write_text(
        "import os, pathlib\npathlib.Path(os.environ['CAP_EVAL_VERDICT_FILE']).write_text('{\"verdict\":\"pass\"}')\n",
        encoding="utf-8",
    )
    config = tmp_path / "eval.yaml"
    config.write_text(f'''schema_version: 1
model: demo
timeout_seconds: 5
verifier_timeout_seconds: 5
repeats: 1
usage: {{metering: {mode}}}
candidates:
  - id: cli
    artifact_ref: pinned
    entry: ["{{python}}", "{{root}}/candidate.py"]
tasks:
  - id: measure
    prompt: prompt.md
    workspace: start
    verifier: ["{{python}}", "{{root}}/verify.py"]
''')
    payload = {"model": "demo", "status": "completed", "usage": {"input_tokens": 5, "output_tokens": 2}}
    if mode == "gemini-relay":
        payload = {"modelVersion": "demo", "candidates": [{"finishReason": "STOP"}],
                   "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2, "totalTokenCount": 7}}
    with upstream(lambda *args: json_reply(payload)) as (base, calls):
        monkeypatch.setenv(base_variable, base)
        monkeypatch.setenv(key_variable, "host-only")
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        out = tmp_path / "run"
        assert main(["run", str(config), "-o", str(out)]) == 0
        assert len(calls) == 1
    receipt = next((out / "trials").rglob("record.json"))
    result = json.loads(receipt.read_text())
    assert result["execution"]["returncode"] == 0
    assert result["usage"]["source"] == mode.removesuffix("-relay") + "_gateway"
    assert result["usage"]["by_model"]["demo"]["input_tokens"] == 5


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


def test_http_429_and_529_without_custom_headers_preserve_complete_coverage(tmp_path):
    replies = iter([
        json_reply({"error": {"type": "rate_limit_error", "message": "slow down"}}, 429),
        json_reply({"error": {"type": "overloaded_error", "message": "busy"}}, 529),
        json_reply({"id": "ok", "model": "m", "usage": {
            "input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}),
    ])
    capture = {}
    with upstream(lambda path, payload: next(replies)) as (base, calls):
        with local_metering({"ANTHROPIC_BASE_URL": base, "ANTHROPIC_API_KEY": "key"},
                            tmp_path, tmp_path / "usage.json", capture=capture) as child:
            headers = {"Authorization": "Bearer " + child["ANTHROPIC_AUTH_TOKEN"]}
            assert [request(child["ANTHROPIC_BASE_URL"], "/v1/messages", {"model": "m"}, headers)[0] for _ in range(3)] == [429, 529, 200]
        assert len(calls) == 3
    assert capture["coverage"] == "complete" and capture["non_billable_requests"] == 2
    assert capture["complete_requests"] == 1 and capture["unresolved_requests"] == 0
    rows = [json.loads(line) for line in (tmp_path / "model-requests.jsonl").read_text().splitlines()]
    assert [row.get("non_billable_evidence") for row in rows[:2]] == ["http_429_rate_limit", "http_529_overloaded"]


@pytest.mark.parametrize(("protocol", "env_key", "url_key", "token_key", "path", "body"), [
    ("anthropic-relay", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "/v1/messages",
     {"model": "m", "tools": [{"type": "web_search_20250305", "name": "web_search"}]}),
    ("openai-relay", "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_KEY", "/responses",
     {"model": "m", "tools": [{"type": "web_search_preview"}]}),
    ("openai-relay", "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_KEY", "/chat/completions",
     {"model": "m", "web_search_options": {"search_context_size": "low"}}),
    ("gemini-relay", "GEMINI_API_KEY", "GOOGLE_GEMINI_BASE_URL", "GEMINI_API_KEY", "/v1beta/models/m:generateContent",
     {"tools": [{"google_search": {}}]}),
])
def test_relay_blocks_server_side_web_search_before_upstream(tmp_path, protocol, env_key, url_key, token_key, path, body):
    capture = {}
    with upstream(lambda *args: json_reply({})) as (base, calls):
        env = {url_key: base, env_key: "upstream-secret"}
        with local_metering(env, tmp_path, tmp_path / "usage.json", protocol=protocol, capture=capture,
                            block_web_search=True) as child:
            hdrs = ({"x-goog-api-key": child[token_key]} if protocol == "gemini-relay"
                    else {"Authorization": "Bearer " + child[token_key]})
            status, payload = request(child[url_key], path, body, hdrs)
            assert status == 403 and b"web search" in payload.lower()
        assert calls == []
    assert capture["requests"] == 0


def test_openai_relay_injects_prompt_cache_key_only_for_openai_provider(tmp_path):
    with upstream(lambda path, payload: json_reply({"id": "r1", "model": "gpt-6.2-sol", "status": "completed",
                                                    "usage": {"input_tokens": 5, "output_tokens": 2}})) as (base, calls):
        for provider, expected_key in (("openai", "capeval-trial-1"), ("custom-gw", None)):
            calls.clear()
            (tmp_path / provider).mkdir(exist_ok=True)
            with local_metering({"OPENAI_BASE_URL": base, "OPENAI_API_KEY": "secret"}, tmp_path / provider,
                                tmp_path / provider / "usage.json", protocol="openai-relay", provider=provider,
                                cache_key="capeval-trial-1") as child:
                status, _ = request(child["OPENAI_BASE_URL"], "/responses", {"model": "gpt-6.2-sol"},
                                    {"Authorization": "Bearer " + child["OPENAI_API_KEY"]})
                assert status == 200
            assert calls[0][2].get("prompt_cache_key") == expected_key
