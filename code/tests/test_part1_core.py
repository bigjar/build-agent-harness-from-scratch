"""Unit tests for Part 1 (Chapters 2-3): Loop, Events, Steering, Retry & Prompt Cache."""

from __future__ import annotations

import asyncio

from mini_harness.loop import AgentLoop
from mini_harness.protocol import Event, EventType, Message, Role, ToolCall, Usage
from mini_harness.provider import (
    ModelResponse,
    PromptCacheTracker,
    RetryingProvider,
    SSEStreamAssembler,
    ScriptedProvider,
    TransientProviderError,
)
from mini_harness.tools import ToolRegistry, ToolSpec


def test_agent_loop_completes_tool_cycle_and_emits_ordered_events() -> None:
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="echo",
            description="Echo input",
            parameters={"type": "object", "properties": {"msg": {"type": "string"}}, "required": ["msg"]},
            handler=lambda a: f"echo:{a['msg']}",
            read_only=True,
        )
    )
    provider = ScriptedProvider(
        [
            ModelResponse(
                text="Calling echo",
                tool_calls=[ToolCall(id="t1", name="echo", arguments={"msg": "hi"})],
                usage=Usage(input_tokens=100, cached_input_tokens=0, output_tokens=15),
            ),
            ModelResponse(
                text="Final answer: echo:hi",
                usage=Usage(input_tokens=150, cached_input_tokens=100, output_tokens=12),
            ),
        ]
    )
    seen: list[Event] = []
    loop = AgentLoop(provider=provider, registry=registry, event_sink=seen.append)
    res = asyncio.run(loop.run_turn("Say hi"))

    assert res.status == "completed"
    assert res.steps == 2
    assert res.final_text == "Final answer: echo:hi"
    assert [e.seq for e in seen] == list(range(1, len(seen) + 1))
    assert seen[0].type == EventType.TURN_STARTED
    assert seen[-1].type == EventType.TURN_COMPLETED
    assert res.usage.cached_input_tokens == 100


def test_agent_loop_mid_turn_steering_and_cancellation() -> None:
    registry = ToolRegistry()
    loop_holder: list[AgentLoop] = []

    def slow_tool(_: dict) -> str:
        loop_holder[0].steer("Switch to concise output")
        return "tool_done"

    registry.register(
        ToolSpec(
            name="work",
            description="Do work",
            parameters={"type": "object", "properties": {}},
            handler=slow_tool,
            read_only=True,
        )
    )
    provider = ScriptedProvider(
        [
            ModelResponse(tool_calls=[ToolCall(id="w1", name="work", arguments={})]),
            ModelResponse(text="Concise done."),
        ]
    )
    loop = AgentLoop(provider=provider, registry=registry)
    loop_holder.append(loop)
    res = asyncio.run(loop.run_turn("Start work"))

    assert res.status == "completed"
    assert any(e.type == EventType.STEERING_INJECTED for e in res.events)
    assert any("[User Steering] Switch to concise output" in m["content"] for m in provider.calls[1]["messages"])

    # Cancellation triggered inside a tool cleanly stops before next model call
    p2 = ScriptedProvider(
        [
            ModelResponse(tool_calls=[ToolCall(id="c1", name="cancel_me", arguments={})]),
            ModelResponse(text="Never reached"),
        ]
    )
    loop2 = AgentLoop(provider=p2, registry=registry)
    registry.register(
        ToolSpec(
            name="cancel_me",
            description="Cancel",
            parameters={"type": "object", "properties": {}},
            handler=lambda _: (loop2.cancel() or "ok"),
        )
    )
    res2 = asyncio.run(loop2.run_turn("Run then cancel"))
    assert res2.status == "cancelled"
    assert len(p2.calls) == 1


def test_retrying_provider_recovers_from_transient_errors_and_tracks_cache() -> None:
    tracker = PromptCacheTracker()
    scripted = ScriptedProvider(
        [
            TransientProviderError("HTTP 429 rate limit"),
            ModelResponse(text="ok-1"),
            ModelResponse(text="ok-2"),
        ]
    )
    provider = RetryingProvider(scripted, max_retries=2, base_delay_sec=0.001, cache_tracker=tracker)

    tools_unsorted = [
        {"name": "z_tool", "description": "Z"},
        {"name": "a_tool", "description": "A"},
    ]
    msgs = [
        Message(role=Role.SYSTEM, content="Static system prompt " * 20),
        Message(role=Role.USER, content="Step 1"),
    ]
    r1 = asyncio.run(provider.complete(msgs, tools_unsorted))
    assert r1.text == "ok-1"
    assert provider.attempts == 2
    # Verify tools were sorted deterministically
    assert [t["name"] for t in scripted.calls[-1]["tools"]] == ["a_tool", "z_tool"]

    # Append-only history should achieve high KV cache hit rate
    msgs.append(Message(role=Role.ASSISTANT, content="ok-1"))
    msgs.append(Message(role=Role.USER, content="Step 2"))
    r2 = asyncio.run(provider.complete(msgs, list(reversed(tools_unsorted))))
    assert r2.text == "ok-2"
    assert r2.usage.cache_hit_rate > 0.70

    # Mutating system prompt (e.g., timestamp injection) busts cache to 0%
    busted_msgs = [Message(role=Role.SYSTEM, content="Static system prompt changed at 12:00:01")] + msgs[1:]
    r3 = asyncio.run(provider.complete(busted_msgs, tools_unsorted))
    # Only tool schema block matches; system prompt & all subsequent messages miss!
    assert r3.usage.cached_input_tokens < r2.usage.cached_input_tokens


def test_sse_stream_assembler_reassembles_fragmented_interleaved_tool_calls() -> None:
    """Real SSE streams split JSON tool arguments across arbitrary TCP chunks and interleave multi-tool calls."""
    sse_lines = [
        ": keep-alive comment",
        'data: {"model":"gpt-4.1-mini","choices":[{"delta":{"content":"Let me "}}]}',
        'data: {"choices":[{"delta":{"content":"check two files."}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_a","function":{"name":"read_file","arguments":"{\\"pa"}}]}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":1,"id":"call_b","function":{"name":"grep","arguments":"{\\"pattern\\":\\"def"}}]}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"th\\":\\"app.py\\"}"}}]}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":1,"function":{"arguments":" add\\"}"}}]}}]}',
        'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}',
        'data: {"choices":[],"usage":{"prompt_tokens":500,"completion_tokens":42,"prompt_tokens_details":{"cached_tokens":400}}}',
        "data: [DONE]",
    ]
    streamed: list[str] = []
    asm = SSEStreamAssembler()
    resp = asm.feed_lines(sse_lines, on_text_delta=streamed.append)

    assert asm.done is True
    assert streamed == ["Let me ", "check two files."]
    assert resp.text == "Let me check two files."
    assert resp.finish_reason == "tool_calls"
    assert resp.usage.input_tokens == 500
    assert resp.usage.cached_input_tokens == 400
    assert len(resp.tool_calls) == 2
    assert resp.tool_calls[0] == ToolCall(id="call_a", name="read_file", arguments={"path": "app.py"})
    assert resp.tool_calls[1] == ToolCall(id="call_b", name="grep", arguments={"pattern": "def add"})

    # Truncated/corrupt JSON must NOT crash the loop; surfaces cleanly for model self-healing
    broken = SSEStreamAssembler().feed_lines(
        [
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c_bad","function":{"name":"edit","arguments":"{\\"path\\":\\"a.py"}}]}}]}',
            "data: [DONE]",
        ]
    )
    assert "_json_parse_error" in broken.tool_calls[0].arguments
