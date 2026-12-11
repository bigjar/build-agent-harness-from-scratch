"""Chapter 15: Production Deployment — Client-Server JSON-RPC Protocol & Model Router."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
from typing import Any
import uuid

from .loop import AgentLoop, LoopConfig
from .provider import ModelProvider
from .tools import ToolRegistry


@dataclass(frozen=True)
class RoutingDecision:
    tier: str  # "fast" | "balanced" | "deep_reasoning"
    model_name: str
    reasoning_effort: str


class ModelRouter:
    """Routes subtasks to the cheapest model tier that reliably solves them."""

    def choose(
        self,
        *,
        task_kind: str,
        estimated_tokens: int = 0,
        previous_failures: int = 0,
    ) -> RoutingDecision:
        if previous_failures >= 2 or task_kind in ("architecture", "hard_bug", "security_audit"):
            return RoutingDecision("deep_reasoning", "reasoning-pro", "high")
        if task_kind in ("search_summary", "commit_msg", "compaction") and estimated_tokens < 32_000:
            return RoutingDecision("fast", "fast-mini", "low")
        return RoutingDecision("balanced", "coding-standard", "medium")


class HarnessServer:
    """Transport-agnostic JSON-RPC 2.0 / NDJSON server (powers CLI, IDE, Web & CI Headless).

    Modeled after Codex app-server: clients send line-delimited JSON requests
    ('session.create', 'turn.run', 'session.history', 'session.close') and receive
    structured JSON responses + event lists.
    """

    def __init__(
        self,
        provider_factory: Callable[[], ModelProvider],
        registry_factory: Callable[[], ToolRegistry],
        default_config: LoopConfig | None = None,
    ) -> None:
        self._provider_factory = provider_factory
        self._registry_factory = registry_factory
        self._default_config = default_config or LoopConfig()
        self._sessions: dict[str, AgentLoop] = {}

    async def handle_json_line(self, line: str) -> str:
        req = json.loads(line)
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}
        try:
            result = await self._dispatch(method, params)
            return json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}, ensure_ascii=False)
        except Exception as exc:
            return json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": str(exc)},
                },
                ensure_ascii=False,
            )

    async def _dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "session.create":
            sid = params.get("session_id") or f"sess_{uuid.uuid4().hex[:8]}"
            self._sessions[sid] = AgentLoop(
                provider=self._provider_factory(),
                registry=self._registry_factory(),
                config=self._default_config,
            )
            return {"session_id": sid}

        if method == "turn.run":
            sid = params["session_id"]
            loop = self._sessions[sid]
            res = await loop.run_turn(params["input"])
            return {
                "turn_id": res.turn_id,
                "status": res.status,
                "final_text": res.final_text,
                "steps": res.steps,
                "usage": {
                    "input_tokens": res.usage.input_tokens,
                    "cached_input_tokens": res.usage.cached_input_tokens,
                    "output_tokens": res.usage.output_tokens,
                },
                "events": [
                    {"seq": e.seq, "type": e.type.value, "payload": e.payload}
                    for e in res.events
                ],
            }

        if method == "session.history":
            sid = params["session_id"]
            loop = self._sessions[sid]
            return {"messages": [m.to_dict() for m in loop.history]}

        if method == "session.close":
            sid = params["session_id"]
            existed = self._sessions.pop(sid, None) is not None
            return {"closed": existed}

        raise ValueError(f"Unknown RPC method: {method}")
