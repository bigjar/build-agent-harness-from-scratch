"""Chapter 3: ModelProvider abstraction, Retry/Backoff, and Prompt Cache Economics."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
import hashlib
import json
import random
from typing import Any, Protocol
import urllib.error
import urllib.request

from .protocol import Message, ToolCall, Usage

TextDeltaCallback = Callable[[str], None]


@dataclass
class _ToolCallAccumulator:
    id: str = ""
    name: str = ""
    arg_chunks: list[str] = field(default_factory=list)


class SSEStreamAssembler:
    """Reassembles OpenAI-compatible Server-Sent Events (SSE) into a ModelResponse.

    Handles the classic real-world streaming pitfalls:
    1. Multi-tool interleaved chunks keyed by `delta.tool_calls[*].index`;
    2. Tool arguments split arbitrarily across TCP/SSE frames (e.g. '{"pa' + 'th": ...}');
    3. Final usage-only chunk (`choices: []`) when `stream_options.include_usage=true`;
    4. Malformed partial JSON arguments when a stream truncates mid-tool-call.
    """

    def __init__(self, *, model: str = "unknown") -> None:
        self.model = model
        self._text_parts: list[str] = []
        self._tool_acc: dict[int, _ToolCallAccumulator] = {}
        self._usage = Usage()
        self._finish_reason = "stop"
        self.done = False

    def feed_sse_line(
        self, line: str, *, on_text_delta: TextDeltaCallback | None = None
    ) -> str | None:
        """Feed one raw SSE line (e.g. 'data: {...}'). Returns text delta if any."""
        stripped = line.strip()
        if not stripped or stripped.startswith(":") or not stripped.startswith("data:"):
            return None
        payload_str = stripped[5:].strip()
        if payload_str == "[DONE]":
            self.done = True
            return None

        chunk = json.loads(payload_str)
        if "model" in chunk:
            self.model = chunk["model"]

        # Usage may arrive on a trailing chunk with empty choices
        raw_usage = chunk.get("usage")
        if raw_usage:
            cached = (raw_usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
            self._usage = Usage(
                input_tokens=raw_usage.get("prompt_tokens", 0),
                cached_input_tokens=cached,
                output_tokens=raw_usage.get("completion_tokens", 0),
            )

        choices = chunk.get("choices") or []
        if not choices:
            return None
        choice = choices[0]
        if choice.get("finish_reason"):
            self._finish_reason = choice["finish_reason"]

        delta = choice.get("delta") or {}
        text_delta = delta.get("content")
        if text_delta:
            self._text_parts.append(text_delta)
            if on_text_delta is not None:
                on_text_delta(text_delta)

        for tc_delta in delta.get("tool_calls") or []:
            idx = int(tc_delta.get("index", 0))
            acc = self._tool_acc.setdefault(idx, _ToolCallAccumulator())
            if tc_delta.get("id"):
                acc.id = tc_delta["id"]
            fn = tc_delta.get("function") or {}
            if fn.get("name"):
                acc.name += fn["name"]
            if fn.get("arguments"):
                acc.arg_chunks.append(fn["arguments"])

        return text_delta

    def feed_lines(
        self, lines: Iterable[str], *, on_text_delta: TextDeltaCallback | None = None
    ) -> "ModelResponse":
        for line in lines:
            self.feed_sse_line(line, on_text_delta=on_text_delta)
        return self.finalize()

    def finalize(self) -> "ModelResponse":
        tool_calls: list[ToolCall] = []
        for idx in sorted(self._tool_acc):
            acc = self._tool_acc[idx]
            raw_args = "".join(acc.arg_chunks).strip() or "{}"
            try:
                parsed_args = json.loads(raw_args)
                if not isinstance(parsed_args, dict):
                    parsed_args = {"_raw_value": parsed_args}
            except json.JSONDecodeError as exc:
                # Surface broken JSON cleanly to ToolRegistry so the model can self-heal!
                parsed_args = {"_json_parse_error": str(exc), "_raw_arguments": raw_args}
            tool_calls.append(
                ToolCall(
                    id=acc.id or f"call_{idx}",
                    name=acc.name,
                    arguments=parsed_args,
                )
            )
        return ModelResponse(
            text="".join(self._text_parts),
            tool_calls=tool_calls,
            usage=self._usage,
            model=self.model,
            finish_reason=self._finish_reason,
        )


@dataclass
class ModelResponse:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    model: str = "mock-model"
    finish_reason: str = "stop"
    reasoning_summary: str = ""


class TransientProviderError(RuntimeError):
    """Retryable error such as HTTP 429 / 502 / 503 or network timeout."""


class ModelProvider(Protocol):
    async def complete(
        self,
        messages: Sequence[Message],
        tools: Sequence[dict[str, Any]] = (),
        *,
        reasoning_effort: str | None = None,
        on_text_delta: TextDeltaCallback | None = None,
    ) -> ModelResponse: ...


def estimate_tokens(text: str) -> int:
    """Fast heuristic token estimator (~3.5 chars/token for mixed code/CN/EN)."""
    if not text:
        return 0
    return max(1, int(len(text) / 3.5))


class PromptCacheTracker:
    """Measures exact prefix-match stability across turns (simulating KV Prefix Cache).

    Why this matters:
    If the static prefix (system prompt + sorted tool definitions + prior turns)
    changes even by 1 byte (e.g. injecting a live timestamp into the system prompt),
    prefix cache matching breaks at that exact index and all subsequent tokens
    are billed at full uncached input price.
    """

    def __init__(self, *, input_price_per_m: float = 3.0, cache_discount: float = 0.1) -> None:
        self._last_blocks: list[tuple[str, int]] = []  # (sha256_hash, token_count)
        self.input_price_per_m = input_price_per_m
        self.cache_discount = cache_discount
        self.total_input_tokens = 0
        self.total_cached_tokens = 0

    @staticmethod
    def _serialize_blocks(
        messages: Sequence[Message], tools: Sequence[dict[str, Any]]
    ) -> list[tuple[str, int]]:
        blocks: list[tuple[str, int]] = []
        # Tools are part of the prefix sent before/with system prompt in modern APIs.
        # Sorting by tool name keeps the prefix deterministic!
        if tools:
            tools_blob = json.dumps(list(tools), sort_keys=True, ensure_ascii=False)
            blocks.append(
                (hashlib.sha256(tools_blob.encode()).hexdigest(), estimate_tokens(tools_blob))
            )
        for msg in messages:
            blob = json.dumps(msg.to_dict(), sort_keys=True, ensure_ascii=False)
            blocks.append(
                (hashlib.sha256(blob.encode()).hexdigest(), estimate_tokens(blob))
            )
        return blocks

    def observe(
        self, messages: Sequence[Message], tools: Sequence[dict[str, Any]]
    ) -> tuple[int, int, int]:
        """Return (input_tokens, cached_tokens, divergence_block_index)."""
        cur = self._serialize_blocks(messages, tools)
        matched_tokens = 0
        diverge_idx = 0
        for idx, (h, tok) in enumerate(cur):
            if idx < len(self._last_blocks) and self._last_blocks[idx][0] == h:
                matched_tokens += tok
                diverge_idx = idx + 1
            else:
                break
        total_tok = sum(tok for _, tok in cur)
        self._last_blocks = cur
        self.total_input_tokens += total_tok
        self.total_cached_tokens += matched_tokens
        return total_tok, matched_tokens, diverge_idx

    @property
    def overall_hit_rate(self) -> float:
        if self.total_input_tokens == 0:
            return 0.0
        return self.total_cached_tokens / self.total_input_tokens

    def estimated_input_cost_usd(self) -> float:
        uncached = self.total_input_tokens - self.total_cached_tokens
        cached = self.total_cached_tokens
        return (
            uncached * self.input_price_per_m
            + cached * self.input_price_per_m * self.cache_discount
        ) / 1_000_000


class RetryingProvider:
    """Wraps any ModelProvider with exponential backoff + jitter and cache tracking."""

    def __init__(
        self,
        inner: ModelProvider,
        *,
        max_retries: int = 3,
        base_delay_sec: float = 0.05,
        cache_tracker: PromptCacheTracker | None = None,
    ) -> None:
        self.inner = inner
        self.max_retries = max_retries
        self.base_delay_sec = base_delay_sec
        self.cache_tracker = cache_tracker or PromptCacheTracker()
        self.attempts = 0

    async def complete(
        self,
        messages: Sequence[Message],
        tools: Sequence[dict[str, Any]] = (),
        *,
        reasoning_effort: str | None = None,
        on_text_delta: TextDeltaCallback | None = None,
    ) -> ModelResponse:
        # Enforce deterministic tool ordering so callers cannot accidentally bust KV cache
        sorted_tools = sorted(tools, key=lambda t: t.get("name", ""))
        est_in, est_cached, _ = self.cache_tracker.observe(messages, sorted_tools)

        last_err: Exception | None = None
        for attempt in range(self.max_retries + 1):
            self.attempts += 1
            try:
                resp = await self.inner.complete(
                    messages,
                    sorted_tools,
                    reasoning_effort=reasoning_effort,
                    on_text_delta=on_text_delta,
                )
                if resp.usage.input_tokens == 0:
                    resp.usage = Usage(
                        input_tokens=est_in,
                        cached_input_tokens=est_cached,
                        output_tokens=resp.usage.output_tokens or estimate_tokens(resp.text),
                        reasoning_tokens=resp.usage.reasoning_tokens,
                    )
                return resp
            except TransientProviderError as exc:
                last_err = exc
                if attempt == self.max_retries:
                    break
                delay = self.base_delay_sec * (2**attempt) + random.uniform(
                    0, self.base_delay_sec * 0.25
                )
                await asyncio.sleep(delay)
        assert last_err is not None
        raise last_err


class ScriptedProvider:
    """Deterministic offline provider for unit tests and tutorials."""

    def __init__(self, responses: Sequence[ModelResponse | Exception]) -> None:
        self._queue: list[ModelResponse | Exception] = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def complete(
        self,
        messages: Sequence[Message],
        tools: Sequence[dict[str, Any]] = (),
        *,
        reasoning_effort: str | None = None,
        on_text_delta: TextDeltaCallback | None = None,
    ) -> ModelResponse:
        self.calls.append(
            {
                "messages": [m.to_dict() for m in messages],
                "tools": list(tools),
                "reasoning_effort": reasoning_effort,
            }
        )
        if not self._queue:
            resp = ModelResponse(text="Done.", usage=Usage(input_tokens=10, output_tokens=2))
        else:
            nxt = self._queue.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            resp = nxt
        if on_text_delta is not None and resp.text:
            on_text_delta(resp.text)
        return resp


class OpenAICompatibleProvider:
    """Minimal zero-dependency OpenAI Chat Completions HTTP client (stdlib only)."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "gpt-4.1-mini",
        base_url: str = "https://api.openai.com/v1",
        timeout_sec: float = 60.0,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout_sec = timeout_sec

    def _build_payload(
        self,
        messages: Sequence[Message],
        tools: Sequence[dict[str, Any]],
        reasoning_effort: str | None,
    ) -> dict[str, Any]:
        wire_msgs: list[dict[str, Any]] = []
        for m in messages:
            if m.role.value == "tool":
                wire_msgs.append(
                    {
                        "role": "tool",
                        "tool_call_id": m.tool_call_id,
                        "content": m.content,
                    }
                )
            elif m.tool_calls:
                wire_msgs.append(
                    {
                        "role": "assistant",
                        "content": m.content or None,
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {
                                    "name": tc.name,
                                    "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                                },
                            }
                            for tc in m.tool_calls
                        ],
                    }
                )
            else:
                wire_msgs.append({"role": m.role.value, "content": m.content})

        payload: dict[str, Any] = {"model": self.model, "messages": wire_msgs}
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": t.get("parameters", {"type": "object", "properties": {}}),
                    },
                }
                for t in sorted(tools, key=lambda x: x["name"])
            ]
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort
        return payload

    def _sync_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504):
                raise TransientProviderError(f"HTTP {exc.code}: {exc.reason}") from exc
            raise

    def _sync_stream_request(
        self, payload: dict[str, Any], on_text_delta: TextDeltaCallback | None
    ) -> ModelResponse:
        stream_payload = {**payload, "stream": True, "stream_options": {"include_usage": True}}
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(stream_payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
            },
            method="POST",
        )
        assembler = SSEStreamAssembler(model=self.model)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                for raw_line in resp:
                    assembler.feed_sse_line(
                        raw_line.decode("utf-8", errors="replace"),
                        on_text_delta=on_text_delta,
                    )
                return assembler.finalize()
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504):
                raise TransientProviderError(f"HTTP {exc.code}: {exc.reason}") from exc
            raise

    async def complete(
        self,
        messages: Sequence[Message],
        tools: Sequence[dict[str, Any]] = (),
        *,
        reasoning_effort: str | None = None,
        on_text_delta: TextDeltaCallback | None = None,
    ) -> ModelResponse:
        payload = self._build_payload(messages, tools, reasoning_effort)
        if on_text_delta is not None:
            return await asyncio.to_thread(self._sync_stream_request, payload, on_text_delta)
        data = await asyncio.to_thread(self._sync_request, payload)
        choice = data["choices"][0]
        msg = choice["message"]
        tcs: list[ToolCall] = []
        for raw in msg.get("tool_calls") or []:
            fn = raw["function"]
            args = json.loads(fn.get("arguments") or "{}")
            tcs.append(ToolCall(id=raw["id"], name=fn["name"], arguments=args))
        raw_usage = data.get("usage") or {}
        cached = (raw_usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
        usage = Usage(
            input_tokens=raw_usage.get("prompt_tokens", 0),
            cached_input_tokens=cached,
            output_tokens=raw_usage.get("completion_tokens", 0),
        )
        return ModelResponse(
            text=msg.get("content") or "",
            tool_calls=tcs,
            usage=usage,
            model=data.get("model", self.model),
            finish_reason=choice.get("finish_reason", "stop"),
        )
