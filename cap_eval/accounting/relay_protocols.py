"""Read token counters and generated content events without retaining prompts or completions."""

from __future__ import annotations

import codecs
import json
import time

from .usage import anthropic_sample, count, mapping, observation, openai_sample


def dictionaries(value):
    return (item for item in value if isinstance(item, dict)) if isinstance(value, list) else ()


def label(value):
    return value if isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable() else None


def counters(data, fields):
    return {key: data[key] for key in fields if count(data.get(key)) is not None}


def has_text(data, fields):
    return any(isinstance(data.get(key), str) and data[key] for key in fields)


class StreamUsage:
    def __init__(self, model=None, *, clock=None):
        self.model = model
        self.model_from_request = bool(model)
        self.message_id = None
        self.raw_usage = {}
        self.ended = False
        self.final_output = False
        self.invalid = False
        self.first_output_at = None
        self.clock = clock or time.monotonic
        self._buffer = b""
        self._data = []

    def mark_output(self):
        if self.first_output_at is None:
            self.first_output_at = self.clock()

    def feed(self, chunk: bytes):
        lines = (self._buffer + chunk).split(b"\n")
        self._buffer = lines.pop()
        for line in lines:
            line = line.rstrip(b"\r")
            if line.startswith(b"data:"):
                self._data.append(line[5:].lstrip(b" "))
            elif not line and self._data:
                data = b"\n".join(self._data)
                self._data.clear()
                if data == b"[DONE]":
                    self.done_marker()
                else:
                    event = self.decode(data)
                    if event is not None:
                        self.take_event(event)

    def done_marker(self):
        pass

    def decode(self, body):
        try:
            value = json.loads(body)
            if isinstance(value, dict):
                return value
        except (ValueError, RecursionError):
            pass
        self.invalid = True
        return None

    def end_stream(self):
        if self._buffer.strip() or self._data:
            self.invalid = True


_ANTHROPIC_INPUT = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


class AnthropicUsage(StreamUsage):
    def __init__(self, model=None, message_id=None, ended=False, final_output=False, *, clock=None):
        super().__init__(model, clock=clock)
        self.message_id = message_id
        self.ended = ended
        self.final_output = final_output

    @property
    def complete(self):
        return bool(self.model and self.ended and self.final_output and not self.invalid
                    and "input_tokens" in self.raw_usage)

    @property
    def counts(self):
        if not self.raw_usage:
            return {}
        return {"input_tokens": sum(self.raw_usage.get(key, 0) for key in _ANTHROPIC_INPUT),
                "output_tokens": self.raw_usage.get("output_tokens", 0)}

    @property
    def input_usage(self):
        return counters(self.raw_usage, _ANTHROPIC_INPUT)

    def _take_usage(self, value):
        usage = mapping(value)
        self.raw_usage.update(counters(usage, (*_ANTHROPIC_INPUT, "output_tokens")))
        for key, fields in (("cache_creation", ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")),
                            ("output_tokens_details", ("thinking_tokens",))):
            if details := counters(mapping(usage.get(key)), fields):
                self.raw_usage.setdefault(key, {}).update(details)
        for key in ("service_tier", "speed"):
            if tier := label(usage.get(key)):
                self.raw_usage[key] = tier
        return count(usage.get("output_tokens")) is not None

    def _message(self, message):
        if model := label(message.get("model")):
            self.model, self.model_from_request = model, False
        self.message_id = label(message.get("id")) or self.message_id
        return self._take_usage(message.get("usage"))

    def done_marker(self):
        self.ended = True

    def take_event(self, event):
        kind = event.get("type")
        if kind == "message_start":
            self._message(mapping(event.get("message")))
        elif kind == "message_delta":
            self.final_output = self._take_usage(event.get("usage")) or self.final_output
        elif kind == "message_stop":
            self.ended = True
        elif kind == "error" or "error" in event:
            self.invalid = True
        elif kind in ("content_block_delta", "content_block_start"):
            content = mapping(event.get("delta") or event.get("content_block"))
            if has_text(content, ("text", "thinking", "partial_json")):
                self.mark_output()

    def read_json(self, body):
        if (message := self.decode(body)) is not None:
            self.final_output = self._message(message)
            self.ended = "error" not in message

    def sample(self, settings, headers, **metadata):
        return anthropic_sample(self.model, self.raw_usage, settings=settings, output_known=self.final_output,
                                scope="request", **metadata)


class OpenAIUsage(StreamUsage):
    def __init__(self, endpoint, **kwargs):
        super().__init__(**kwargs)
        self.chat = endpoint == "/v1/chat/completions"
        self.service_tier = None

    def _take(self, payload):
        if model := label(payload.get("model")):
            self.model, self.model_from_request = model, False
        self.message_id = label(payload.get("id")) or self.message_id
        self.service_tier = label(payload.get("service_tier")) or self.service_tier
        usage = mapping(payload.get("usage"))
        if not usage:
            return False
        fields = ("prompt_tokens", "completion_tokens", "input_tokens", "output_tokens", "total_tokens",
                  "prompt_cache_hit_tokens", "prompt_cache_miss_tokens")
        self.raw_usage.update(counters(usage, fields))
        for key in ("prompt_tokens_details", "input_tokens_details", "completion_tokens_details", "output_tokens_details"):
            raw = mapping(usage.get(key))
            details = counters(raw, ("cached_tokens", "cache_write_tokens", "reasoning_tokens"))
            ttl = counters(mapping(raw.get("cache_write_tokens_details")), ("ttl_30m_tokens", "ttl_12h_tokens"))
            if ttl:
                details["cache_write_tokens_details"] = ttl
            if details:
                self.raw_usage.setdefault(key, {}).update(details)
        return any(count(usage.get(key)) is not None for key in ("completion_tokens", "output_tokens"))

    @property
    def complete(self):
        return bool(self.model and self.ended and self.final_output and not self.invalid
                    and any(key in self.raw_usage for key in ("input_tokens", "prompt_tokens")))

    def done_marker(self):
        if self.chat:
            self.ended = True

    def take_event(self, event):
        if "error" in event or event.get("type") in ("error", "response.failed", "response.incomplete"):
            self.invalid = True
        if self.chat:
            output = self._take(event)
            choices = list(dictionaries(event.get("choices")))
            if output and (not choices or all(choice.get("finish_reason") for choice in choices)):
                self.final_output = True
            for choice in choices:
                delta = mapping(choice.get("delta"))
                calls = [mapping(delta.get("function_call"))]
                calls.extend(mapping(call.get("function")) for call in dictionaries(delta.get("tool_calls")))
                if (has_text(delta, ("content", "reasoning_content", "refusal"))
                        or has_text(mapping(delta.get("audio")), ("data", "transcript"))
                        or any(has_text(call, ("name", "arguments")) for call in calls)):
                    self.mark_output()
        else:
            response = mapping(event.get("response"))
            output = self._take(response)
            kind = event.get("type")
            if kind in ("response.completed", "response.incomplete", "response.failed"):
                self.ended = kind == "response.completed" and response.get("status", "completed") == "completed"
                self.final_output = output
            if kind in ("response.output_text.delta", "response.refusal.delta",
                        "response.function_call_arguments.delta", "response.reasoning_text.delta",
                        "response.reasoning_summary_text.delta", "response.code_interpreter_call_code.delta",
                        "response.audio.delta", "response.output_audio.delta"):
                if has_text(event, ("delta",)):
                    self.mark_output()

    def read_json(self, body):
        if (payload := self.decode(body)) is not None:
            self.final_output = self._take(payload)
            self.ended = "error" not in payload and (self.chat or payload.get("status", "completed") == "completed")

    def sample(self, settings, headers, **metadata):
        sample = openai_sample(self.model, self.raw_usage, settings=settings, headers=headers,
                               service_tier=self.service_tier, **metadata)
        if not self.final_output:
            sample["output_tokens"] = None
            sample.pop("reasoning_tokens", None)
        return sample


class GeminiUsage(StreamUsage):
    def __init__(self, model, candidates=1, **kwargs):
        super().__init__(model, **kwargs)
        self.candidates = candidates
        self.finished = set()

    def _take(self, payload, *, streaming):
        self.message_id = label(payload.get("responseId")) or self.message_id
        if model := label(payload.get("modelVersion")):
            self.model, self.model_from_request = model, False
        if "error" in payload:
            self.invalid = True
        for candidate in dictionaries(payload.get("candidates")):
            reason = candidate.get("finishReason")
            if label(reason) and reason != "FINISH_REASON_UNSPECIFIED":
                index = count(candidate.get("index", 0))
                if index is not None and index < self.candidates:
                    self.finished.add(index)
            if streaming:
                for part in dictionaries(mapping(candidate.get("content")).get("parts")):
                    if (has_text(part, ("text",)) or has_text(mapping(part.get("functionCall")), ("name",))
                            or has_text(mapping(part.get("inlineData")), ("data",))
                            or has_text(mapping(part.get("executableCode")), ("code",))):
                        self.mark_output()
        self.ended |= len(self.finished) == self.candidates or bool(mapping(payload.get("promptFeedback")).get("blockReason"))
        usage = mapping(payload.get("usageMetadata"))
        if usage:
            self.raw_usage = counters(usage, ("promptTokenCount", "toolUsePromptTokenCount", "cachedContentTokenCount",
                                              "candidatesTokenCount", "thoughtsTokenCount", "totalTokenCount"))
            self.final_output = self.ended

    def take_event(self, event):
        self._take(event, streaming=True)

    def read_json(self, body):
        if (payload := self.decode(body)) is not None:
            self._take(payload, streaming=False)

    def _counts(self):
        raw = self.raw_usage
        prompt, answer = raw.get("promptTokenCount"), raw.get("candidatesTokenCount")
        inputs = prompt + raw.get("toolUsePromptTokenCount", 0) if prompt is not None else None
        # Proto JSON can omit zero counters. The reported total proves an omitted zero output.
        if answer is None and inputs is not None and raw.get("totalTokenCount") == inputs + raw.get("thoughtsTokenCount", 0):
            answer = 0
        output = answer + raw.get("thoughtsTokenCount", 0) if answer is not None else None
        return inputs, output

    @property
    def complete(self):
        inputs, output = self._counts()
        return bool(self.model and self.ended and self.final_output and not self.invalid
                    and None not in (inputs, output) and self.raw_usage.get("totalTokenCount", inputs + output) == inputs + output)

    def sample(self, settings, headers, **metadata):
        inputs, output = self._counts()
        # generateContent has no explicit cache-creation operation on the Gemini Developer API.
        write = 0 if settings.get("provider") in ("google", "gemini") else None
        return observation(self.model, input_value=inputs, output=output, inclusive=True,
                           reasoning=self.raw_usage.get("thoughtsTokenCount"), cache_write=write,
                           cache_read=self.raw_usage.get("cachedContentTokenCount"), raw_usage=self.raw_usage,
                           scope="request", **metadata)


class GeminiJSONArray:
    """Observe each element as it arrives when streamGenerateContent uses JSON instead of SSE."""

    def __init__(self, usage):
        self.usage = usage
        self.text = ""
        self.utf8 = codecs.getincrementaldecoder("utf-8")()
        self.json = json.JSONDecoder()
        self.state = "start"

    def feed(self, chunk):
        if self.usage.invalid:
            return
        try:
            self.text += self.utf8.decode(chunk)
        except UnicodeError:
            self.usage.invalid = True
            return
        self.text = self.text.lstrip()
        while self.text:
            if self.state == "item":
                try:
                    item, offset = self.json.raw_decode(self.text)
                except ValueError:
                    return
                if not isinstance(item, dict):
                    self.usage.invalid = True
                    return
                self.usage.take_event(item)
                self.text = self.text[offset:].lstrip()
                self.state = "delimiter"
                continue
            char, self.text = self.text[0], self.text[1:].lstrip()
            if self.state == "start" and char == "[":
                self.state = "item"
            elif self.state == "delimiter" and char == ",":
                self.state = "item"
            elif self.state == "delimiter" and char == "]":
                self.state = "done"
            else:
                self.usage.invalid = True
                return

    def end_stream(self):
        if self.state != "done" or self.text or self.utf8.getstate()[0]:
            self.usage.invalid = True
