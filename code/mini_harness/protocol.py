"""Chapter 2: Core data structures and Submission/Event protocol."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any
import time
import uuid


class Role(str, Enum):
    SYSTEM = "system"
    DEVELOPER = "developer"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "arguments": self.arguments}


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    name: str
    output: str
    ok: bool = True
    error_code: str | None = None
    truncated: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_message(self) -> "Message":
        return Message(
            role=Role.TOOL,
            content=self.output,
            tool_call_id=self.call_id,
            name=self.name,
            metadata={"ok": self.ok, "error_code": self.error_code, **self.metadata},
        )


@dataclass
class Message:
    role: Role
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"role": self.role.value, "content": self.content}
        if self.tool_calls:
            data["tool_calls"] = [tc.to_dict() for tc in self.tool_calls]
        if self.tool_call_id is not None:
            data["tool_call_id"] = self.tool_call_id
        if self.name is not None:
            data["name"] = self.name
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Message":
        tcs = [
            ToolCall(id=tc["id"], name=tc["name"], arguments=tc.get("arguments", {}))
            for tc in data.get("tool_calls", [])
        ]
        return cls(
            role=Role(data["role"]),
            content=data.get("content", ""),
            tool_calls=tcs,
            tool_call_id=data.get("tool_call_id"),
            name=data.get("name"),
        )


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def cache_hit_rate(self) -> float:
        if self.input_tokens <= 0:
            return 0.0
        return self.cached_input_tokens / self.input_tokens

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            cached_input_tokens=self.cached_input_tokens + other.cached_input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
        )


class EventType(str, Enum):
    TURN_STARTED = "turn.started"
    STEP_STARTED = "step.started"
    TEXT_DELTA = "assistant.text_delta"
    ASSISTANT_MESSAGE = "assistant.message"
    TOOL_CALL_STARTED = "tool.started"
    TOOL_CALL_FINISHED = "tool.finished"
    STEERING_INJECTED = "turn.steering_injected"
    TURN_CANCELLED = "turn.cancelled"
    TURN_COMPLETED = "turn.completed"
    ERROR = "error"


@dataclass(frozen=True)
class Event:
    type: EventType
    turn_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)
    seq: int = 0


@dataclass(frozen=True)
class Submission:
    """Client -> Harness command envelope (decouples UI from runtime core)."""

    kind: str  # "user_turn" | "steer" | "cancel"
    content: str = ""
    turn_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class TurnResult:
    turn_id: str
    status: str  # "completed" | "cancelled" | "max_steps" | "error"
    final_text: str
    steps: int
    usage: Usage
    messages: list[Message]
    events: list[Event]
