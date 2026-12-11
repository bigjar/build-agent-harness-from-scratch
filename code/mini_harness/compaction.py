"""Chapter 8: Tool-Output Pruning, Semantic Compaction, JSONL Rollout & Time-Travel."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import json
from pathlib import Path
import time

from .protocol import Message, Role
from .provider import estimate_tokens


def prune_old_tool_outputs(
    messages: Sequence[Message],
    *,
    keep_recent_tool_messages: int = 4,
    min_chars_to_prune: int = 300,
) -> tuple[list[Message], int]:
    """Tier-1 cheap compaction: replace verbose older tool outputs with compact stubs.

    Keeps tool call structure intact (so tool_call_id pairing never breaks!) while
    reclaiming 60-80% of stale read/grep/test log tokens.
    """
    tool_indices = [i for i, m in enumerate(messages) if m.role == Role.TOOL]
    protected = set(tool_indices[-keep_recent_tool_messages:]) if keep_recent_tool_messages > 0 else set()
    pruned_chars = 0
    out: list[Message] = []
    for idx, msg in enumerate(messages):
        if msg.role == Role.TOOL and idx not in protected and len(msg.content) >= min_chars_to_prune:
            first_line = msg.content.splitlines()[0][:100] if msg.content else ""
            stub = (
                f"[Pruned verbose output from tool '{msg.name}' ({len(msg.content)} chars). "
                f"Head: {first_line!r}]"
            )
            pruned_chars += len(msg.content) - len(stub)
            out.append(
                Message(
                    role=Role.TOOL,
                    content=stub,
                    tool_call_id=msg.tool_call_id,
                    name=msg.name,
                    metadata={**msg.metadata, "pruned": True},
                )
            )
        else:
            out.append(msg)
    return out, pruned_chars


SummarizerFn = Callable[[Sequence[Message]], str]


def default_extractive_summarizer(messages: Sequence[Message]) -> str:
    """Deterministic fallback summarizer (in production, call an LLM with a structured compaction prompt)."""
    user_goals = [m.content.strip() for m in messages if m.role == Role.USER]
    tools_used = sorted({m.name for m in messages if m.role == Role.TOOL and m.name})
    decisions = [m.content.strip()[:160] for m in messages if m.role == Role.ASSISTANT and m.content.strip()]
    lines = ["<compacted_history>"]
    if user_goals:
        lines.append("User goals: " + " | ".join(g[:120] for g in user_goals[-3:]))
    if tools_used:
        lines.append("Tools invoked: " + ", ".join(tools_used))
    if decisions:
        lines.append("Recent findings/actions: " + " ; ".join(decisions[-3:]))
    lines.append("</compacted_history>")
    return "\n".join(lines)


@dataclass
class CompactionReport:
    before_tokens: int
    after_tokens: int
    compacted_message_count: int
    summary_text: str


def compact_history(
    messages: Sequence[Message],
    *,
    keep_recent_messages: int = 4,
    summarizer: SummarizerFn = default_extractive_summarizer,
) -> tuple[list[Message], CompactionReport]:
    """Tier-2 semantic compaction: fold older conversation span into a structured checkpoint."""
    before_tok = sum(estimate_tokens(m.content) for m in messages)
    # Keep only static prefix SYSTEM/DEVELOPER messages pinned; never hoist volatile tail messages!
    pinned = [
        m
        for m in messages
        if m.role in (Role.SYSTEM, Role.DEVELOPER) and not m.metadata.get("volatile")
    ]
    volatile_tail = [
        m
        for m in messages
        if m.role in (Role.SYSTEM, Role.DEVELOPER) and m.metadata.get("volatile")
    ]
    body = [m for m in messages if m.role not in (Role.SYSTEM, Role.DEVELOPER)]

    if len(body) <= keep_recent_messages:
        return list(messages), CompactionReport(before_tok, before_tok, 0, "")

    cut = len(body) - keep_recent_messages
    # Never split an assistant tool_call away from its matching tool results!
    while cut > 0 and body[cut].role == Role.TOOL:
        cut -= 1

    older = body[:cut]
    recent = body[cut:]
    summary = summarizer(older)
    summary_msg = Message(
        role=Role.USER,
        content=summary,
        metadata={"compaction_checkpoint": True, "folded_count": len(older)},
    )
    new_msgs = pinned + [summary_msg] + recent + volatile_tail
    after_tok = sum(estimate_tokens(m.content) for m in new_msgs)
    return new_msgs, CompactionReport(
        before_tokens=before_tok,
        after_tokens=after_tok,
        compacted_message_count=len(older),
        summary_text=summary,
    )


@dataclass
class RolloutEntry:
    seq: int
    timestamp: float
    message: Message


class RolloutStore:
    """Append-only JSONL transcript store supporting Resume, Fork, and Rewind."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def append(self, message: Message) -> RolloutEntry:
        existing = self.load_entries()
        seq = (existing[-1].seq + 1) if existing else 1
        entry = RolloutEntry(seq=seq, timestamp=time.time(), message=message)
        record = {
            "seq": entry.seq,
            "timestamp": entry.timestamp,
            "message": message.to_dict(),
        }
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return entry

    def load_entries(self) -> list[RolloutEntry]:
        if not self.path.exists():
            return []
        entries: list[RolloutEntry] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            raw = json.loads(line)
            entries.append(
                RolloutEntry(
                    seq=raw["seq"],
                    timestamp=raw["timestamp"],
                    message=Message.from_dict(raw["message"]),
                )
            )
        return entries

    def resume_messages(self) -> list[Message]:
        return [e.message for e in self.load_entries()]

    def rewind_to(self, seq: int) -> list[Message]:
        """Truncate rollout to checkpoint seq (time-travel recovery)."""
        kept = [e for e in self.load_entries() if e.seq <= seq]
        tmp = self.path.with_suffix(".jsonl.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            for e in kept:
                fh.write(
                    json.dumps(
                        {"seq": e.seq, "timestamp": e.timestamp, "message": e.message.to_dict()},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        tmp.replace(self.path)
        return [e.message for e in kept]

    def fork_to(self, target_path: Path, *, up_to_seq: int | None = None) -> "RolloutStore":
        """Branch a new session transcript from an existing checkpoint."""
        entries = self.load_entries()
        if up_to_seq is not None:
            entries = [e for e in entries if e.seq <= up_to_seq]
        forked = RolloutStore(target_path)
        with target_path.open("w", encoding="utf-8") as fh:
            for e in entries:
                fh.write(
                    json.dumps(
                        {"seq": e.seq, "timestamp": e.timestamp, "message": e.message.to_dict()},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        return forked
