"""Chapter 11: Extensibility — MCP Bridge, Progressive Skills, Hooks & Lazy Tool Index."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
from typing import Any

from .protocol import ToolCall, ToolResult
from .tools import ToolRegistry, ToolSpec


@dataclass(frozen=True)
class SkillDoc:
    """Progressive-disclosure skill: tiny metadata always visible, full body loaded on demand."""

    name: str
    description: str
    instructions: str
    tags: tuple[str, ...] = ()


class SkillRegistry:
    def __init__(self) -> None:
        self._skills: dict[str, SkillDoc] = {}

    def register(self, skill: SkillDoc) -> None:
        self._skills[skill.name] = skill

    def catalog_prompt(self) -> str:
        """Compact index injected into system/developer prompt (~20 tokens/skill)."""
        lines = ["Available skills (call load_skill(name) only when relevant):"]
        for name in sorted(self._skills):
            s = self._skills[name]
            lines.append(f"- {s.name}: {s.description}")
        return "\n".join(lines)

    def load(self, name: str) -> str:
        if name not in self._skills:
            raise KeyError(f"Unknown skill '{name}'. Available: {sorted(self._skills)}")
        return self._skills[name].instructions


@dataclass
class HookDecision:
    allow: bool = True
    modified_args: dict[str, Any] | None = None
    reason: str = ""


PreToolHook = Callable[[ToolCall], HookDecision]
PostToolHook = Callable[[ToolCall, ToolResult], ToolResult]


class HookManager:
    """Deterministic lifecycle interceptors (never trust the LLM for invariants)."""

    def __init__(self) -> None:
        self._pre_hooks: list[PreToolHook] = []
        self._post_hooks: list[PostToolHook] = []

    def add_pre_tool_hook(self, fn: PreToolHook) -> None:
        self._pre_hooks.append(fn)

    def add_post_tool_hook(self, fn: PostToolHook) -> None:
        self._post_hooks.append(fn)

    def run_pre(self, call: ToolCall) -> tuple[bool, ToolCall, str]:
        current = call
        for hook in self._pre_hooks:
            decision = hook(current)
            if not decision.allow:
                return False, current, decision.reason or "blocked by pre-tool hook"
            if decision.modified_args is not None:
                current = ToolCall(
                    id=current.id, name=current.name, arguments=decision.modified_args
                )
        return True, current, ""

    def run_post(self, call: ToolCall, result: ToolResult) -> ToolResult:
        current = result
        for hook in self._post_hooks:
            current = hook(call, current)
        return current


@dataclass(frozen=True)
class MCPToolDef:
    server: str
    name: str
    description: str
    input_schema: dict[str, Any]
    read_only: bool = True


class InMemoryMCPServer:
    """Minimal MCP-compatible server adapter demonstrating namespaced tool discovery."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._defs: dict[str, MCPToolDef] = {}
        self._handlers: dict[str, Callable[[dict[str, Any]], str]] = {}

    def expose(
        self,
        name: str,
        description: str,
        input_schema: dict[str, Any],
        handler: Callable[[dict[str, Any]], str],
        *,
        read_only: bool = True,
    ) -> None:
        self._defs[name] = MCPToolDef(
            server=self.name,
            name=name,
            description=description,
            input_schema=input_schema,
            read_only=read_only,
        )
        self._handlers[name] = handler

    def list_tools(self) -> list[MCPToolDef]:
        return [self._defs[k] for k in sorted(self._defs)]

    def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        return self._handlers[name](arguments)

    def handle_jsonrpc_line(self, raw_line: str) -> str:
        """Process one STDIO/HTTP MCP JSON-RPC 2.0 request line (`initialize`, `tools/list`, `tools/call`)."""
        req = json.loads(raw_line)
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}
        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": "2025-03-26",
                "serverInfo": {"name": self.name, "version": "0.1.0"},
                "capabilities": {"tools": {}},
            }
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": t.name,
                        "description": t.description,
                        "inputSchema": t.input_schema,
                    }
                    for t in self.list_tools()
                ]
            }
        elif method == "tools/call":
            out = self.call_tool(params["name"], params.get("arguments") or {})
            result = {"content": [{"type": "text", "text": out}], "isError": False}
        else:
            return json.dumps(
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown method: {method}"}},
                ensure_ascii=False,
            )
        return json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}, ensure_ascii=False)


class LazyToolIndex:
    """Prevents tool-schema context explosion when connecting 50+ MCP tools."""

    def __init__(self) -> None:
        self._deferred: dict[str, ToolSpec] = {}

    def register_mcp_server(self, server: InMemoryMCPServer) -> list[str]:
        registered: list[str] = []
        for tdef in server.list_tools():
            fqname = f"mcp__{server.name}__{tdef.name}"
            spec = ToolSpec(
                name=fqname,
                description=f"[MCP:{server.name}] {tdef.description}",
                parameters=tdef.input_schema,
                handler=lambda args, srv=server, tn=tdef.name: srv.call_tool(tn, args),
                read_only=tdef.read_only,
            )
            self._deferred[fqname] = spec
            registered.append(fqname)
        return registered

    def search(self, keyword: str, *, limit: int = 5) -> list[str]:
        kw = keyword.lower()
        hits = [
            name
            for name, spec in sorted(self._deferred.items())
            if kw in name.lower() or kw in spec.description.lower()
        ]
        return hits[:limit]

    def activate(self, names: list[str], registry: ToolRegistry) -> list[str]:
        activated: list[str] = []
        for name in names:
            if name in self._deferred:
                registry.register(self._deferred[name])
                activated.append(name)
        return activated
