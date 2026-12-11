"""Chapter 1 & 2 Quickstart: Minimal end-to-end Coding Agent Harness in ~100 lines.

Run offline with zero API keys:
    PYTHONPATH=code python3 code/examples/quickstart_loop.py
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile

from mini_harness.editing import read_file_numbered, search_and_replace
from mini_harness.loop import AgentLoop, LoopConfig
from mini_harness.protocol import Event, ToolCall, Usage
from mini_harness.provider import ModelResponse, RetryingProvider, ScriptedProvider
from mini_harness.tools import ToolRegistry, ToolSpec


async def main() -> None:
    with tempfile.TemporaryDirectory(prefix="mini_harness_demo_") as tmp:
        ws = Path(tmp)
        buggy = ws / "math_utils.py"
        buggy.write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")

        registry = ToolRegistry()
        registry.register(
            ToolSpec(
                name="read_file",
                description="Read a workspace file with line numbers.",
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
                handler=lambda a: read_file_numbered(ws, a["path"])[0],
                read_only=True,
            )
        )
        registry.register(
            ToolSpec(
                name="edit_file",
                description="Replace an exact code snippet inside a workspace file.",
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "old_text": {"type": "string"},
                        "new_text": {"type": "string"},
                    },
                    "required": ["path", "old_text", "new_text"],
                },
                handler=lambda a: search_and_replace(ws, a["path"], a["old_text"], a["new_text"]),
                read_only=False,
            )
        )

        # Deterministic offline LLM script showing a real 3-step Read -> Edit -> Verify loop
        scripted = ScriptedProvider(
            [
                ModelResponse(
                    text="Let me inspect math_utils.py first.",
                    tool_calls=[ToolCall(id="c1", name="read_file", arguments={"path": "math_utils.py"})],
                    usage=Usage(input_tokens=420, cached_input_tokens=0, output_tokens=28),
                ),
                ModelResponse(
                    text="Found the bug: add() subtracts instead of adding. Fixing it now.",
                    tool_calls=[
                        ToolCall(
                            id="c2",
                            name="edit_file",
                            arguments={
                                "path": "math_utils.py",
                                "old_text": "return a - b",
                                "new_text": "return a + b",
                            },
                        )
                    ],
                    usage=Usage(input_tokens=510, cached_input_tokens=420, output_tokens=36),
                ),
                ModelResponse(
                    text="Fixed `add()` in `math_utils.py` from `a - b` to `a + b`.",
                    usage=Usage(input_tokens=580, cached_input_tokens=510, output_tokens=22),
                ),
            ]
        )

        def print_event(evt: Event) -> None:
            print(f"[seq={evt.seq:02d}] {evt.type.value:<22s} {evt.payload}")

        loop = AgentLoop(
            provider=RetryingProvider(scripted),
            registry=registry,
            config=LoopConfig(max_steps=8),
            event_sink=print_event,
        )
        result = await loop.run_turn("Fix the bug in math_utils.py")
        print("\n=== Final Result ===")
        print(f"Status: {result.status} | Steps: {result.steps} | Cache Hit Rate: {result.usage.cache_hit_rate:.1%}")
        print(f"Updated file:\n{buggy.read_text(encoding='utf-8')}")


if __name__ == "__main__":
    asyncio.run(main())
