"""Chapter 3: ModelProvider abstraction, Retry/Backoff, and Prompt Cache Economics."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
import hashlib
import json
import random
from typing import Any, Protocol
import urllib.error
import urllib.request

from .protocol import Message, ToolCall, Usage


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
    ) -> ModelResponse:
        # Enforce deterministic tool ordering so callers cannot accidentally bust KV cache
        sorted_tools = sorted(tools, key=lambda t: t.get("name", ""))
        est_in, est_cached, _ = self.cache_tracker.observe(messages, sorted_tools)

        last_err: Exception | None = None
        for attempt in range(self.max_retries + 1):
            self.attempts += 1
            try:
                resp = await self.inner.complete(
                    messages, sorted_tools, reasoning_effort=reasoning_effort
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
    ) -> ModelResponse:
        self.calls.append(
            {
                "messages": [m.to_dict() for m in messages],
                "tools": list(tools),
                "reasoning_effort": reasoning_effort,
            }
        )
        if not self._queue:
            return ModelResponse(text="Done.", usage=Usage(input_tokens=10, output_tokens=2))
        nxt = self._queue.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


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

    async def complete(
        self,
        messages: Sequence[Message],
        tools: Sequence[dict[str, Any]] = (),
        *,
        reasoning_effort: str | None = None,
    ) -> ModelResponse:
        payload = self._build_payload(messages, tools, reasoning_effort)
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
