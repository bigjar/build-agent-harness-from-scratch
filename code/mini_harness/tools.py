"""Chapter 4: ACI Tool Registry, Parallel Read-Only Scheduling, Truncation & Recovery."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .protocol import ToolCall, ToolResult

ToolHandler = Callable[[dict[str, Any]], str | Awaitable[str]]


def truncate_aci_output(text: str, *, max_chars: int = 8000) -> tuple[str, bool]:
    """Keep head + tail of tool output so the model sees both setup and final error.

    Pure head-only truncation hides stack trace roots; head+tail preserves context
    and tells the model exactly how many characters were omitted.
    """
    if len(text) <= max_chars:
        return text, False
    head_len = int(max_chars * 0.45)
    tail_len = max_chars - head_len
    omitted = len(text) - head_len - tail_len
    marker = f"\n\n... [ACI truncated {omitted} chars; narrow query or use line ranges] ...\n\n"
    return text[:head_len] + marker + text[-tail_len:], True


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler
    read_only: bool = True
    max_output_chars: int = 8000

    def schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }


class ToolRegistry:
    """Manages tools, validates arguments, schedules batches, and formats ACI errors."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def schemas(self) -> list[dict[str, Any]]:
        # Always sorted alphabetically to preserve Prompt Cache prefix stability!
        return [self._tools[k].schema() for k in sorted(self._tools)]

    @staticmethod
    def _validate_args(spec: ToolSpec, args: dict[str, Any]) -> str | None:
        if not isinstance(args, dict):
            return f"Arguments must be a JSON object, got {type(args).__name__}."
        required = spec.parameters.get("required", [])
        missing = [r for r in required if r not in args]
        if missing:
            return f"Missing required parameter(s): {', '.join(missing)}."
        return None

    async def execute_one(self, call: ToolCall) -> ToolResult:
        spec = self._tools.get(call.name)
        if spec is None:
            available = ", ".join(sorted(self._tools)) or "(none)"
            return ToolResult(
                call_id=call.id,
                name=call.name,
                ok=False,
                error_code="unknown_tool",
                output=(
                    f"ERROR [unknown_tool]: Tool '{call.name}' is not registered. "
                    f"Available tools: {available}. Please pick a valid tool."
                ),
            )

        validation_err = self._validate_args(spec, call.arguments)
        if validation_err is not None:
            return ToolResult(
                call_id=call.id,
                name=call.name,
                ok=False,
                error_code="invalid_arguments",
                output=(
                    f"ERROR [invalid_arguments] for '{call.name}': {validation_err} "
                    f"Check the tool schema and retry with valid arguments."
                ),
            )

        try:
            raw = spec.handler(call.arguments)
            output = await raw if asyncio.iscoroutine(raw) else str(raw)
        except Exception as exc:  # Tool errors become structured feedback, not crashes!
            return ToolResult(
                call_id=call.id,
                name=call.name,
                ok=False,
                error_code=type(exc).__name__,
                output=(
                    f"ERROR [{type(exc).__name__}] in '{call.name}': {exc}\n"
                    f"Hint: inspect inputs or file state before retrying."
                ),
            )

        trimmed, was_truncated = truncate_aci_output(
            output, max_chars=spec.max_output_chars
        )
        return ToolResult(
            call_id=call.id,
            name=call.name,
            ok=True,
            output=trimmed,
            truncated=was_truncated,
        )

    async def execute_batch(
        self, calls: Sequence[ToolCall], *, parallel_readonly: bool = True
    ) -> list[ToolResult]:
        """Partition consecutive read-only calls for parallel execution, keeping writes serial.

        Preserves exact input order in the returned ToolResult list.
        """
        if not calls:
            return []
        if not parallel_readonly:
            return [await self.execute_one(c) for c in calls]

        results: list[ToolResult] = []
        idx = 0
        while idx < len(calls):
            spec = self._tools.get(calls[idx].name)
            if spec is not None and spec.read_only:
                # Collect contiguous run of read-only calls
                batch: list[ToolCall] = []
                while idx < len(calls):
                    s = self._tools.get(calls[idx].name)
                    if s is not None and s.read_only:
                        batch.append(calls[idx])
                        idx += 1
                    else:
                        break
                batch_res = await asyncio.gather(*(self.execute_one(c) for c in batch))
                results.extend(batch_res)
            else:
                # Mutating or unknown tool executes strictly serially as a barrier
                results.append(await self.execute_one(calls[idx]))
                idx += 1
        return results
