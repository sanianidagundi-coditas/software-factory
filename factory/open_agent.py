"""Agent loop for open models behind any OpenAI-compatible endpoint (OpenRouter, Groq, Ollama, vLLM...).

The model works with the tools in tools.py and finishes by calling `submit_result`, whose parameters
are the role's JSON schema. Weaker models that answer with plain JSON text are accepted too.
Every final answer is validated; on errors the model is told exactly what to fix.
"""

from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import jsonschema

from .tools import ToolError, Toolbox

SUBMIT = "submit_result"


class AgentFailed(RuntimeError):
    pass


@dataclass
class LLMSettings:
    # Any OpenAI-compatible endpoint. Empty = the env var named by base_url_env (see Config.load).
    # Defaults below are tuned for the organizers' shared endpoint (131k-token context, ~12-15 tokens/s).
    base_url: str = ""
    base_url_env: str = "LLM_BASE_URL"  # env var read when base_url is empty
    api_key_env: str = "LLM_API_KEY"
    free_endpoint: bool = False  # true = report cost 0 for every model (free or self-hosted endpoint)
    models: list[str] = field(default_factory=list)  # fallback chain, first = preferred
    temperature: float = 0.2
    max_output_tokens: int = 4096  # ~5 min per reply at the endpoint's speed
    max_context_chars: int = 360_000  # ~90k tokens; older tool output is trimmed beyond this
    request_timeout_s: float = 900.0  # slow shared GPUs: long replies take minutes (total cap per reply)
    # Streamed replies: long non-streamed requests can be dropped silently by the server, leaving the
    # factory waiting for nothing. With streaming, a reply that sends no output for idle_timeout_s is
    # abandoned and retried.
    stream: bool = True
    idle_timeout_s: float = 180.0
    stream_wall_s: float = 360.0  # hard cap per streamed reply, enforced by a watchdog thread
    # OpenRouter `reasoning` request field, e.g. {"effort": "low"}: reasoning models otherwise can spend the
    # whole output budget thinking and return an empty reply. Empty = not sent.
    reasoning: dict = field(default_factory=dict)
    max_retries_per_model: int = 3
    allow_paid_models: bool = False  # OpenRouter: refuse models without the ':free' suffix


def check_free_models(s: "LLMSettings", models: list[str]) -> None:
    """On OpenRouter, only ':free' models cost nothing. Refuse anything else unless allowed."""
    if s.allow_paid_models or "openrouter.ai" not in s.base_url:
        return
    paid = [m for m in models if not m.endswith(":free")]
    if paid:
        raise AgentFailed(f"Refusing paid OpenRouter models {paid}: only ':free' models are allowed "
                          "(set [llm] allow_paid_models = true to change this).")


def make_client(s: LLMSettings):
    from openai import OpenAI  # imported lazily so tests can inject a fake client

    if not s.base_url:
        raise AgentFailed(f"No model endpoint: set {s.base_url_env} in .env (or [llm] base_url in factory.toml).")
    key = os.environ.get(s.api_key_env, "")
    if not key and "localhost" not in s.base_url and "127.0.0.1" not in s.base_url:
        raise AgentFailed(f"No API key: set {s.api_key_env} (environment or .env file).")
    return OpenAI(base_url=s.base_url, api_key=key or "none", timeout=s.request_timeout_s, max_retries=0)


@dataclass
class Outcome:
    result: Any
    model: str
    turns: int
    prompt_tokens: int = 0
    completion_tokens: int = 0


class OpenAgent:
    def __init__(self, client, settings: LLMSettings, toolbox: Toolbox, log=print, on_usage=None):
        self.client = client
        self.s = settings
        self.toolbox = toolbox
        self.log = log
        self.on_usage = on_usage  # called (model, prompt_tokens, completion_tokens) after each model reply
        self.dead_models: set[str] = set()  # models that failed hard this run
        self.no_stream: set[str] = set()  # models whose server refused stream=True
        self.last_messages: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ main
    def run(self, role: str, system: str, prompt: str, schema: dict | None, models: list[str],
            max_turns: int) -> Outcome:
        tools = self.toolbox.specs_for(role)
        if schema is not None:
            tools = tools + [_submit_spec(schema)]
        finish = (
            f"\n\nWHEN YOU ARE DONE: call the `{SUBMIT}` tool exactly once with your final answer as its "
            "arguments. Do not write the final answer as plain text."
            if schema is not None else
            "\n\nWHEN YOU ARE DONE: reply with the final answer as plain text."
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system + finish},
            {"role": "user", "content": prompt},
        ]
        self.last_messages = messages  # the caller saves the transcript, even after a failure
        validator = _validator(schema) if schema else None
        usage = [0, 0]
        nudges = 0
        model_used = ""
        wrap_at = max_turns - 2  # the last 3 turns: no more exploring, only the final answer
        for turn in range(1, max_turns + 1):
            self._fit_context(messages)
            turn_tools = tools
            if max_turns >= 6 and turn >= wrap_at:
                if turn == wrap_at:
                    messages.append({"role": "user", "content": (
                        f"Only {max_turns - turn + 1} turns are left. Stop exploring now and give your final "
                        "answer from what you already know" + (f" by calling `{SUBMIT}`." if schema is not None
                                                              else " as plain text."))})
                turn_tools = [t for t in tools if t.get("function", {}).get("name") == SUBMIT]
            msg, model_used = self._chat(messages, turn_tools, models, usage)
            calls = msg.get("tool_calls") or []
            messages.append(_assistant_entry(msg))

            if not calls:
                content = (msg.get("content") or "").strip()
                if schema is None:
                    if content:
                        return Outcome(content, model_used, turn, *usage)
                    nudge = "Your reply was empty. Reply with the final answer as plain text."
                else:
                    data = extract_json(content)
                    if data is not None:
                        errors = _errors(validator, data)
                        if not errors:
                            return Outcome(data, model_used, turn, *usage)
                        nudge = (f"Your answer does not match the required format:\n{errors}\n"
                                 f"Fix it and call `{SUBMIT}`.")
                    else:
                        nudge = (f"Continue the task using the tools. When you are done, call `{SUBMIT}` "
                                 "with your final answer.")
                nudges += 1
                if nudges > 4:
                    raise AgentFailed(f"{role}: model stopped without a valid final answer.")
                messages.append({"role": "user", "content": nudge})
                continue

            for call in calls:
                name = call["function"]["name"]
                raw = call["function"].get("arguments") or "{}"
                try:
                    args = json.loads(raw) if isinstance(raw, str) else raw
                    if not isinstance(args, dict):
                        raise ValueError("arguments must be a JSON object")
                except (json.JSONDecodeError, ValueError) as e:
                    messages.append(_tool_result(call, f"ERROR: arguments are not valid JSON ({e})."))
                    continue
                if name == SUBMIT and validator is not None:
                    args = _unwrap(args)
                    errors = _errors(validator, args)
                    if not errors:
                        return Outcome(args, model_used, turn, *usage)
                    messages.append(_tool_result(call, f"ERROR: result rejected, fix and resubmit:\n{errors}"))
                    continue
                try:
                    out = self.toolbox.call(name, args)
                except ToolError as e:
                    out = f"ERROR: {e}"
                except Exception as e:  # a tool bug must not kill the run
                    out = f"ERROR: {type(e).__name__}: {e}"
                self.log(f"  tool {name} {_brief(args)} -> {out.splitlines()[0][:100] if out else ''}")
                messages.append(_tool_result(call, out))
        raise AgentFailed(f"{role}: no final answer within {max_turns} turns.")

    # --------------------------------------------------------------- chat call
    def _chat(self, messages, tools, models, usage) -> tuple[dict, str]:
        check_free_models(self.s, models)
        chain = [m for m in models if m not in self.dead_models] or list(models)
        last = ""
        for model in chain:
            for attempt in range(1, self.s.max_retries_per_model + 1):
                try:
                    kwargs: dict[str, Any] = dict(
                        model=model, messages=messages, temperature=self.s.temperature,
                        max_tokens=self.s.max_output_tokens,
                    )
                    if self.s.reasoning:
                        kwargs["extra_body"] = {"reasoning": dict(self.s.reasoning)}
                    if tools:
                        kwargs["tools"] = tools
                        kwargs["tool_choice"] = "auto"
                    if self.s.stream and model not in self.no_stream:
                        msg, pt, ct = self._streamed(kwargs, model)
                    else:
                        msg, pt, ct = self._plain(kwargs)
                    usage[0] += pt
                    usage[1] += ct
                    if self.on_usage:
                        try:
                            self.on_usage(model, pt, ct)
                        except Exception:
                            pass  # accounting must never break an agent run
                    return msg, model
                except Exception as e:  # classify without depending on one SDK's classes
                    kind, wait = _classify(e)
                    last = f"{model}: {type(e).__name__}: {str(e)[:300]}"
                    if self.s.stream and model not in self.no_stream and "stream" in str(e).lower() \
                            and kind in ("fatal_model", "fatal"):
                        self.no_stream.add(model)  # the server can't stream: ask again without it
                        self.log(f"  {model} does not stream ({str(e)[:120]}); using plain requests")
                        continue
                    self.log(f"  llm error ({kind}, attempt {attempt}) {last}")
                    if kind == "fatal_model":
                        self.dead_models.add(model)
                        break
                    if kind == "fatal":
                        raise AgentFailed(last) from e
                    time.sleep(wait * attempt)
            else:
                # Retries exhausted on this model (rate limits); try the next one.
                continue
        raise AgentFailed(f"all models failed; last error: {last}")

    def _plain(self, kwargs: dict) -> tuple[dict, int, int]:
        resp = self.client.chat.completions.create(**kwargs)
        return _from_response(resp)

    def _streamed(self, kwargs: dict, model: str) -> tuple[dict, int, int]:
        """One streamed reply, put together from its chunks. Raises _Transient when no output arrives
        for idle_timeout_s (the HTTP read timeout covers a silent connection, the check below a stream
        that sends only empty chunks) or the reply takes longer than request_timeout_s in total."""
        kwargs = dict(kwargs, stream=True, stream_options={"include_usage": True},
                      timeout=self.s.idle_timeout_s)
        stream = self.client.chat.completions.create(**kwargs)
        if getattr(stream, "choices", None) is not None:  # the server ignored stream=True
            return _from_response(stream)
        content: list[str] = []
        calls: dict[int, dict] = {}
        pt = ct = 0
        start = last = time.monotonic()
        finish, thought = None, 0
        # Wall-clock watchdog: keep-alive comments (": PROCESSING") reset the HTTP read timeout but never
        # reach this loop, so without it a queued or stuck reply could hold the run forever.
        fired = threading.Event()

        def _kill() -> None:
            fired.set()
            try:
                stream.close()
            except Exception:
                pass

        watchdog = threading.Timer(self.s.stream_wall_s, _kill)
        watchdog.daemon = True
        watchdog.start()
        try:
          try:
            for chunk in stream:
                now = time.monotonic()
                usage = getattr(chunk, "usage", None)
                if usage:
                    pt = getattr(usage, "prompt_tokens", 0) or pt
                    ct = getattr(usage, "completion_tokens", 0) or ct
                for choice in getattr(chunk, "choices", None) or []:
                    finish = getattr(choice, "finish_reason", None) or finish
                    delta = getattr(choice, "delta", None)
                    if delta is None:
                        continue
                    if getattr(delta, "reasoning", None) or getattr(delta, "reasoning_content", None):
                        thought += len(getattr(delta, "reasoning", None) or getattr(delta, "reasoning_content", "") or "")
                        last = now  # a reasoning model thinking out loud is alive, not idle
                    if getattr(delta, "content", None):
                        content.append(delta.content)
                        last = now
                    for tc in getattr(delta, "tool_calls", None) or []:
                        idx = getattr(tc, "index", None)
                        slot = calls.setdefault(len(calls) if idx is None else idx,
                                                {"id": "", "type": "function",
                                                 "function": {"name": "", "arguments": ""}})
                        if getattr(tc, "id", None):
                            slot["id"] = tc.id
                        fn = getattr(tc, "function", None)
                        if fn is not None:
                            if getattr(fn, "name", None) and not slot["function"]["name"]:
                                slot["function"]["name"] = fn.name
                            if getattr(fn, "arguments", None):
                                slot["function"]["arguments"] += fn.arguments
                        last = now
                if now - last > self.s.idle_timeout_s:
                    raise _Transient(f"no output for {self.s.idle_timeout_s:.0f}s; reply abandoned")
                if now - start > self.s.request_timeout_s:
                    raise _Transient(f"reply took over {self.s.request_timeout_s:.0f}s; abandoned")
          except Exception as e:
            if fired.is_set():
                raise _Transient(f"no complete reply within {self.s.stream_wall_s:.0f}s; abandoned") from e
            raise
        finally:
            watchdog.cancel()
            close = getattr(stream, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        if fired.is_set():
            raise _Transient(f"no complete reply within {self.s.stream_wall_s:.0f}s; abandoned")
        text = "".join(content)
        if not text and not calls:
            raise _Transient(f"empty streamed response (finish_reason={finish}, reasoning chars={thought})")
        msg: dict[str, Any] = {"role": "assistant", "content": text}
        if calls:
            msg["tool_calls"] = [calls[i] for i in sorted(calls)]
        if not ct:  # no usage chunk from this server: estimate (~4 characters a token)
            ct = (len(text) + sum(len(c["function"]["arguments"]) for c in calls.values())) // 4
        return msg, pt, ct

    # ---------------------------------------------------------- context size
    def _fit_context(self, messages: list[dict]) -> None:
        def size() -> int:
            return sum(len(str(m.get("content") or "")) + len(json.dumps(m.get("tool_calls") or ""))
                       for m in messages)

        if size() <= self.s.max_context_chars:
            return
        # Trim old tool outputs first (keep the system prompt, task and the last 6 messages).
        for m in messages[2:-6]:
            if m["role"] == "tool" and len(m.get("content") or "") > 300:
                m["content"] = m["content"][:300] + "\n[older output trimmed to save context]"
                if size() <= self.s.max_context_chars:
                    return


class _Transient(Exception):
    pass


def _classify(e: Exception) -> tuple[str, float]:
    status = getattr(e, "status_code", None) or getattr(getattr(e, "response", None), "status_code", None)
    text = str(e).lower()
    if isinstance(e, _Transient):
        return "transient", 5
    if status == 429 or "rate limit" in text:
        retry_after = 20.0
        try:
            retry_after = float(e.response.headers.get("retry-after", retry_after))  # type: ignore[attr-defined]
        except Exception:
            pass
        return "rate_limited", min(max(retry_after, 5.0), 60.0)
    if status in (400, 404, 422) and ("tool" in text or "not found" in text or "no endpoints" in text
                                      or "not a valid model" in text or "does not support" in text):
        return "fatal_model", 0
    if status in (401, 403):
        return "fatal", 0
    if status is None or status >= 500 or status == 408:
        return "transient", 5
    return "fatal_model", 0


# ----------------------------------------------------------------- helpers

def _submit_spec(schema: dict) -> dict:
    return {
        "type": "function",
        "function": {
            "name": SUBMIT,
            "description": "Submit your final answer. Call this once, at the end.",
            "parameters": _relaxed(schema),
        },
    }


def _relaxed(schema: Any) -> Any:
    """Same schema without additionalProperties:false (many open models add stray keys)."""
    s = copy.deepcopy(schema)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            node.pop("additionalProperties", None)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(s)
    return s


def _validator(schema: dict):
    return jsonschema.Draft202012Validator(_relaxed(schema))


def _errors(validator, data: Any) -> str:
    errs = sorted(validator.iter_errors(data), key=lambda e: list(e.path))
    lines = [f"- {'/'.join(str(p) for p in e.path) or '(top level)'}: {e.message[:200]}" for e in errs[:10]]
    return "\n".join(lines)


def _unwrap(args: dict) -> dict:
    """Some models wrap the answer: {"result": {...}} or {"arguments": "{...}"}."""
    if len(args) == 1:
        (k, v), = args.items()
        if k in ("result", "answer", "arguments", "output", "data"):
            if isinstance(v, str):
                parsed = extract_json(v)
                if isinstance(parsed, dict):
                    return parsed
            if isinstance(v, dict):
                return v
    return args


JSON_BLOCK = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


def extract_json(text: str) -> Any:
    if not text:
        return None
    candidates = [m.group(1) for m in JSON_BLOCK.finditer(text)]
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start:end + 1])
    for c in candidates:
        try:
            return json.loads(c)
        except json.JSONDecodeError:
            continue
    return None


def _from_response(resp: Any) -> tuple[dict, int, int]:
    if not getattr(resp, "choices", None):
        raise _Transient(f"empty response: {getattr(resp, 'error', '')}")
    pt = (resp.usage.prompt_tokens or 0) if getattr(resp, "usage", None) else 0
    ct = (resp.usage.completion_tokens or 0) if getattr(resp, "usage", None) else 0
    return _as_dict(resp.choices[0].message), pt, ct


def _as_dict(message: Any) -> dict:
    if isinstance(message, dict):
        return message
    if hasattr(message, "model_dump"):
        return message.model_dump(exclude_none=True)
    return {"role": "assistant", "content": getattr(message, "content", "")}


def _assistant_entry(msg: dict) -> dict:
    """History entry for the assistant turn. Gives every tool call an id (some servers omit them),
    so the tool results that follow can refer to it."""
    entry: dict[str, Any] = {"role": "assistant", "content": msg.get("content") or ""}
    calls = msg.get("tool_calls") or []
    for i, c in enumerate(calls):
        if not c.get("id"):
            c["id"] = f"call_{i}"
    if calls:
        entry["tool_calls"] = [
            {"id": c["id"], "type": "function",
             "function": {"name": c["function"]["name"], "arguments": c["function"].get("arguments") or "{}"}}
            for c in calls
        ]
    return entry


def _tool_result(call: dict, content: str) -> dict:
    return {"role": "tool", "tool_call_id": call.get("id") or "call_0", "content": content}


def _brief(args: dict) -> str:
    for k in ("path", "pattern", "command"):
        if k in args:
            return f"{k}={str(args[k])[:80]!r}"
    return ""
