"""Measure Anthropic requests forwarded through a per-trial local relay."""

from __future__ import annotations

import hmac
import json
import secrets
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .storage import EvalError, now, write_json
from .usage import anthropic_sample, count, mapping, usage_result


_INPUT_FIELDS = (
    "input_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)
_TOKEN_FIELDS = (*_INPUT_FIELDS, "output_tokens")


@dataclass
class AnthropicUsage:
    model: str | None = None
    message_id: str | None = None
    ended: bool = False
    final_output: bool = False
    _usage: dict[str, int] = field(default_factory=dict)
    _details: dict = field(default_factory=dict)
    _buffer: bytes = b""
    _data: list[bytes] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return bool(self.model and self.ended and self.final_output and "input_tokens" in self._usage)

    @property
    def counts(self) -> dict[str, int]:
        if not self._usage:
            return {}
        return {
            "input_tokens": sum(self._usage.get(key, 0) for key in _INPUT_FIELDS),
            "output_tokens": self._usage.get("output_tokens", 0),
        }

    @property
    def input_usage(self) -> dict[str, int]:
        return {key: self._usage[key] for key in _INPUT_FIELDS if key in self._usage}

    @property
    def raw_usage(self) -> dict:
        return {**self._usage, **self._details}

    def _take_usage(self, usage: object) -> bool:
        if not isinstance(usage, dict):
            return False
        values = {
            key: usage[key] for key in _TOKEN_FIELDS
            if type(usage.get(key)) is int and usage[key] >= 0
        }
        self._usage.update(values)
        for section, keys in (
            ("cache_creation", ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")),
            ("output_tokens_details", ("thinking_tokens",)),
        ):
            raw = mapping(usage.get(section))
            details = {key: raw[key] for key in keys if count(raw.get(key)) is not None}
            if details:
                self._details.setdefault(section, {}).update(details)
        for key in ("service_tier", "speed"):
            if isinstance(usage.get(key), str):
                self._details[key] = usage[key]
        return "output_tokens" in values

    def _take_message(self, message: dict) -> bool:
        model = message.get("model")
        message_id = message.get("id")
        if isinstance(model, str) and model:
            self.model = model
        if isinstance(message_id, str) and message_id:
            self.message_id = message_id
        return self._take_usage(message.get("usage"))

    def _event(self, data: bytes) -> None:
        if data == b"[DONE]":
            self.ended = True
            return
        try:
            event = json.loads(data)
        except (UnicodeDecodeError, ValueError):
            return
        if isinstance(event, dict):
            self.take_event(event)

    def take_event(self, event: dict) -> None:
        event_type = event.get("type")
        if event_type == "message_start" and isinstance(event.get("message"), dict):
            self._take_message(event["message"])
        elif event_type == "message_delta":
            self.final_output = self._take_usage(event.get("usage")) or self.final_output
        elif event_type == "message_stop":
            self.ended = True

    def feed(self, chunk: bytes) -> None:
        lines = (self._buffer + chunk).split(b"\n")
        self._buffer = lines.pop()
        for line in lines:
            line = line.rstrip(b"\r")
            if line.startswith(b"data:"):
                self._data.append(line[5:].lstrip())
            elif not line and self._data:
                self._event(b"\n".join(self._data))
                self._data.clear()

    def read_json(self, body: bytes) -> None:
        try:
            message = json.loads(body)
        except (UnicodeDecodeError, ValueError):
            return
        if isinstance(message, dict):
            self.final_output = self._take_message(message)
            self.ended = True


class UsageLedger:
    def __init__(self, path: Path, *, snapshot_path: Path | None = None):
        self.path = path
        self.snapshot_path = snapshot_path
        self._lock = threading.Lock()
        self._started = 0
        self._complete = 0
        self._started_at: dict[int, str] = {}
        self._messages: dict[str, dict] = {}

    def begin(self) -> int:
        with self._lock:
            self._started += 1
            self._started_at[self._started] = now()
            self._persist_snapshot()
            return self._started

    def finish(
        self, request: int, status: int | None, usage: AnthropicUsage, *, provider_request_id: str | None = None,
    ) -> None:
        complete = status == 200 and usage.complete
        record = {
            "request": request,
            "http_status": status,
            "message_id": usage.message_id,
            "model": usage.model,
            "complete": complete,
            **usage.counts,
        }
        if details := usage.input_usage:
            record["input_usage"] = details
        with self._lock:
            record["timestamp"] = self._started_at.pop(request)
            if provider_request_id:
                record["provider_request_id"] = provider_request_id
            self._complete += int(complete)
            if status == 200 and usage.model and usage.counts:
                record["observation"] = anthropic_sample(
                    usage.model, usage.raw_usage, output_known=usage.final_output, scope="request",
                    timestamp=record["timestamp"], request_id=provider_request_id or usage.message_id,
                )
                if provider_request_id:
                    identity = f"provider:{provider_request_id}"
                elif usage.message_id:
                    identity = f"message:{usage.message_id}"
                else:
                    identity = f"request:{request}"
                previous = self._messages.get(identity)
                if previous is None or complete or not previous["complete"]:
                    self._messages[identity] = record
            with self.path.open("a", encoding="utf-8") as log:
                log.write(json.dumps(record) + "\n")
            self._persist_snapshot()

    def _persist_snapshot(self) -> None:
        if self.snapshot_path is not None:
            write_json(self.snapshot_path, self._snapshot())

    def _snapshot(self) -> dict:
        return {
            **usage_result(
                "anthropic_gateway", [message["observation"] for message in self._messages.values()],
                complete=self._started == self._complete,
            ),
            "requests": self._started,
            "complete_requests": self._complete,
        }

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot()


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_FORWARDED_HEADERS = ("Accept", "Anthropic-Beta", "Anthropic-Version", "Content-Type", "User-Agent")
_PROVIDER_PATHS = {"/v1/messages", "/v1/messages/count_tokens", "/v1/models"}


def gateway_credentials(env: Mapping[str, str]) -> tuple[str, tuple[str, str]]:
    base = env.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
    if bearer := env.get("ANTHROPIC_AUTH_TOKEN"):
        return base, ("Authorization", f"Bearer {bearer}")
    if key := env.get("ANTHROPIC_API_KEY"):
        return base, ("X-Api-Key", key)
    raise EvalError("No local Anthropic-compatible gateway credential is configured")


@contextmanager
def local_metering(env: dict, directory: Path, usage_path: Path, *, provider: str | None = None) -> Iterator[dict]:
    if provider not in (None, "anthropic") and not env.get("ANTHROPIC_BASE_URL"):
        raise EvalError("Set ANTHROPIC_BASE_URL to the configured provider before starting the relay")
    base, auth = gateway_credentials(env)
    token = secrets.token_urlsafe(32)
    ledger = UsageLedger(directory / "model-requests.jsonl", snapshot_path=usage_path)
    server = start_relay(base, auth, token, ledger)
    child = {**env, "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}", "ANTHROPIC_AUTH_TOKEN": token}
    child.pop("ANTHROPIC_API_KEY", None)
    try:
        yield child
    finally:
        server.shutdown()
        server.server_close()
        write_json(usage_path, ledger.snapshot())


def start_relay(
    base_url: str,
    upstream_auth: tuple[str, str],
    trial_token: str,
    ledger: UsageLedger,
) -> ThreadingHTTPServer:
    """Start the relay on an ephemeral local port. The caller owns its lifetime."""
    base_url = base_url.rstrip("/")
    parsed = urlsplit(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.query or parsed.fragment:
        raise ValueError("The model gateway must be an HTTP(S) base URL.")
    client = build_opener(_NoRedirect)

    class RelayHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            self._forward()

        def do_POST(self):
            self._forward()

        def _forward(self):
            if not hmac.compare_digest(self.headers.get("Authorization", ""), f"Bearer {trial_token}"):
                self.send_error(401)
                return
            path = urlsplit(self.path).path
            if path not in _PROVIDER_PATHS or (self.command == "GET") != (path == "/v1/models"):
                self.send_error(404)
                return
            try:
                size = int(self.headers.get("Content-Length", 0))
            except ValueError:
                size = -1
            if size < 0 or size > 40_000_000:
                self.send_error(413)
                return
            body = self.rfile.read(size) if self.command == "POST" else None
            suffix = self.path
            if parsed.path.endswith("/v1"):
                suffix = suffix[3:]
            headers = {key: self.headers[key] for key in _FORWARDED_HEADERS if key in self.headers}
            headers[upstream_auth[0]] = upstream_auth[1]
            headers["Accept-Encoding"] = "identity"
            request = Request(base_url + suffix, data=body, headers=headers, method=self.command)
            number = ledger.begin() if path == "/v1/messages" else None
            observation = AnthropicUsage()
            status = None
            provider_request_id = None
            try:
                try:
                    response = client.open(request, timeout=600)
                except HTTPError as error:
                    response = error
                with response:
                    status = response.code
                    provider_request_id = response.headers.get("request-id") or response.headers.get("x-request-id")
                    mime = response.headers.get("Content-Type", "application/json")
                    self.send_response(status)
                    self.send_header("Content-Type", mime)
                    self.send_header("Connection", "close")
                    for key in ("request-id", "retry-after"):
                        if key in response.headers:
                            self.send_header(key, response.headers[key])
                    self.end_headers()
                    if "text/event-stream" in mime:
                        while chunk := response.read1(65536):
                            observation.feed(chunk)
                            self.wfile.write(chunk)
                            self.wfile.flush()
                    else:
                        content = response.read()
                        if number is not None:
                            observation.read_json(content)
                        self.wfile.write(content)
            except OSError:
                if status is None:
                    try:
                        self.send_error(502, "Model gateway connection failed")
                    except OSError:
                        pass
                self.close_connection = True
            finally:
                if number is not None:
                    ledger.finish(number, status, observation, provider_request_id=provider_request_id)

    server = ThreadingHTTPServer(("127.0.0.1", 0), RelayHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
