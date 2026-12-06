"""Loopback generation relays and the per-trial, host-owned request ledger."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import socket
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException, HTTPSConnection, IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import HTTPHandler, HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from .relay_protocols import AnthropicUsage, GeminiJSONArray, GeminiUsage, OpenAIUsage, label
from ..storage import EvalError, json_digest, now, write_json, write_text
from .usage import RELAY_MODES, count, mapping, usage_result, validate_observation


LOGGER = logging.getLogger(__name__)


def _protocol(value):
    name = value.removesuffix("-relay")
    if name + "-relay" not in RELAY_MODES:
        raise EvalError(f"Unsupported metering protocol: {value}")
    return name


def _union_seconds(intervals):
    """Elapsed wall time for which at least one model request was in flight."""
    total = 0.0
    end = None
    for left, right in sorted(intervals):
        total += max(0.0, right - (left if end is None else max(left, end)))
        end = right if end is None else max(right, end)
    return round(total, 6) if end is not None else None


def _ledger_receipt(source, records, started, route, *, model_wait=None, closed=True):
    rows = [record["observation"] for record in records if "observation" in record and "replay_of_request" not in record]
    measured = sum(row["complete"] for row in records)
    rejected = sum(row["outcome"] == "non_billable" for row in records)
    result = usage_result(source, rows, complete=closed and started == measured + rejected)
    if route:
        result["route_sha256"] = route
    if closed and rejected and rejected == started:
        result["coverage"] = "complete"
    elif result["coverage"] == "unknown" and any(row["outcome"] == "partial" for row in records):
        result["coverage"] = "partial"
    fields = ("request", "outcome", "http_status", "non_billable_evidence", "duration_seconds", "time_to_first_token_seconds")
    timings = [{key: row[key] for key in fields if key in row} for row in records]
    return {
        **result, "provenance": "host_relay", "requests": started,
        "complete_requests": measured, "non_billable_requests": rejected,
        "unresolved_requests": started - measured - rejected,
        "request_timing": {"model_wait_seconds": model_wait, "measured_requests": len(records),
                           "first_token_measured_requests": sum(row.get("time_to_first_token_seconds") is not None for row in timings),
                           "requests": timings},
    }


def journal_rows(value):
    if not isinstance(value, dict):
        return ()
    if value.get("event") == "reconcile":
        rows = value.get("records")
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else ()
    return (value,)


def recover_open_ledger(path: Path, receipt: dict):
    """Read the append-only request journal for an unfinished host ledger."""
    if receipt.get("relay_in_progress") is not True or receipt.get("provenance") != "host_relay":
        return receipt
    started = count(receipt.get("requests")) or 0
    records = {}
    try:
        with path.open(encoding="utf-8") as journal:
            for line in journal:
                try:
                    rows = journal_rows(json.loads(line))
                except (TypeError, ValueError, RecursionError):
                    continue
                for row in rows:
                    number = count(row.get("request"))
                    if not number:
                        continue
                    if row.get("event") == "begin":
                        started = max(started, number)
                        continue
                    if type(row.get("complete")) is not bool:
                        continue
                    if row.get("outcome") not in ("measured", "non_billable", "partial", "unknown"):
                        continue
                    if "observation" in row:
                        try:
                            validate_observation(row["observation"])
                        except (EvalError, TypeError, ValueError):
                            continue
                    records[number] = row
                    started = max(started, number)
    except (OSError, UnicodeError):
        pass
    return _ledger_receipt(receipt["source"], [records[key] for key in sorted(records)], started,
                           receipt.get("route_sha256"), closed=False)


class UsageLedger:
    def __init__(self, path: Path, *, snapshot_path: Path | None = None, protocol="anthropic",
                 provider=None, model_aliases=None, clock=None, route_sha256=None):
        self.path = path
        self.snapshot_path = snapshot_path
        self.protocol = _protocol(protocol)
        self.settings = {"provider": provider, "model_aliases": model_aliases or {}}
        self.clock = clock or time.monotonic
        self.route_sha256 = route_sha256
        self._lock = threading.RLock()
        self._started = 0
        self._pending = {}
        self._records = {}
        self._exchanges = {}
        self._intervals = []
        self._closed = False

    def begin(self, usage=None) -> int:
        with self._lock:
            if self._closed:
                raise EvalError("The trial relay is closed")
            self._started += 1
            if self.snapshot_path is not None and self._started == 1:
                # Publish one marker. Interrupted runs recover counts from the journal.
                write_json(self.snapshot_path, {
                    **usage_result(f"{self.protocol}_gateway", [], complete=False),
                    "provenance": "host_relay", "requests": 1, "relay_in_progress": True,
                    "route_sha256": self.route_sha256,
                })
            if self.snapshot_path is not None:
                self._append_log({"event": "begin", "request": self._started})
            self._pending[self._started] = {"timestamp": now(), "start": self.clock(), "usage": usage}
            return self._started

    def response_started(self, request, status, provider_id, headers, *, replayed=None):
        with self._lock:
            if request in self._pending:
                self._pending[request].update(status=status, provider_request_id=provider_id, headers=headers,
                                              upstream_replayed=replayed)

    def observe(self, request, consume, *args):
        # Teardown may snapshot a half-read stream on another thread.
        with self._lock:
            if request in self._pending:
                consume(*args)

    def finish(self, request: int, status: int | None, usage, *, provider_request_id: str | None = None,
               headers=None, rejection_evidence=None, interrupted=False, ended_at=None, exchange=None):
        end = self.clock() if ended_at is None else ended_at
        with self._lock:
            if self._closed:
                return
            pending = self._pending.pop(request)
            timestamp, start = pending["timestamp"], pending["start"]
            provider_request_id = provider_request_id or pending.get("provider_request_id")
            usable_id = provider_request_id.strip() if provider_request_id else ""
            if usable_id.casefold() in ("", "-", "0", "none", "null", "unknown", "n/a"):
                usable_id = None
            headers = headers or pending.get("headers", {})
            successful = status == 200
            evidence = rejection_evidence if status is not None and 400 <= status < 600 and not interrupted else None
            row = None
            if successful and usage.raw_usage:
                model_source = "request" if usage.model_from_request else "response"
                if not usage.model:
                    usage.model, model_source = "unknown-model", "unreported"
                try:
                    request_id = usable_id or (usage.message_id if self.protocol != "anthropic" else None)
                    row = usage.sample(self.settings, headers, timestamp=timestamp,
                                       provider=self.settings["provider"], request_id=request_id,
                                       model_source=model_source)
                    validate_observation(row)
                except EvalError:
                    usage.invalid = True
                    row = None
            complete = successful and row is not None and usage.complete and not interrupted
            outcome = "measured" if complete else ("non_billable" if evidence else ("partial" if successful else "unknown"))
            first = usage.first_output_at
            record = {
                "request": request, "http_status": status, "timestamp": timestamp, "message_id": usage.message_id,
                "model": usage.model, "complete": complete, "outcome": outcome,
                "duration_seconds": round(max(0, end - start), 6),
                "time_to_first_token_seconds": round(first - start, 6) if first is not None and start <= first <= end else None,
            }
            self._intervals.append((start, end))
            if provider_request_id:
                record["provider_request_id"] = provider_request_id
            if evidence:
                record["non_billable_evidence"] = evidence
            if isinstance(usage, AnthropicUsage):
                record.update(usage.counts)
                if usage.input_usage:
                    record["input_usage"] = usage.input_usage
            revised = []
            if row is not None:
                record["observation"] = row
                record["model_source"] = row["model_source"]
                record.setdefault("input_tokens", row["input_tokens"])
                record.setdefault("output_tokens", row["output_tokens"])
                replayed = pending.get("upstream_replayed")
                if self.protocol == "anthropic" and complete and usable_id and exchange and replayed is not None:
                    if replayed:
                        record["upstream_replayed"] = True
                    revised = self._match_replay((usable_id, *exchange, json_digest(headers)), record)
            self._records[request] = record
            # One journal entry keeps the correction and its triggering request together.
            self._append_log({"event": "reconcile", "records": [*revised, record]} if revised else record)

    def _match_replay(self, identity, record):
        # Identical, unmarked HTTP exchanges can be separate billable calls. A marked replay
        # needs exactly one earlier matching original, even when HTTP handlers finish out of order.
        group = self._exchanges.setdefault(identity, [])
        group.append(record)
        original_count, revised = 0, []
        original = None
        for item in sorted(group, key=lambda row: row["request"]):
            previous = item.get("replay_of_request")
            if not item.get("upstream_replayed"):
                original = item["request"]
                original_count += 1
            elif original_count == 1:
                item["replay_of_request"] = original
            else:
                item.pop("replay_of_request", None)
            if item is not record and previous != item.get("replay_of_request"):
                revised.append(item)
        return revised

    def _append_log(self, record):
        with self.path.open("a", encoding="utf-8") as log:
            log.write(json.dumps(record) + "\n")

    def _rewrite_log(self):
        rows = [self._records[key] for key in sorted(self._records)]
        write_text(self.path, "".join(json.dumps(row) + "\n" for row in rows))

    def _persist_snapshot(self):
        if self.snapshot_path is not None:
            write_json(self.snapshot_path, self._snapshot())

    def _snapshot(self):
        records = [self._records[key] for key in sorted(self._records)]
        return _ledger_receipt(f"{self.protocol}_gateway", records, self._started, self.route_sha256,
                               model_wait=_union_seconds(self._intervals))

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot()

    def close(self):
        """Freeze the host receipt even when an upstream is still processing an abandoned request."""
        with self._lock:
            if self._closed:
                return
            for request, pending in list(self._pending.items()):
                self.finish(request, pending.get("status"), pending["usage"] or AnthropicUsage(),
                            headers=pending.get("headers"), provider_request_id=pending.get("provider_request_id"),
                            interrupted=True)
            self._closed = True
            # Publish the receipt even if a log reader prevents replacing the journal on Windows.
            self._persist_snapshot()
            try:
                self._rewrite_log()
            except OSError as error:
                LOGGER.warning("Could not replace the model request journal: %s", error)


_MODEL_ENV = {
    "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_KEY",
    "GOOGLE_GEMINI_BASE_URL", "GEMINI_BASE_URL", "GEMINI_API_KEY", "GOOGLE_API_KEY",
}


def gateway_credentials(env: Mapping[str, str]) -> tuple[str, tuple[str, str]]:
    base = env.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
    if bearer := env.get("ANTHROPIC_AUTH_TOKEN"):
        return base, ("Authorization", f"Bearer {bearer}")
    if key := env.get("ANTHROPIC_API_KEY"):
        return base, ("X-Api-Key", key)
    raise EvalError("No local Anthropic-compatible gateway credential is configured")


def gateway_url(base_url):
    message = "The model gateway must be an HTTP(S) base URL without credentials, query or fragment."
    try:
        if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in base_url):
            raise ValueError(message)
        parsed = urlsplit(base_url)
        port = parsed.port
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or port == 0
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or "\\" in base_url or "?" in base_url or "#" in base_url):
            raise ValueError(message)
        return parsed
    except ValueError as exc:
        raise EvalError(message) from exc


def _gateway(env, protocol, provider):
    base, auth = _gateway_credentials(env, protocol, provider)
    gateway_url(base)
    return base, auth


def _gateway_credentials(env, protocol, provider):
    if protocol == "anthropic":
        if provider not in (None, "anthropic") and not env.get("ANTHROPIC_BASE_URL"):
            raise EvalError("Set ANTHROPIC_BASE_URL to the configured provider before starting the relay")
        return gateway_credentials(env)
    if protocol == "openai":
        if provider not in (None, "openai") and not env.get("OPENAI_BASE_URL"):
            raise EvalError("Set OPENAI_BASE_URL to the configured provider before starting the relay")
        if key := env.get("OPENAI_API_KEY"):
            return env.get("OPENAI_BASE_URL", "https://api.openai.com/v1"), ("Authorization", f"Bearer {key}")
        raise EvalError("No local OpenAI-compatible gateway credential is configured")
    base = env.get("GOOGLE_GEMINI_BASE_URL") or env.get("GEMINI_BASE_URL")
    if not base and provider not in (None, "google", "gemini"):
        raise EvalError("Set GOOGLE_GEMINI_BASE_URL to the configured provider before starting the relay")
    if key := env.get("GOOGLE_API_KEY") or env.get("GEMINI_API_KEY"):
        return base or "https://generativelanguage.googleapis.com", ("x-goog-api-key", key)
    raise EvalError("No local Gemini Developer API credential is configured")


@contextmanager
def local_metering(env: dict, directory: Path, usage_path: Path, *, protocol="anthropic", provider=None,
                   model_aliases=None, capture: dict | None = None, block_web_search: bool = False,
                   cache_key: str | None = None) -> Iterator[dict]:
    """Yield SDK environment overrides, optionally returning the host's final snapshot in capture."""
    protocol = _protocol(protocol)
    base, auth = _gateway(env, protocol, provider)
    official = {"api.openai.com": "openai", "api.anthropic.com": "anthropic", "generativelanguage.googleapis.com": "google"}
    parsed = gateway_url(base)
    route_provider = provider or (official.get(parsed.netloc) if parsed.scheme == "https" else None)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    route = hashlib.sha256(json.dumps((protocol, parsed.scheme, parsed.hostname, port, parsed.path.rstrip("/")),
                                      ensure_ascii=True).encode("utf-8")).hexdigest()
    ledger = UsageLedger(directory / "model-requests.jsonl", snapshot_path=usage_path, protocol=protocol,
                         provider=route_provider, model_aliases=model_aliases, route_sha256=route)
    token = secrets.token_urlsafe(32)
    openai_cache_key = cache_key if protocol == "openai" and route_provider == "openai" else None
    server = start_relay(base, auth, token, ledger, block_web_search=block_web_search, cache_key=openai_cache_key)
    local = f"http://127.0.0.1:{server.server_port}"
    child = {key: value for key, value in env.items() if key.upper() not in _MODEL_ENV}
    if protocol == "anthropic":
        child.update(ANTHROPIC_BASE_URL=local, ANTHROPIC_AUTH_TOKEN=token)
    elif protocol == "openai":
        child.update(OPENAI_BASE_URL=local + "/v1", OPENAI_API_KEY=token)
    else:
        child.update(GOOGLE_GEMINI_BASE_URL=local, GEMINI_BASE_URL=local, GEMINI_API_KEY=token, GOOGLE_API_KEY=token)
    try:
        yield child
    finally:
        try:
            server.shutdown()
            server.server_close()
        finally:
            if capture is not None:
                capture.clear()
                capture.update(ledger.snapshot())


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _Upstreams:
    """Cancel pending reads, including requests still waiting for upstream headers."""

    def __init__(self):
        self.lock = threading.Lock()
        self.sockets = {}
        self.closed = False

    def connection_type(self, base):
        pool = self

        class TrackedConnection(base):
            def connect(self):
                super().connect()
                with pool.lock:
                    if pool.closed:
                        self.close()
                        raise OSError("The trial relay has closed")
                    pool.sockets[threading.get_ident()] = self.sock

        return TrackedConnection

    def forget(self):
        with self.lock:
            self.sockets.pop(threading.get_ident(), None)

    def close(self):
        with self.lock:
            self.closed = True
            for connection in self.sockets.values():
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def opener(self, hostname):
        http = self.connection_type(HTTPConnection)
        https = self.connection_type(HTTPSConnection)

        class HTTP(HTTPHandler):
            def http_open(self, req):
                return self.do_open(http, req)

        class HTTPS(HTTPSHandler):
            def https_open(self, req):
                return self.do_open(https, req, context=self._context)

        handlers = [_NoRedirect, HTTP, HTTPS]
        if hostname in ("127.0.0.1", "localhost", "::1"):
            handlers.append(ProxyHandler({}))
        return build_opener(*handlers)


_ANTHROPIC_PATHS = {"/v1/messages": "POST", "/v1/messages/count_tokens": "POST", "/v1/models": "GET"}
_OPENAI_PATHS = {"/v1/chat/completions": "POST", "/v1/responses": "POST", "/v1/models": "GET"}
_GEMINI_PATH = re.compile(r"/(?:v1|v1beta)/models/([a-zA-Z0-9][a-zA-Z0-9._-]{0,255}):(generateContent|streamGenerateContent)")


def _route(protocol, method, target, headers, token):
    """Return only a normalized provider route. Trial credentials are consumed on loopback."""
    url = urlsplit(target)
    if url.scheme or url.netloc or url.fragment or not target.startswith("/") or target.startswith("//"):
        return 404, "", None
    pairs = parse_qsl(url.query, keep_blank_values=True, max_num_fields=8)
    query = dict(pairs)
    if len(query) != len(pairs):
        return 400, "", None
    credentials = []
    for value in headers.get_all("Authorization", []):
        credentials.append(value.removeprefix("Bearer ") if value.startswith("Bearer ") else "")
    if protocol in ("anthropic", "gemini"):
        credentials.extend(headers.get_all("x-api-key" if protocol == "anthropic" else "x-goog-api-key", []))
    if protocol == "gemini" and "key" in query:
        credentials.append(query.pop("key"))
    if not credentials or not all(hmac.compare_digest(item.encode("utf-8"), token.encode()) for item in credentials):
        return 401, "", None
    model = None
    if protocol == "gemini":
        match = _GEMINI_PATH.fullmatch(url.path)
        if method != "POST" or not match or query.keys() - {"alt"} or query.get("alt", "json") not in ("json", "sse"):
            return 404, "", None
        model = match.group(1)
    else:
        paths = _ANTHROPIC_PATHS if protocol == "anthropic" else _OPENAI_PATHS
        allowed = {"beta"} if protocol == "anthropic" else set()
        if url.path == "/v1/models":
            allowed |= {"before_id", "after_id", "limit"}
        if paths.get(url.path) != method or query.keys() - allowed:
            return 404, "", None
    return 200, url.path + ("?" + urlencode(query) if query else ""), model


def _upstream_url(base, protocol, target):
    path = urlsplit(base).path.rstrip("/")
    version = target.split("/", 2)[1]
    if path.endswith("/" + version) or (path and protocol == "openai"):
        target = target[len(version) + 1:]
    return base + target


def _blocked_search_tool(protocol, payload):
    """Detect server-side web search or fetch tools in a model request payload."""
    tools = payload.get("tools")
    items = [entry for entry in tools if isinstance(entry, dict)] if isinstance(tools, list) else []
    if protocol == "anthropic":
        for tool in items:
            kind = str(tool.get("type", "")).lower()
            name = str(tool.get("name", "")).lower()
            if kind.startswith(("web_search", "web_fetch")) or name in ("web_search", "web_fetch"):
                return kind or name
    elif protocol == "openai":
        if payload.get("web_search_options"):
            return "web_search_options"
        for tool in items:
            kind = str(tool.get("type", "")).lower()
            if kind.startswith("web_search"):
                return kind
    elif protocol == "gemini":
        forbidden = ("google_search", "googleSearch", "google_search_retrieval", "googleSearchRetrieval",
                     "url_context", "urlContext")
        for tool in items:
            for key in forbidden:
                if key in tool:
                    return key
    return None


def _request_usage(protocol, path, model, body, clock, *, block_web_search=False, cache_key=None):
    try:
        payload = mapping(json.loads(body or b"{}"))
    except (ValueError, RecursionError):
        payload = {}
    if block_web_search and (blocked := _blocked_search_tool(protocol, payload)):
        return None, blocked
    if protocol == "anthropic":
        return AnthropicUsage(model=label(payload.get("model")), clock=clock), body
    if protocol == "openai":
        mutated = False
        if path == "/v1/chat/completions" and payload.get("stream") is True:
            options = payload.get("stream_options")
            if options is None or isinstance(options, dict):
                payload["stream_options"] = {**(options or {}), "include_usage": True}
                mutated = True
        if cache_key and path in ("/v1/chat/completions", "/v1/responses") and "prompt_cache_key" not in payload:
            payload["prompt_cache_key"] = cache_key
            mutated = True
        if mutated:
            body = json.dumps(payload).encode()
        return OpenAIUsage(path, model=label(payload.get("model")), clock=clock), body
    candidates = count(mapping(payload.get("generationConfig")).get("candidateCount")) or 1
    return GeminiUsage(model, candidates, clock=clock), body


def _non_billable(status, body, headers):
    """Only a complete error response from the configured upstream can attest zero charges."""
    if not 400 <= status < 600:
        return None
    if headers.get("X-Cap-Eval-Billable", "").strip().lower() == "false":
        return "upstream_header"
    parsed = None
    try:
        parsed = json.loads(body) if body else {}
    except (ValueError, RecursionError):
        parsed = None
    if isinstance(parsed, dict):
        if mapping(parsed.get("error")).get("billable") is False:
            return "upstream_error_billable_false"
        if mapping(parsed.get("usage")) or mapping(parsed.get("usageMetadata")):
            return None
    if status == 429:
        return "http_429_rate_limit"
    if status == 529:
        return "http_529_overloaded"
    return None


def start_relay(base_url: str, upstream_auth: tuple[str, str], trial_token: str, ledger: UsageLedger, *,
                block_web_search: bool = False, cache_key: str | None = None) -> ThreadingHTTPServer:
    """Start a loopback relay. server_close freezes its trusted ledger for the caller."""
    base_url = base_url.rstrip("/")
    parsed = gateway_url(base_url)
    if (not re.fullmatch(r"[A-Za-z0-9-]+", upstream_auth[0]) or not upstream_auth[1]
            or not upstream_auth[1].isascii() or not upstream_auth[1].isprintable()):
        raise ValueError("Invalid model gateway credential header")
    connections = _Upstreams()
    client = connections.opener(parsed.hostname)
    protocol = ledger.protocol

    class RelayHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            self._forward()

        def do_POST(self):
            self._forward()

        def _forward(self):
            try:
                code, target, model = _route(protocol, self.command, self.path, self.headers, trial_token)
            except ValueError:
                code = 400
            if code != 200:
                self.send_error(code)
                return
            try:
                size = int(self.headers.get("Content-Length", 0))
            except ValueError:
                size = -1
            if (size < 0 or size > 40_000_000 or self.headers.get("Transfer-Encoding")
                    or len(self.headers.get_all("Content-Length", [])) > 1):
                self.send_error(413)
                return
            body = self.rfile.read(size) if self.command == "POST" else None
            if body is not None and len(body) != size:
                self.send_error(400)
                return
            path = target.partition("?")[0]
            metered = self.command == "POST" and path != "/v1/messages/count_tokens"
            usage, body = _request_usage(protocol, path, model, body, ledger.clock,
                                         block_web_search=block_web_search and metered,
                                         cache_key=cache_key if metered else None)
            if usage is None:
                payload = json.dumps({"error": {
                    "type": "policy_error", "billable": False,
                    "message": f"Server-side web search tool {body!r} is disabled by CapEval relay",
                }}).encode()
                self.send_response(403)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-Cap-Eval-Blocked", "web_search")
                self.send_header("X-Cap-Eval-Billable", "false")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)
                return
            allowed = ("Accept", "Content-Type", "User-Agent", "Anthropic-Beta", "Anthropic-Version", "OpenAI-Beta")
            headers = {key: self.headers[key] for key in allowed if key in self.headers}
            request_key = response_hash = None
            if metered and protocol == "anthropic":
                # Use the actual route, forwarded headers and body. Only the hashes live in memory.
                request_key = (json_digest([self.command, target, headers]), hashlib.sha256(body).digest())
                response_hash = hashlib.sha256()
            headers[upstream_auth[0]] = upstream_auth[1]
            headers["Accept-Encoding"] = "identity"
            request = Request(_upstream_url(base_url, protocol, target), data=body, headers=headers, method=self.command)
            try:
                number = ledger.begin(usage) if metered else None
            except EvalError:
                self.send_error(503)
                return
            status, evidence, end = None, None, None
            interrupted = False
            try:
                try:
                    response = client.open(request, timeout=600)
                except HTTPError as error:
                    response = error
                with response:
                    status = response.code
                    interrupted, evidence, end = self._relay_response(response, number, path, usage, response_hash)
            except (OSError, HTTPException, ValueError, RecursionError):
                interrupted = True
                if status is None:
                    try:
                        self.send_error(502, "Model gateway connection failed")
                    except OSError:
                        pass
                self.close_connection = True
            finally:
                connections.forget()
                if number is not None:
                    exchange = (*request_key, response_hash.digest()) if response_hash is not None else None
                    ledger.finish(number, status, usage, rejection_evidence=evidence, interrupted=interrupted,
                                  ended_at=end, exchange=exchange)

        def _relay_response(self, response, number, path, usage, response_hash):
            status = response.code
            identifiers = ("request-id", "x-request-id", "x-goog-request-id")
            ids = [label(value.strip()) for key in identifiers for value in response.headers.get_all(key, [])]
            provider_id = next((value for value in ids if value), None)
            details = {key: response.headers[key] for key in ("Msh-Usage-Cache-Write-Tokens-5m", "Msh-Usage-Cache-Write-Tokens-1h")
                       if key in response.headers}
            replayed = None
            if response_hash is not None and provider_id and len(set(ids)) == 1:
                claims = [value.strip().lower() for value in response.headers.get_all("X-Cap-Eval-Replayed", [])]
                if not claims or claims in (["false"], ["true"]):
                    replayed = claims == ["true"]
            ledger.response_started(number, status, provider_id, details, replayed=replayed)
            mime = response.headers.get("Content-Type", "application/json")
            if response_hash is not None:
                response_hash.update(json_digest([mime, response.headers.get("Content-Encoding")]).encode())
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Connection", "close")
            for key in (*identifiers, "retry-after", "Content-Encoding"):
                if key in response.headers:
                    self.send_header(key, response.headers[key])
            self.end_headers()
            reader = None
            if status == 200 and "text/event-stream" in mime.lower():
                reader = usage
            elif status == 200 and protocol == "gemini" and path.endswith(":streamGenerateContent"):
                reader = GeminiJSONArray(usage)
            if reader:
                length = getattr(response, "length", None)
                received, terminal_at = 0, None
                while chunk := response.read1(65536):
                    received += len(chunk)
                    if response_hash is not None:
                        response_hash.update(chunk)
                    ledger.observe(number, reader.feed, chunk)
                    if usage.ended and terminal_at is None:
                        terminal_at = ledger.clock()
                    self.wfile.write(chunk)
                    self.wfile.flush()
                ledger.observe(number, reader.end_stream)
                interrupted = length is not None and received != length
                end = terminal_at if not interrupted and not usage.invalid else None
                return interrupted, None, end
            interrupted = False
            try:
                content = response.read()
            except IncompleteRead as error:
                content, interrupted = error.partial, True
            end = ledger.clock()
            if response_hash is not None:
                response_hash.update(content)
            evidence = _non_billable(status, content, response.headers) if number is not None else None
            if status == 200:
                ledger.observe(number, usage.read_json, content)
            self.wfile.write(content)
            return interrupted, evidence, end

    class RelayServer(ThreadingHTTPServer):
        def server_close(self):
            super().server_close()
            try:
                ledger.close()
            finally:
                connections.close()

    server = RelayServer(("127.0.0.1", 0), RelayHandler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return server
