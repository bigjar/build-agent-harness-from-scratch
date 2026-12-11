"""Chapter 7: Context Engineering — Layered Assembly, Prefix Stability & Budgets."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from .protocol import Message, Role
from .provider import estimate_tokens


@dataclass
class ContextBudget:
    context_window: int = 128_000
    reserved_output_tokens: int = 8_000
    compaction_trigger_ratio: float = 0.78

    @property
    def usable_input_tokens(self) -> int:
        return self.context_window - self.reserved_output_tokens

    @property
    def compaction_threshold(self) -> int:
        return int(self.usable_input_tokens * self.compaction_trigger_ratio)


@dataclass
class ContextSnapshot:
    messages: list[Message]
    static_prefix_tokens: int
    dynamic_tail_tokens: int
    total_tokens: int
    needs_compaction: bool


class ContextAssembler:
    """Assembles layered prompts while keeping the cacheable static prefix rock-solid.

    Key principle:
      [STATIC PREFIX — rarely changes, maximizes KV Cache hit]
        1. System prompt (agent identity & immutable rules)
        2. Developer instructions + repo AGENTS.md (loaded once per session)
        3. Historical conversation turns (append-only)
      [DYNAMIC TAIL — volatile per-turn context, placed at the END]
        4. Live environment state (git status, active plan, open files, time)
        5. Current user message
    """

    def __init__(
        self,
        *,
        system_prompt: str,
        developer_prompt: str = "",
        workspace_root: Path | None = None,
        budget: ContextBudget | None = None,
    ) -> None:
        self.system_prompt = system_prompt.strip()
        self.developer_prompt = developer_prompt.strip()
        self.budget = budget or ContextBudget()
        self.repo_instructions = self._load_repo_instructions(workspace_root)

    @staticmethod
    def _load_repo_instructions(workspace_root: Path | None) -> str:
        if workspace_root is None:
            return ""
        chunks: list[str] = []
        for candidate in ("AGENTS.md", "CLAUDE.md"):
            fp = workspace_root / candidate
            if fp.is_file():
                chunks.append(f"## {candidate}\n{fp.read_text(encoding='utf-8').strip()}")
        return "\n\n".join(chunks)

    def build_static_prefix(self) -> list[Message]:
        msgs = [Message(role=Role.SYSTEM, content=self.system_prompt)]
        dev_parts = [p for p in (self.developer_prompt, self.repo_instructions) if p]
        if dev_parts:
            msgs.append(Message(role=Role.DEVELOPER, content="\n\n".join(dev_parts)))
        return msgs

    def assemble(
        self,
        history: Sequence[Message],
        *,
        volatile_env: dict[str, str] | None = None,
        active_plan: str = "",
    ) -> ContextSnapshot:
        static_msgs = self.build_static_prefix()
        # Keep historical turns right after static prefix (append-only)
        body = [m for m in history if m.role not in (Role.SYSTEM, Role.DEVELOPER)]
        prefix_msgs = static_msgs + body

        # Volatile metadata goes into a trailing developer reminder so it NEVER invalidates earlier cache!
        tail_msgs: list[Message] = []
        tail_sections: list[str] = []
        if volatile_env:
            env_lines = "\n".join(f"- {k}: {v}" for k, v in sorted(volatile_env.items()))
            tail_sections.append(f"<environment_state>\n{env_lines}\n</environment_state>")
        if active_plan:
            tail_sections.append(f"<active_plan>\n{active_plan.strip()}\n</active_plan>")
        if tail_sections:
            tail_msgs.append(
                Message(
                    role=Role.DEVELOPER,
                    content="\n\n".join(tail_sections),
                    metadata={"volatile": True},
                )
            )

        static_tok = sum(estimate_tokens(m.content) for m in prefix_msgs)
        tail_tok = sum(estimate_tokens(m.content) for m in tail_msgs)
        total_tok = static_tok + tail_tok

        return ContextSnapshot(
            messages=prefix_msgs + tail_msgs,
            static_prefix_tokens=static_tok,
            dynamic_tail_tokens=tail_tok,
            total_tokens=total_tok,
            needs_compaction=total_tok >= self.budget.compaction_threshold,
        )
