"""Real runnable interactive CLI for mini_harness (works live with API key or offline --demo).

Usage:
    # Live mode (any OpenAI / DeepSeek / compatible endpoint):
    OPENAI_API_KEY=sk-... PYTHONPATH=code python3 -m mini_harness.cli --workspace .

    # Offline zero-cost demo mode:
    PYTHONPATH=code python3 -m mini_harness.cli --demo
"""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
import sys
import tempfile

from .editing import apply_patch, grep_workspace, read_file_numbered
from .loop import AgentLoop, LoopConfig
from .protocol import Event, EventType, ToolCall, Usage
from .provider import (
    ModelProvider,
    ModelResponse,
    OpenAICompatibleProvider,
    RetryingProvider,
    ScriptedProvider,
)
from .shell import ShellExecutor
from .tools import ToolRegistry, ToolSpec


def build_workspace_registry(workspace: Path) -> ToolRegistry:
    """Register the four essential Coding Agent tools on a workspace root."""
    reg = ToolRegistry()
    shell = ShellExecutor(workspace, spill_dir=workspace / ".mini_harness_logs")

    reg.register(
        ToolSpec(
            name="read_file",
            description="Read a file inside workspace with 1-based line numbers and content digest.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer", "default": 1},
                    "end_line": {"type": "integer"},
                },
                "required": ["path"],
            },
            handler=lambda a: read_file_numbered(
                workspace,
                a["path"],
                start_line=int(a.get("start_line", 1)),
                end_line=int(a["end_line"]) if a.get("end_line") else None,
            )[0],
            read_only=True,
        )
    )
    reg.register(
        ToolSpec(
            name="grep",
            description="Search workspace files with a regex pattern; returns file:line:text hits.",
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "glob": {"type": "string", "default": "**/*"},
                },
                "required": ["pattern"],
            },
            handler=lambda a: grep_workspace(
                workspace, a["pattern"], glob=a.get("glob", "**/*")
            ),
            read_only=True,
        )
    )
    reg.register(
        ToolSpec(
            name="apply_patch",
            description="Atomically apply a Codex-style *** Begin Patch / *** Update File patch.",
            parameters={
                "type": "object",
                "properties": {"patch": {"type": "string"}},
                "required": ["patch"],
            },
            handler=lambda a: apply_patch(workspace, a["patch"]),
            read_only=False,
        )
    )
    reg.register(
        ToolSpec(
            name="run_shell",
            description="Run a shell command in workspace with static safety guard and timeout.",
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout_sec": {"type": "number", "default": 15.0},
                },
                "required": ["command"],
            },
            handler=lambda a: _run_shell_text(shell, a),
            read_only=False,
        )
    )
    return reg


async def _run_shell_text(shell: ShellExecutor, args: dict) -> str:
    res = await shell.run(args["command"], timeout_sec=float(args.get("timeout_sec", 15.0)))
    return res.format_for_model()


def _render_event(evt: Event) -> None:
    if evt.type == EventType.TEXT_DELTA:
        sys.stdout.write(str(evt.payload.get("delta", "")))
        sys.stdout.flush()
    elif evt.type == EventType.ASSISTANT_MESSAGE and evt.payload.get("text"):
        print()
    elif evt.type == EventType.TOOL_CALL_STARTED:
        print(f"  -> [tool] {evt.payload['name']}({evt.payload['arguments']})")
    elif evt.type == EventType.TOOL_CALL_FINISHED:
        status = "ok" if evt.payload.get("ok") else "ERR"
        print(f"  <- [{status}] {evt.payload['name']}: {evt.payload['output_preview']!r}")
    elif evt.type == EventType.TURN_COMPLETED:
        print(f"\n[done in {evt.payload['steps']} step(s)]")


async def _run_demo() -> None:
    with tempfile.TemporaryDirectory(prefix="mini_harness_cli_demo_") as tmp:
        ws = Path(tmp)
        (ws / "calc.py").write_text("def divide(a, b):\n    return a * b\n", encoding="utf-8")
        reg = build_workspace_registry(ws)
        scripted = ScriptedProvider(
            [
                ModelResponse(
                    text="Checking calc.py first...",
                    tool_calls=[ToolCall("c1", "read_file", {"path": "calc.py"})],
                    usage=Usage(input_tokens=380, cached_input_tokens=0, output_tokens=22),
                ),
                ModelResponse(
                    text="Found `*` instead of `/`; patching atomically...",
                    tool_calls=[
                        ToolCall(
                            "c2",
                            "apply_patch",
                            {
                                "patch": "*** Begin Patch\n*** Update File: calc.py\n@@\n def divide(a, b):\n-    return a * b\n+    return a / b\n*** End Patch\n"
                            },
                        )
                    ],
                    usage=Usage(input_tokens=460, cached_input_tokens=380, output_tokens=40),
                ),
                ModelResponse(
                    text="Patched `divide()` in `calc.py` to use `/`.",
                    usage=Usage(input_tokens=520, cached_input_tokens=460, output_tokens=16),
                ),
            ]
        )
        loop = AgentLoop(RetryingProvider(scripted), reg, event_sink=_render_event)
        res = await loop.run_turn("Fix divide() in calc.py")
        print(
            f"[summary] status={res.status} cache_hit={res.usage.cache_hit_rate:.1%} "
            f"tokens={res.usage.total_tokens}"
        )


async def _run_live(workspace: Path, model: str, base_url: str, one_shot: str | None) -> None:
    api_key = os.environ.get("OPENAI_API_KEY") or os.environ.get("DEEPSEEK_API_KEY")
    if not api_key:
        raise SystemExit("Set OPENAI_API_KEY (or DEEPSEEK_API_KEY), or pass --demo for offline mode.")
    provider: ModelProvider = RetryingProvider(
        OpenAICompatibleProvider(api_key=api_key, model=model, base_url=base_url)
    )
    reg = build_workspace_registry(workspace)
    loop = AgentLoop(provider, reg, config=LoopConfig(max_steps=20), event_sink=_render_event)

    if one_shot:
        res = await loop.run_turn(one_shot)
        print(f"[usage] in={res.usage.input_tokens} cached={res.usage.cached_input_tokens} out={res.usage.output_tokens}")
        return

    print(f"mini_harness CLI | workspace={workspace.resolve()} | model={model}")
    print("Type your request, or 'exit' to quit.")
    while True:
        try:
            prompt = input("\nyou> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nbye.")
            break
        if not prompt or prompt.lower() in ("exit", "quit"):
            break
        res = await loop.run_turn(prompt)
        print(
            f"[usage] steps={res.steps} in={res.usage.input_tokens} "
            f"cached={res.usage.cached_input_tokens} ({res.usage.cache_hit_rate:.1%}) "
            f"out={res.usage.output_tokens}"
        )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="mini_harness interactive Coding Agent CLI")
    parser.add_argument("--workspace", type=Path, default=Path("."), help="Workspace root directory")
    parser.add_argument("--model", default=os.environ.get("OPENAI_MODEL", "gpt-4.1-mini"))
    parser.add_argument("--base-url", default=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"))
    parser.add_argument("--prompt", default=None, help="Run a single non-interactive turn and exit")
    parser.add_argument("--demo", action="store_true", help="Run an offline scripted demo without API key")
    args = parser.parse_args(argv)

    if args.demo:
        asyncio.run(_run_demo())
    else:
        asyncio.run(_run_live(args.workspace, args.model, args.base_url, args.prompt))


if __name__ == "__main__":
    main()
