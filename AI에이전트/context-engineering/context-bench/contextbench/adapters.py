"""Wire adapters, no SDK dependency. All requests use text, non-streaming."""
from dataclasses import dataclass, asdict
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
import json
import os
import time
from .prompts import Prompt

APIS = ("chat", "responses", "anthropic")

@dataclass
class Usage:
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    reasoning_tokens: int | None = None
    uncached_input_tokens: int | None = None

@dataclass
class Result:
    text: str
    usage: Usage
    elapsed_ms: float
    model: str | None
    response_id: str | None
    stop_reason: str | None
    complete: bool
    raw: dict
    request: dict

def n(value):
    return value if type(value) is int and value >= 0 else None

def norm_usage(api, raw):
    u = raw.get("usage") or {}
    if api == "anthropic":
        base = n(u.get("input_tokens"))
        read, write = n(u.get("cache_read_input_tokens")), n(u.get("cache_creation_input_tokens"))
        # Claude's cache counters are separate from input_tokens.
        # Missing cache counters are kept null, input total is only known reported usage.
        total = base + (read or 0) + (write or 0) if base is not None else None
        return Usage(total, n(u.get("output_tokens")), read, write, None, base)
    if api == "chat":
        total, output = n(u.get("prompt_tokens")), n(u.get("completion_tokens"))
        detail, odetail = u.get("prompt_tokens_details") or {}, u.get("completion_tokens_details") or {}
    else:
        total, output = n(u.get("input_tokens")), n(u.get("output_tokens"))
        detail, odetail = u.get("input_tokens_details") or {}, u.get("output_tokens_details") or {}
    read, write = n(detail.get("cached_tokens")), n(detail.get("cache_write_tokens"))
    # Some model versions expose cache writes separately; never double-count them.
    uncached = total-read-write if all(x is not None for x in (total,read,write)) else None
    if uncached is not None and uncached < 0:
        uncached = None
    return Usage(total, output, read, write, n(odetail.get("reasoning_tokens")), uncached)

def build_payload(api, model, prompt, max_tokens, temperature=None, reasoning_effort=None,
                  previous_response_id=None, store=False, openai_cache_mode="default"): 
    if not prompt.messages or prompt.messages[-1]["role"] != "user":
        raise ValueError("last message must be user; never use assistant prefill")
    tool_schema = {"type": "object", "properties": {}, "additionalProperties": False}
    name = "get_reference"
    desc = "Read the synthetic authoritative reference snapshot."
    if api == "chat":
        if prompt.instructions is not None or previous_response_id is not None:
            raise ValueError("Responses-only fields")
        payload = {"model": model, "messages": prompt.messages,
                   "max_completion_tokens": max_tokens, "store": store}
        if prompt.tool_fixture:
            payload["messages"] = []
            for m in prompt.messages:
                if m["role"] == "assistant_tool_call":
                    payload["messages"].append({"role":"assistant","content":None,"tool_calls":[{
                        "id":m["call_id"],"type":"function","function":{"name":name,"arguments":"{}"}}]})
                elif m["role"] == "tool":
                    payload["messages"].append({"role":"tool","tool_call_id":m["call_id"],"content":m["content"]})
                else:
                    payload["messages"].append(m)
            payload["tools"] = [{"type":"function","function":{"name":name,"description":desc,"parameters":tool_schema}}]
            payload["tool_choice"] = "none"
        if reasoning_effort is not None:
            payload["reasoning_effort"] = reasoning_effort
    elif api == "responses":
        payload = {"model": model, "input": prompt.messages,
                   "max_output_tokens": max_tokens, "store": store, "truncation": "disabled"}
        if prompt.tool_fixture:
            payload["input"] = []
            for m in prompt.messages:
                if m["role"] == "assistant_tool_call":
                    payload["input"].append({"type":"function_call","call_id":m["call_id"],"name":name,"arguments":"{}"})
                elif m["role"] == "tool":
                    payload["input"].append({"type":"function_call_output","call_id":m["call_id"],"output":m["content"]})
                else:
                    payload["input"].append(m)
            payload["tools"] = [{"type":"function","name":name,"description":desc,"parameters":tool_schema}]
            payload["tool_choice"] = "none"
        if prompt.instructions is not None:
            payload["instructions"] = prompt.instructions
        if previous_response_id is not None:
            payload["previous_response_id"] = previous_response_id
        if reasoning_effort is not None:
            payload["reasoning"] = {"effort": reasoning_effort}
    elif api == "anthropic":
        if prompt.instructions is not None or previous_response_id is not None:
            raise ValueError("Unsupported Anthropic field")
        payload = {"model": model, "max_tokens": max_tokens, "messages": []}
        sys = []
        seen_dialog = False
        for idx, m in enumerate(prompt.messages):
            if m["role"] == "system":
                if seen_dialog:
                    raise ValueError("portable adapter uses only top-level system")
                b = {"type": "text", "text": m["content"]}
                if prompt.cache_index == idx:
                    b["cache_control"] = {"type": "ephemeral"}
                sys.append(b)
            elif m["role"] == "assistant_tool_call" and prompt.tool_fixture:
                seen_dialog = True
                payload["messages"].append({"role":"assistant","content":[{"type":"tool_use",
                    "id":"toolu_reference_001","name":name,"input":{}}]})
            elif m["role"] == "tool" and prompt.tool_fixture:
                payload["messages"].append({"role":"user","content":[{"type":"tool_result",
                    "tool_use_id":"toolu_reference_001","content":m["content"]}]})
            elif m["role"] in ("user", "assistant"):
                seen_dialog = True
                b = {"type": "text", "text": m["content"]}
                if prompt.cache_index == idx:
                    b["cache_control"] = {"type": "ephemeral"}
                # Merge final user text into the tool-result message; result comes first.
                last = payload["messages"][-1] if payload["messages"] else None
                if m["role"] == "user" and last and last["role"] == "user" and last["content"][0]["type"] == "tool_result":
                    last["content"].append(b)
                else:
                    payload["messages"].append({"role": m["role"], "content": [b]})
            else:
                raise ValueError(f"unsupported Claude role {m['role']}")
        if sys:
            payload["system"] = sys
        if prompt.tool_fixture:
            payload["tools"] = [{"name":name,"description":desc,"input_schema":tool_schema}]
            payload["tool_choice"] = {"type":"none"}
    else:
        raise ValueError(api)
    if api in ("chat", "responses") and openai_cache_mode in ("explicit", "disabled"):
        # GPT-5.6+ per the official cache guide. No breakpoint in explicit-only
        # mode disables caching; don't use these options on earlier models.
        payload["prompt_cache_options"] = {"mode": "explicit"}
        if openai_cache_mode == "explicit" and prompt.cache_index is not None:
            key = "messages" if api == "chat" else "input"
            payload[key] = [dict(m) for m in payload[key]]
            m = payload[key][prompt.cache_index]
            m["content"] = [{"type": "text" if api == "chat" else "input_text",
                             "text": m["content"], "prompt_cache_breakpoint": {"mode": "explicit"}}]
    if temperature is not None:
        payload["temperature"] = temperature
    return payload

def parse_response(api, raw, elapsed_ms, payload):
    if api == "chat":
        choices = raw.get("choices") or [{}]
        ch = choices[0]
        m = ch.get("message") or {}
        text = m.get("content") or ""
        if isinstance(text, list):
            text = "".join(b.get("text", "") for b in text if isinstance(b, dict))
        stop = ch.get("finish_reason")
        complete = stop == "stop" and not m.get("refusal")
    elif api == "responses":
        blocks = [b for item in (raw.get("output") or []) if item.get("type") == "message"
                  for b in (item.get("content") or [])]
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "output_text")
        stop = raw.get("status")
        complete = stop == "completed" and not any(b.get("type") == "refusal" for b in blocks)
    else:
        text = "".join(b.get("text", "") for b in raw.get("content", []) if b.get("type") == "text")
        stop = raw.get("stop_reason")
        complete = stop in ("end_turn", "stop_sequence")
    usage = norm_usage(api, raw)
    if api == "anthropic":
        blocks = (payload.get("system") or []) + [b for m in payload.get("messages", []) for b in m["content"]]
        if any(b.get("cache_control") for b in blocks) and (
            usage.cache_read_tokens is None or usage.cache_write_tokens is None):
            usage.input_tokens = None
    return Result(text, usage, elapsed_ms, raw.get("model"), raw.get("id"),
                  stop, complete, raw, payload)

class APIError(RuntimeError):
    pass

class Adapter:
    def __init__(self, api, model, *, live=False, timeout=90, temperature=None,
                 reasoning_effort=None, anthropic_version="2026-10-21", openai_cache_mode="default"):
        if api not in APIS or not model:
            raise ValueError("api and model are required")
        self.api, self.model, self.live = api, model, live
        self.timeout, self.temperature = timeout, temperature
        self.reasoning_effort, self.anthropic_version = reasoning_effort, anthropic_version
        self.openai_cache_mode = openai_cache_mode
        if api == "anthropic":
            self.base = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com/v1").rstrip("/")
            self.key = os.environ.get("ANTHROPIC_API_KEY", "")
            self.url = self.base + "/messages"
        else:
            self.base = os.environ.get(api.upper()+"_BASE_URL",
                os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")).rstrip("/")
            self.key = os.environ.get("OPENAI_API_KEY", "")
            self.url = self.base + ("/chat/completions" if api == "chat" else "/responses")
        if live and not self.key:
            raise ValueError(f"Missing {'ANTHROPIC' if api == 'anthropic' else 'OPENAI'}_API_KEY")

    def call(self, prompt, max_tokens=1024, *, previous_response_id=None, store=False):
        payload = build_payload(self.api, self.model, prompt, max_tokens,
                                self.temperature, self.reasoning_effort,
                                previous_response_id, store, self.openai_cache_mode)
        start = time.perf_counter()
        if not self.live:
            # Canned output; no expected label, fake usage or cache-hit simulation.
            raw = mock_response(self.api, self.model)
        else:
            headers = {"Content-Type": "application/json", "Accept": "application/json"}
            if self.api == "anthropic":
                headers.update({"x-api-key": self.key, "anthropic-version": self.anthropic_version})
            else:
                headers["Authorization"] = "Bearer " + self.key
            req = Request(self.url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                          headers=headers, method="POST")
            try:
                with urlopen(req, timeout=self.timeout) as response:
                    raw = json.load(response)
            except HTTPError as exc:
                # No automatic retries; all attempts count against the call budget.
                raise APIError(f"HTTP {exc.code}: {exc.read(2000).decode('utf-8', errors='replace')}") from exc
            except (URLError, TimeoutError, OSError, ValueError) as exc:
                raise APIError(f"{type(exc).__name__}: {exc}") from exc
            if not isinstance(raw, dict) or raw.get("error"):
                raise APIError(f"Unexpected API response: {str(raw)[:1000]}")
        return parse_response(self.api, raw, (time.perf_counter()-start)*1000, payload)

def mock_response(api, model):
    t = '{"decision":"DENY","value":"UNKNOWN","evidence_id":"MOCK"}'
    if api == "chat":
        return {"id": "mock-chat", "model": model, "choices": [{"message": {"content": t}, "finish_reason": "stop"}]}
    if api == "responses":
        return {"id": "mock-responses", "model": model, "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": t}]}]}
    return {"id": "mock-anthropic", "model": model,
            "content": [{"type": "text", "text": t}], "stop_reason": "end_turn"}
