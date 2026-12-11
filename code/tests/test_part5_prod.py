"""Unit tests for Part 5 (Chapters 13-15): Observability, Replay, Evals & RPC Server."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from mini_harness.evals import (
    EvalTask,
    export_rlvr_trajectories,
    pass_at_k,
    run_eval_suite,
)
from mini_harness.loop import AgentLoop
from mini_harness.observability import LoopGuard, RecordReplayProvider, TraceCollector
from mini_harness.protocol import ToolCall, Usage
from mini_harness.provider import ModelResponse, ScriptedProvider
from mini_harness.server import HarnessServer, ModelRouter
from mini_harness.tools import ToolRegistry, ToolSpec


def test_record_replay_trace_and_loop_guard(tmp_path: Path) -> None:
    cassette = tmp_path / "cassette.json"
    reg = ToolRegistry()
    reg.register(
        ToolSpec("ping", "Ping", {"type": "object", "properties": {}}, lambda _: "pong", read_only=True)
    )

    # 1. Record mode captures live responses
    live = ScriptedProvider(
        [
            ModelResponse(
                tool_calls=[ToolCall("p1", "ping", {})],
                usage=Usage(input_tokens=100, cached_input_tokens=0, output_tokens=10),
            ),
            ModelResponse(
                text="Got pong!",
                usage=Usage(input_tokens=130, cached_input_tokens=100, output_tokens=8),
            ),
        ]
    )
    collector = TraceCollector()
    rec_provider = RecordReplayProvider(cassette, mode="record", inner=live)
    r_live = asyncio.run(AgentLoop(rec_provider, reg, event_sink=collector.on_event).run_turn("Ping it"))
    assert r_live.final_text == "Got pong!"
    assert cassette.is_file()

    trace_file = tmp_path / "trace.jsonl"
    collector.export_jsonl(trace_file)
    assert len(trace_file.read_text(encoding="utf-8").splitlines()) == len(collector.events)

    # 2. Replay mode reproduces identical output offline with zero live calls
    rep_provider = RecordReplayProvider(cassette, mode="replay")
    r_rep = asyncio.run(AgentLoop(rep_provider, reg).run_turn("Ping it"))
    assert r_rep.final_text == "Got pong!"

    # 3. Replay detects prompt drift immediately
    rep_drift = RecordReplayProvider(cassette, mode="replay")
    with pytest.raises(AssertionError, match="Replay drift"):
        asyncio.run(AgentLoop(rep_drift, reg).run_turn("DIFFERENT PROMPT"))

    # 4. LoopGuard trips on 3 identical failing calls
    guard = LoopGuard(max_identical_calls=3)
    tc = ToolCall("x", "apply_patch", {"file": "a.py"})
    assert guard.observe(tc, ok=False) is False
    assert guard.observe(tc, ok=False) is False
    assert guard.observe(tc, ok=False) is True


def test_eval_suite_pass_at_k_and_rlvr_export(tmp_path: Path) -> None:
    assert round(pass_at_k(10, 2, 1), 4) == 0.2
    assert round(pass_at_k(10, 2, 5), 4) == round(1 - (56 / 252), 4)

    tasks = [
        EvalTask(task_id="t1", prompt="Solve A", expected_substrings=("FIXED_A",)),
        EvalTask(task_id="t2", prompt="Solve B", expected_substrings=("FIXED_B",)),
    ]

    async def runner(task: EvalTask):
        ans = "FIXED_A" if task.task_id == "t1" else "STILL_BROKEN"
        loop = AgentLoop(ScriptedProvider([ModelResponse(text=ans)]), ToolRegistry())
        return await loop.run_turn(task.prompt)

    summary = asyncio.run(run_eval_suite(tasks, runner))
    assert summary["total"] == 2 and summary["passed"] == 1
    assert summary["pass_rate"] == 0.5

    out = tmp_path / "rlvr.jsonl"
    n = export_rlvr_trajectories(summary["outcomes"], out)
    assert n == 2
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert [r["reward"] for r in rows] == [1.0, 0.0]


def test_harness_json_rpc_server_and_model_router() -> None:
    router = ModelRouter()
    assert router.choose(task_kind="commit_msg", estimated_tokens=1000).tier == "fast"
    assert router.choose(task_kind="hard_bug").tier == "deep_reasoning"
    assert router.choose(task_kind="feature", previous_failures=2).tier == "deep_reasoning"

    server = HarnessServer(
        provider_factory=lambda: ScriptedProvider([ModelResponse(text="Hello from RPC harness")]),
        registry_factory=ToolRegistry,
    )
    create_resp = json.loads(
        asyncio.run(server.handle_json_line(json.dumps({"id": 1, "method": "session.create"})))
    )
    sid = create_resp["result"]["session_id"]

    turn_resp = json.loads(
        asyncio.run(
            server.handle_json_line(
                json.dumps({"id": 2, "method": "turn.run", "params": {"session_id": sid, "input": "Hi"}})
            )
        )
    )
    assert turn_resp["result"]["status"] == "completed"
    assert turn_resp["result"]["final_text"] == "Hello from RPC harness"
    assert len(turn_resp["result"]["events"]) >= 3

    close_resp = json.loads(
        asyncio.run(
            server.handle_json_line(
                json.dumps({"id": 3, "method": "session.close", "params": {"session_id": sid}})
            )
        )
    )
    assert close_resp["result"]["closed"] is True
