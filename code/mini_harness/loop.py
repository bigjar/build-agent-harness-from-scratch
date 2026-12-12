"""Chapter 2: Event-driven async Agentic Loop with cancellation & steering."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import uuid

from .protocol import (
    Event,
    EventType,
    Message,
    Role,
    ToolCall,
    ToolResult,
    TurnResult,
    Usage,
)
from .provider import ModelProvider, ModelResponse
from .tools import ToolRegistry

EventSink = Callable[[Event], None | Awaitable[None]]


@dataclass
class LoopConfig:
    max_steps: int = 16
    system_prompt: str = "You are a careful software engineering agent."
    parallel_readonly_tools: bool = True


class AgentLoop:
    """Core state machine driving LLM reasoning <-> tool execution turns."""

    def __init__(
        self,
        provider: ModelProvider,
        registry: ToolRegistry,
        config: LoopConfig | None = None,
        event_sink: EventSink | None = None,
    ) -> None:
        self.provider = provider
        self.registry = registry
        self.config = config or LoopConfig()
        self.event_sink = event_sink
        self.history: list[Message] = [
            Message(role=Role.SYSTEM, content=self.config.system_prompt)
        ]
        self._steering_queue: asyncio.Queue[str] = asyncio.Queue()
        self._cancel_event = asyncio.Event()
        self._seq = 0

    def steer(self, instruction: str) -> None:
        """Inject a mid-turn user steering message to be picked up at next step."""
        self._steering_queue.put_nowait(instruction)

    def cancel(self) -> None:
        """Request cooperative cancellation of the currently running turn."""
        self._cancel_event.set()

    async def _emit(
        self, events: list[Event], turn_id: str, etype: EventType, **payload: object
    ) -> None:
        self._seq += 1
        evt = Event(type=etype, turn_id=turn_id, payload=dict(payload), seq=self._seq)
        events.append(evt)
        if self.event_sink is not None:
            maybe = self.event_sink(evt)
            if asyncio.iscoroutine(maybe):
                await maybe

    def _drain_steering(self) -> list[str]:
        items: list[str] = []
        while not self._steering_queue.empty():
            items.append(self._steering_queue.get_nowait())
        return items

    async def run_turn(
        self, user_input: str, *, turn_id: str | None = None
    ) -> TurnResult:
        self._cancel_event.clear()
        tid = turn_id or uuid.uuid4().hex[:12]
        events: list[Event] = []
        total_usage = Usage()
        final_text = ""

        self.history.append(Message(role=Role.USER, content=user_input))
        await self._emit(events, tid, EventType.TURN_STARTED, user_input=user_input)

        tool_specs = self.registry.schemas()

        for step in range(1, self.config.max_steps + 1):
            if self._cancel_event.is_set():
                await self._emit(events, tid, EventType.TURN_CANCELLED, step=step)
                return TurnResult(
                    turn_id=tid,
                    status="cancelled",
                    final_text=final_text,
                    steps=step - 1,
                    usage=total_usage,
                    messages=list(self.history),
                    events=events,
                )

            # Pick up any mid-turn user steering messages before calling the model
            for steer_msg in self._drain_steering():
                self.history.append(
                    Message(
                        role=Role.USER,
                        content=f"[User Steering] {steer_msg}",
                        metadata={"steering": True},
                    )
                )
                await self._emit(
                    events, tid, EventType.STEERING_INJECTED, content=steer_msg
                )

            await self._emit(events, tid, EventType.STEP_STARTED, step=step)

            streamed_deltas: list[str] = []

            def _capture_delta(chunk: str) -> None:
                streamed_deltas.append(chunk)

            response: ModelResponse = await self.provider.complete(
                messages=self.history,
                tools=tool_specs,
                on_text_delta=_capture_delta,
            )
            total_usage = total_usage + response.usage

            assistant_msg = Message(
                role=Role.ASSISTANT,
                content=response.text,
                tool_calls=list(response.tool_calls),
            )
            self.history.append(assistant_msg)

            if streamed_deltas:
                for chunk in streamed_deltas:
                    await self._emit(
                        events, tid, EventType.TEXT_DELTA, delta=chunk, step=step
                    )
            elif response.text:
                await self._emit(
                    events, tid, EventType.TEXT_DELTA, delta=response.text, step=step
                )
            if response.text:
                final_text = response.text
            await self._emit(
                events,
                tid,
                EventType.ASSISTANT_MESSAGE,
                text=response.text,
                tool_calls=[tc.to_dict() for tc in response.tool_calls],
                step=step,
            )

            # Natural termination: no tool calls requested by the model
            if not response.tool_calls:
                await self._emit(
                    events,
                    tid,
                    EventType.TURN_COMPLETED,
                    steps=step,
                    final_text=final_text,
                )
                return TurnResult(
                    turn_id=tid,
                    status="completed",
                    final_text=final_text,
                    steps=step,
                    usage=total_usage,
                    messages=list(self.history),
                    events=events,
                )

            # Execute requested tool calls (parallel for read-only batches, serial for writes)
            for tc in response.tool_calls:
                await self._emit(
                    events,
                    tid,
                    EventType.TOOL_CALL_STARTED,
                    call_id=tc.id,
                    name=tc.name,
                    arguments=tc.arguments,
                )

            results: list[ToolResult] = await self.registry.execute_batch(
                response.tool_calls,
                parallel_readonly=self.config.parallel_readonly_tools,
            )

            for res in results:
                self.history.append(res.to_message())
                await self._emit(
                    events,
                    tid,
                    EventType.TOOL_CALL_FINISHED,
                    call_id=res.call_id,
                    name=res.name,
                    ok=res.ok,
                    truncated=res.truncated,
                    output_preview=res.output[:200],
                )

        # Exhausted max_steps safety budget
        await self._emit(
            events,
            tid,
            EventType.ERROR,
            code="max_steps_exceeded",
            max_steps=self.config.max_steps,
        )
        return TurnResult(
            turn_id=tid,
            status="max_steps",
            final_text=final_text,
            steps=self.config.max_steps,
            usage=total_usage,
            messages=list(self.history),
            events=events,
        )
