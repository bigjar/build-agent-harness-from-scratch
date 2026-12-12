"""Chapter 13: Observability — Trace Ledger, Record/Replay & Loop Circuit Breaker."""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import time
from typing import Any

from .protocol import Event, EventType, Message, ToolCall, Usage
from .provider import ModelProvider, ModelResponse


@dataclass
class TraceSummary:
    turn_id: str
    steps: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    usage: Usage = field(default_factory=Usage)
    events_count: int = 0


class TraceCollector:
    """Consumes AgentLoop events into structured telemetry spans & cost ledgers."""

    def __init__(self) -> None:
        self.events: list[Event] = []
        self.turns: dict[str, TraceSummary] = {}

    def on_event(self, event: Event) -> None:
        self.events.append(event)
        summary = self.turns.setdefault(event.turn_id, TraceSummary(turn_id=event.turn_id))
        summary.events_count += 1
        if event.type == EventType.STEP_STARTED:
            summary.steps += 1
        elif event.type == EventType.TOOL_CALL_STARTED:
            summary.tool_calls += 1
        elif event.type == EventType.TOOL_CALL_FINISHED and not event.payload.get("ok", True):
            summary.tool_errors += 1

    def export_jsonl(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as fh:
            for e in self.events:
                fh.write(
                    json.dumps(
                        {
                            "seq": e.seq,
                            "ts": e.timestamp,
                            "turn_id": e.turn_id,
                            "type": e.type.value,
                            "payload": e.payload,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )


class RecordReplayProvider:
    """Records live LLM responses to a cassette file and replays them deterministically offline."""

    def __init__(
        self,
        cassette_path: Path,
        *,
        mode: str = "replay",  # "record" | "replay"
        inner: ModelProvider | None = None,
    ) -> None:
        if mode not in ("record", "replay"):
            raise ValueError(f"Invalid mode: {mode}")
        self.cassette_path = cassette_path
        self.mode = mode
        self.inner = inner
        self._records: list[dict[str, Any]] = []
        self._cursor = 0
        if mode == "replay" and cassette_path.is_file():
            self._records = json.loads(cassette_path.read_text(encoding="utf-8"))

    @staticmethod
    def _request_fingerprint(
        messages: Sequence[Message], tools: Sequence[dict[str, Any]]
    ) -> str:
        payload = {
            "messages": [m.to_dict() for m in messages],
            "tools": sorted(tools, key=lambda t: t.get("name", "")),
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()[:16]

    async def complete(
        self,
        messages: Sequence[Message],
        tools: Sequence[dict[str, Any]] = (),
        *,
        reasoning_effort: str | None = None,
        on_text_delta: Any = None,
    ) -> ModelResponse:
        fp = self._request_fingerprint(messages, tools)
        if self.mode == "record":
            assert self.inner is not None, "Record mode requires an inner provider."
            resp = await self.inner.complete(
                messages, tools, reasoning_effort=reasoning_effort
            )
            self._records.append(
                {
                    "fingerprint": fp,
                    "recorded_at": time.time(),
                    "text": resp.text,
                    "tool_calls": [tc.to_dict() for tc in resp.tool_calls],
                    "usage": {
                        "input_tokens": resp.usage.input_tokens,
                        "cached_input_tokens": resp.usage.cached_input_tokens,
                        "output_tokens": resp.usage.output_tokens,
                    },
                    "model": resp.model,
                }
            )
            self.cassette_path.parent.mkdir(parents=True, exist_ok=True)
            self.cassette_path.write_text(
                json.dumps(self._records, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            return resp

        if self._cursor >= len(self._records):
            raise RuntimeError("Replay cassette exhausted before agent terminated.")
        rec = self._records[self._cursor]
        self._cursor += 1
        if rec["fingerprint"] != fp:
            raise AssertionError(
                f"Replay drift at call #{self._cursor}: expected fingerprint "
                f"{rec['fingerprint']}, got {fp}. Prompt or tool ordering changed!"
            )
        u = rec.get("usage", {})
        return ModelResponse(
            text=rec.get("text", ""),
            tool_calls=[
                ToolCall(id=tc["id"], name=tc["name"], arguments=tc.get("arguments", {}))
                for tc in rec.get("tool_calls", [])
            ],
            usage=Usage(
                input_tokens=u.get("input_tokens", 0),
                cached_input_tokens=u.get("cached_input_tokens", 0),
                output_tokens=u.get("output_tokens", 0),
            ),
            model=rec.get("model", "replay"),
        )


class LoopGuard:
    """Detects doom-loops (repeated identical failing tool calls) and trips a circuit breaker."""

    def __init__(self, *, max_identical_calls: int = 3, window_size: int = 8) -> None:
        self.max_identical_calls = max_identical_calls
        self._recent: deque[str] = deque(maxlen=window_size)

    def observe(self, call: ToolCall, *, ok: bool) -> bool:
        """Return True if a doom-loop circuit breaker should trip."""
        sig = hashlib.sha256(
            json.dumps(
                {"name": call.name, "args": call.arguments, "ok": ok}, sort_keys=True
            ).encode()
        ).hexdigest()[:16]
        self._recent.append(sig)
        return self._recent.count(sig) >= self.max_identical_calls
